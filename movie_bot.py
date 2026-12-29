"""Telegram alerts for every new movie, and every new day, that opens for booking.

Watches VOX City Centre Almaza, Scene Cinemas CFC and Scene Cinemas District 5.
Needs only Python 3.9+ (nothing to pip install).

    python movie_bot.py setup         connect your Telegram bot (do this first)
    python movie_bot.py demo          prove it works: sends one sample per cinema
    python movie_bot.py check         check the cinemas once
    python movie_bot.py all           send every movie that is open right now
    python movie_bot.py install       check automatically every 10 minutes (Windows)
    python movie_bot.py uninstall     stop the automatic checks

On GitHub Actions there is no setup step: the bot reads the TELEGRAM_TOKEN and
TELEGRAM_CHAT_ID secrets instead of config.json.
"""

import html
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------- settings ---

CHECK_EVERY_MINUTES = 10
HEARTBEAT_DAYS = 7          # quiet "still watching" message; 0 turns it off
WARN_AFTER_FAILURES = 30    # failed checks in a row before you are warned
FORGET_AFTER_DAYS = 30      # a movie gone this long pings again if it comes back
SEATS_AGAIN_HOURS = 1       # wait this long before saying again that a movie has seats back
BLIP_MINUTES = 10           # after a whole cinema wrongly shows as full, ignore the leftovers this long

VOX = "https://egy.voxcinemas.com"
VOX_BRANCH = "City Centre Almaza"   # the only VOX branch to watch, as spelled on the site
VOX_BRANCH_PAGE = f"{VOX}/showtimes/city-centre-almaza"   # lists that branch only
SCENE = "https://scenecinemas.com/english"

# ------------------------------------------------------------------- files ---

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"   # holds your bot token: keep it private
STATE_FILE = HERE / "state.json"     # remembers which movies and days you already know about
LOG_FILE = HERE / "bot.log"
TASK_NAME = "MovieBookingBot"


def log(message):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}"
    print(line)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
        LOG_FILE.replace(LOG_FILE.with_suffix(".old.log"))
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


# --------------------------------------------------------------- web pages ---

def fetch(url):
    """Return the page text, or None if it does not exist. Tries twice, for busy moments."""
    try:
        return fetch_once(url)
    except (OSError, http.client.HTTPException, RuntimeError):
        time.sleep(1)
        return fetch_once(url)


def fetch_once(url):
    """Get one page.

    Uses http.client because urllib always sends "Connection: close", and the
    VOX server never answers requests that do.
    """
    headers = {"User-Agent": "movie-booking-alert/1.0", "Accept": "*/*", "Connection": "keep-alive"}
    for _ in range(5):  # follow a few redirects
        parts = urllib.parse.urlsplit(url)
        connection = http.client.HTTPSConnection(parts.netloc, timeout=12)
        try:
            connection.request("GET", parts.path or "/", headers=headers)
            response = connection.getresponse()
            body = response.read()
        finally:
            connection.close()
        if response.status in (301, 302, 303, 307, 308):
            url = urllib.parse.urljoin(url, response.getheader("Location", ""))
            continue
        if response.status == 404:
            return None
        if response.status != 200:
            raise RuntimeError(f"{parts.netloc} answered with error {response.status}")
        return body.decode("utf-8", "replace")
    raise RuntimeError(f"too many redirects at {url}")


def cairo_today():
    return datetime.now(timezone(timedelta(hours=2))).date()


def nice_day(iso):
    return f"{date.fromisoformat(iso):%a %d %b %Y}"


# Each cinema check below returns one entry per movie that is listed, even if it is full:
#   id, title, cinema, places {branch: bookable showings}, first_day (text), url,
#   days {"2026-12-30": bookable showings, or None when the site doesn't say}, and
#   full (True when no showing we can see can be booked)
# VOX also returns movies marked "maybe": only seen at other branches, on days ours is open too.

# --------------------------------------------------------------------- VOX ---

def check_vox():
    with ThreadPoolExecutor(5) as pool:
        lists = {page: pool.submit(fetch, f"{VOX}/movies/{page}") for page in ("whatson", "comingsoon")}
        branch_page = pool.submit(fetch, VOX_BRANCH_PAGE)
        slugs = {}
        for page, job in lists.items():
            text = job.result() or ""
            cards = re.findall(r'data-slug="([^"]+)"[^>]*?data-title="([^"]*)"', text)
            if not cards:
                raise RuntimeError(f"no movies found on the VOX '{page}' page; its layout may have changed")
            for slug, title in cards:
                # Coming-soon movies count only once they have a link to showtimes.
                if page == "whatson" or f"/movies/{slug}#showtimes" in text:
                    slugs[slug] = html.unescape(title)

        # Which days our branch is open for booking. Without this page, new movies still work.
        try:
            branch_text = branch_page.result() or ""
        except (OSError, http.client.HTTPException, RuntimeError) as error:
            log(f"VOX: could not read the {VOX_BRANCH} page this time: {error}")
            branch_days = None
        else:
            branch_days = vox_branch_days(branch_text)
            for slug, title in re.findall(
                    r'<article[^>]*class="movie-compare"[^>]*data-slug="([^"]+)".*?<h2>([^<]*)</h2>', branch_text, re.S):
                slugs.setdefault(slug, html.unescape(title).strip())

        jobs = {slug: pool.submit(fetch, f"{VOX}/movies/{slug}") for slug in slugs}

    films, broken, elsewhere = [], [], []
    for slug, title in slugs.items():
        try:
            text = jobs[slug].result() or ""
        except (OSError, http.client.HTTPException, RuntimeError) as error:
            broken.append(error)   # one slow page must not hold up the other movies
            continue
        listed, bookable = vox_branch_shows(text)
        first_day, days = vox_days(text)
        # The page shows only the first day's showings, so later days stay unknown (None).
        first_iso = days[0] if days and first_day != "Today" else None
        if not listed:   # not at our branch on its first day, but maybe on a later one
            elsewhere.append((slug, title, set(days) - {first_iso}))
            continue
        if branch_days is None:
            days = [day for day in days if day == first_iso]
        elif first_iso is None or first_iso in branch_days:
            # This page mixes all branches, so keep only the days our branch really has.
            days = [day for day in days if day in branch_days]
        counts = dict.fromkeys(days)
        if first_iso:
            counts[first_iso] = bookable
        films.append({"id": slug, "title": title, "cinema": "VOX Cinemas",
                      "places": {VOX_BRANCH: bookable}, "first_day": first_day, "days": counts,
                      "full": not bookable and not any(n is None for n in counts.values()),
                      "url": f"{VOX}/movies/{slug}#showtimes"})
    if branch_days and not broken:
        # Movie pages combine showtimes from all VOX branches. A date that Almaza has
        # open is not evidence that an elsewhere-only movie is at Almaza: one of the
        # other movies may account for that date. Keep these as uncertain alerts rather
        # than promoting a coincidental date match to a definite Almaza booking.
        for slug, title, days in elsewhere:
            possible_days = sorted(days & branch_days)
            if possible_days:
                films.append({"id": slug, "title": title, "maybe": True,
                              "days": dict.fromkeys(possible_days),
                              "url": f"{VOX}/movies/{slug}#showtimes"})
    if broken:
        log(f"VOX: {len(broken)} of {len(slugs)} movie pages did not load: {broken[0]}")
        if len(broken) > len(slugs) / 2:
            raise RuntimeError(f"most VOX movie pages did not load: {broken[0]}")
    return films


def vox_branch_days(text):
    """Return the days on our branch's own page, except today."""
    branches = {html.unescape(name).strip() for name in re.findall(r'<h3 class="highlight">([^<]*)<', text)}
    if 'class="date-filter"' not in text or branches - {VOX_BRANCH}:
        raise RuntimeError(f"the VOX page for {VOX_BRANCH} no longer lists just that branch; "
                           "its layout may have changed")
    return set(vox_days(text)[1])


def vox_branch_shows(text):
    """Return (showings listed, showings that can be booked) at our branch on a movie's first day.

    A bookable showing is a link. The others are plain text marked "unavailable": full, on
    hold in other people's baskets, or not open yet. VOX doesn't say which.
    """
    def count(part):
        marks = re.findall(r'class="action showtime( unavailable)?"', part)
        return len(marks), marks.count("")

    # Each branch is a heading followed by its showings.
    branches = {html.unescape(part.split("<", 1)[0]).strip(): count(part)
                for part in text.split('<h3 class="highlight">')[1:]}
    if re.search(r'/booking/[\w-]+"', text) and not any(bookable for _, bookable in branches.values()):
        raise RuntimeError("VOX booking links found, but not their branch; its layout may have changed")
    return branches.get(VOX_BRANCH, (0, 0))


def vox_days(text):
    """Return (first day as shown on the page, all bookable dates except today)."""
    nav = re.search(r'class="date-filter".*?</nav>', text, re.S)
    nav = html.unescape(nav.group(0)) if nav else ""
    days = {f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in re.findall(r"[?&]d=(\d{8})", nav)}
    # The first day is plain text rather than a link: "Today", "Tomorrow" or "Tue 29 Dec".
    first = re.search(r"<span>\s*([^<]+?)\s*</span>", nav)
    first = first.group(1) if first else ""
    today = cairo_today()
    if first == "Tomorrow":
        days.add((today + timedelta(days=1)).isoformat())
    elif re.fullmatch(r"\w{3} \d{1,2} \w{3}", first):
        day = datetime.strptime(f"{first[4:]} {today.year}", "%d %b %Y").date()
        if day < today - timedelta(days=30):   # already next year
            day = day.replace(year=today.year + 1)
        days.add(day.isoformat())
    return first, sorted(days)


# ------------------------------------------------------------------- Scene ---

def scene_program(text):
    marker = "window.SCENE_BRANCH_PROGRAM = "
    start = (text or "").find(marker)
    if start < 0:
        raise RuntimeError("movie data missing from the Scene page; its layout may have changed")
    return json.JSONDecoder().raw_decode(text[start + len(marker):])[0]


def scene_shows(film):
    """Return {day: number of bookable showings}; 0 means none that day."""
    days = film.get("days") or {}
    if not isinstance(days, dict):   # an empty list when there are none
        return {}
    shows = {day: [show for group in groups for show in group.get("shows") or []]
             for day, groups in days.items()}
    return {day: sum(not (show.get("seats") or {}).get("sold") for show in listed)
            for day, listed in shows.items() if listed}


def check_scene(branch):
    program = scene_program(fetch(f"{SCENE}/{branch}"))
    if not program.get("films"):
        raise RuntimeError("the Scene page lists no movies at all; its layout may have changed")
    listed = {}
    for film in program["films"] + [b["movie"] for b in program.get("banners") or [] if b.get("movie")]:
        listed.setdefault(film["slug"], film)

    films = []
    for slug, film in listed.items():
        url = f"{SCENE}/{branch}/movie-details/{slug}.html"
        days = scene_shows(film)
        if film.get("preOrder") or not days:
            # The home page only covers the next 7 days. A movie's own page starts at
            # its first bookable day, so early pre-bookings show up there instead.
            text = fetch(url)
            own = scene_program(text).get("film") if text else None
            if own and own.get("slug") == slug:
                days.update(scene_shows(own))
        if days:
            films.append({"id": slug, "title": film.get("titleEn") or film["title"],
                          "cinema": "Scene Cinemas", "places": {program["branchName"]: sum(days.values())},
                          "first_day": nice_day(min(days)), "days": days,
                          "full": not any(days.values()), "url": url})
    return films


CHECKS = {
    "VOX Almaza": check_vox,
    "Scene CFC": lambda: check_scene("cfc"),
    "Scene District 5": lambda: check_scene("d5"),
}
PAGES = {
    "VOX Almaza": VOX_BRANCH_PAGE,
    "Scene CFC": f"{SCENE}/cfc#showtimes",
    "Scene District 5": f"{SCENE}/d5#showtimes",
}


# ---------------------------------------------------------------- Telegram ---

def telegram(token, method, **params):
    data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data, timeout=40) as r:
            return json.load(r)["result"]
    except urllib.error.HTTPError as error:
        try:
            reason = json.load(error).get("description", error.reason)
        except ValueError:
            reason = error.reason
        raise RuntimeError(f"Telegram said: {reason}") from None


def send(config, text, silent=False):
    telegram(config["token"], "sendMessage", chat_id=config["chat_id"], text=text,
             disable_notification="true" if silent else "false")


def showings(count):
    return f"{count} showing{'s' * (count != 1)}" if count else "nothing bookable right now"


def describe(film, heading=None):
    if not heading:
        heading = "👀 LISTED, BUT CAN'T BE BOOKED RIGHT NOW" if film["full"] else "🚨 BOOKING IS OPEN"
    lines = [heading, f"🎬 {film['title']}", film["cinema"]]
    for place, count in film["places"].items():
        if count is None:
            lines.append(f"📍 {place}: " + ("open, tap the day below to see times" if film["sure"]
                                            else "probably open, tap the day below to check"))
            continue
        first_day_only = " on the first day, but later days are listed" if not count and not film["full"] else ""
        lines.append(f"📍 {place}: {showings(count)}{first_day_only}")
    if film["first_day"]:
        lines.append(f"📅 First day: {film['first_day']}")
    if film["full"]:
        lines.append("It's either full or not open yet. I'll message you when it can be booked.")
    return "\n".join(lines + ["", film["url"]])


def describe_seats(film, days, first_time):
    if first_time:
        lines = ["🚨 BOOKING IS OPEN", "It was listed before, but this is the first time I've seen it bookable. Be quick!"]
    else:
        lines = ["💺 SEATS ARE BACK", "Not a new opening: this was already on sale, looked full, and has seats again."]
    lines += ["", f"🎬 {film['title']}", f"📍 {', '.join(film['places'])}"]
    lines += [f"📅 {nice_day(day)}: {showings(film['days'][day])}" for day in days]
    return "\n".join(lines + ["", film["url"]])


def describe_maybe(film):
    days = [nice_day(day) for day in film["days"]]
    more = f" and {len(days) - 5} more" if len(days) > 5 else ""
    return "\n".join(["🤔 MIGHT BE AT ALMAZA", f"🎬 {film['title']}",
                      "It's showing at another VOX branch, on days Almaza is open too. "
                      "I can't tell if Almaza has it, so open the link and tap one of these days to check.",
                      f"📅 {', '.join(days[:5])}{more}", "", VOX_BRANCH_PAGE])


def new_days(films, known_days, new_ids):
    """Yield (day, whether the whole day is new, movies to announce) for each day with news.

    known_days is {day: [movie ids]}; new_ids are movies that just got their own alert.
    """
    by_day = {}
    for film in films:
        for day in film["days"]:
            by_day.setdefault(day, []).append(film)
    for day in sorted(by_day):
        if day < cairo_today().isoformat():
            continue
        whole = day not in known_days
        # A new day lists every movie on it; otherwise only the movies added to it.
        listed = by_day[day] if whole else [
            f for f in by_day[day] if f["id"] not in known_days[day] and f["id"] not in new_ids]
        # A day that only has just-announced movies on it needs no second message.
        yield day, whole, listed if any(f["id"] not in new_ids for f in listed) else []


def describe_day(name, day, whole, films):
    lines = ["📅 NEW DAY OPEN" if whole else "➕ MORE MOVIES ADDED", nice_day(day), name, ""]
    for film in films:
        count = film["days"][day]
        lines.append(f"🎬 {film['title']}" + ("" if count is None else f" ({showings(count)})"))
    if name == "VOX Almaza":
        lines += ["", "Almaza is open for this day, but VOX doesn't say which movies are at which branch until you tap the day."]
    return "\n".join(lines + ["", PAGES[name]])


# ---------------------------------------------------------------- commands ---

def load_config():
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id:
        return {"token": token, "chat_id": chat_id}
    if os.environ.get("GITHUB_ACTIONS"):
        sys.exit("Add the TELEGRAM_TOKEN and TELEGRAM_CHAT_ID secrets in this project's Settings.")
    return load_json(CONFIG_FILE, None)


def need_config():
    config = load_config()
    if not config:
        sys.exit("Telegram is not connected yet. Run this first:  python movie_bot.py setup")
    return config


def cmd_setup():
    print("Paste the token BotFather gave you, then press Enter.")
    token = input("Token: ").strip()
    if not re.fullmatch(r"\d+:[\w-]+", token):
        sys.exit("That doesn't look like a bot token. It should look like 123456789:ABCdef...")
    try:
        bot = telegram(token, "getMe")
    except RuntimeError as error:
        sys.exit(f"That token did not work. {error}")
    print(f"\nFound your bot: @{bot['username']}")
    print(f"Open https://t.me/{bot['username']} in Telegram, press Start, and send it: hi")
    input("Then come back here and press Enter... ")

    for _ in range(15):
        chats = [u["message"]["chat"] for u in telegram(token, "getUpdates") if "message" in u]
        chats = [c for c in chats if c["type"] == "private"]
        if chats:
            break
        print("Waiting for your message to arrive...")
        time.sleep(2)
    else:
        sys.exit("No message arrived. Send your bot 'hi' in Telegram, then run setup again.")

    config = {"token": token, "chat_id": chats[-1]["id"]}
    send(config, "✅ Connected! I'll ping you here when a new movie opens for booking.")
    save_json(CONFIG_FILE, config)
    print(f"Connected to {chats[-1].get('first_name', 'you')}. Check Telegram for a test message.")


def cmd_all():
    """Forget what was already sent, so every movie that is open now is sent again."""
    cmd_check(resend=True)


def cmd_check(resend=False):
    config = need_config()
    state = load_json(STATE_FILE, {})
    if resend:
        state["seen"], state["days"] = {name: {} for name in CHECKS}, {}
    seen = state.setdefault("seen", {})          # {cinema: {movie id: last time it was there}}
    all_days = state.setdefault("days", {})      # {cinema: {day: [movie ids]}}
    all_full = state.setdefault("full", {})      # {cinema: {movie id: {days with nothing bookable, last "seats again" ping}}}
    all_opened = state.setdefault("opened", {})  # {cinema: {movie id: [days that have been on sale]}}
    blips = state.setdefault("blips", {})        # {cinema: last time all of it wrongly showed as full}
    all_maybes = state.setdefault("maybes", {})  # {cinema: {movie id: last time it was there}}
    failures = state.setdefault("failures", {})
    for old in (seen, all_days, all_full, all_opened, blips, all_maybes, failures):       # drop cinemas that are no longer watched
        for name in set(old) - set(CHECKS):
            del old[name]
    now = time.time()
    started = []

    def try_send(name, what, text):
        try:
            send(config, text)
        except Exception as error:  # not remembered, so it is retried next time
            log(f"{name}: {what} is open but the message failed: {error}")
            return False
        log(f"{name}: told you about {what}")
        time.sleep(1)  # Telegram allows about one message a second
        return True

    # Read all cinemas at once and handle each as soon as it answers.
    pool = ThreadPoolExecutor(len(CHECKS))
    jobs = {pool.submit(check): name for name, check in CHECKS.items()}
    for job in as_completed(jobs):
        name = jobs[job]
        try:
            films = job.result()
        except Exception as error:  # one broken site must not stop the others
            failures[name] = failures.get(name, 0) + 1
            log(f"{name}: check failed ({failures[name]} in a row): {error}")
            if failures[name] == WARN_AFTER_FAILURES:
                try:
                    send(config, f"⚠️ I haven't been able to read {name} for my last "
                                 f"{WARN_AFTER_FAILURES} checks, so check it yourself for now.\n\n{error}")
                except Exception as send_error:
                    failures[name] -= 1  # try the warning again next time
                    log(f"could not send warning: {send_error}")
            continue
        failures[name] = 0
        maybes = [film for film in films if film.get("maybe")]
        films = [film for film in films if not film.get("maybe")]
        ids = {film["id"] for film in films}

        # New movies.
        if name not in seen:
            # Already open when you started: remember these without a ping for each.
            seen[name] = dict.fromkeys(sorted(ids), now)
            started.append(f"• {name}: {len(films)} movies already on sale")
        # Refreshed once a day at most, so the saved file rarely changes (GitHub stores each change).
        known = {slug: now if slug in ids and now - last > 86400 else last
                 for slug, last in seen[name].items()}
        known = {slug: last for slug, last in known.items() if now - last < FORGET_AFTER_DAYS * 86400}
        seen[name] = known
        new_ids = ids - set(known)
        for film in films:
            if film["id"] in new_ids and try_send(name, film["title"], describe(film)):
                known[film["id"]] = now
                save_json(STATE_FILE, state)

        # Movies that might be here: one message each, unless you were already told they are here.
        told = {slug: last for slug, last in all_maybes.get(name, {}).items() if now - last < FORGET_AFTER_DAYS * 86400}
        all_maybes[name] = told
        for film in maybes:
            if film["id"] in told:
                if now - told[film["id"]] > 86400:
                    told[film["id"]] = now
            elif film["id"] not in known and try_send(name, f"{film['title']} (maybe)", describe_maybe(film)):
                told[film["id"]] = now
                save_json(STATE_FILE, state)

        # Movies that were listed with nothing bookable and now can be booked.
        today = cairo_today().isoformat()
        was_full = {slug: entry for slug, entry in all_full.get(name, {}).items() if slug in known}
        all_full[name] = was_full
        if name not in all_opened:   # first run with this list: days you were already told about were on sale
            all_opened[name] = {}
            for day, slugs in all_days.get(name, {}).items():
                for slug in slugs:
                    entry = was_full.get(slug)
                    if not entry or entry["pinged"] or day not in entry["days"]:
                        all_opened[name].setdefault(slug, []).append(day)
        opened = {slug: {day for day in days if day >= today} for slug, days in all_opened[name].items()}

        # Cinemas sometimes show everything as full for a few minutes. Movies don't sell out
        # together like that, so don't believe it, or they would all seem to reopen afterwards.
        turned = [film for film in films if any(
            count == 0 and day in opened.get(film["id"], ()) and day not in was_full.get(film["id"], {"days": ()})["days"]
            for day, count in film["days"].items())]
        if len(turned) >= 4 and len(turned) * 2 >= len(films):
            log(f"{name}: {len(turned)} of {len(films)} movies went full at once; treating it as a fault on their site")
            blips[name] = now
        blip = now - blips.get(name, 0) < BLIP_MINUTES * 60

        for film in films:
            entry = was_full.setdefault(film["id"], {"days": [], "pinged": 0})
            on_sale = opened.setdefault(film["id"], set())
            # Only a day we saw with nothing bookable counts; brand-new days get their own message below.
            now_bookable = [day for day in entry["days"] if film["days"].get(day)]
            first = [day for day in now_bookable if day not in on_sale]
            back = [day for day in now_bookable if day in on_sale]
            if first and try_send(name, f"booking for {film['title']}", describe_seats(film, first, True)):
                entry["pinged"] = now
                entry["days"] = [day for day in entry["days"] if day not in first]   # never held back
            if back and now - entry["pinged"] >= SEATS_AGAIN_HOURS * 3600:
                if try_send(name, f"seats for {film['title']}", describe_seats(film, back, False)):
                    entry["pinged"] = now
                    entry["days"] = [day for day in entry["days"] if day not in back]
            unbookable = {day for day, count in film["days"].items()
                          if count == 0 and not (blip and day in on_sale)}
            entry["days"] = sorted({day for day in entry["days"] if day >= today} | unbookable)
            on_sale |= {day for day, count in film["days"].items() if count != 0 and day not in entry["days"]}
            if not entry["days"] and now - entry["pinged"] >= SEATS_AGAIN_HOURS * 3600:
                del was_full[film["id"]]
        all_opened[name] = {slug: sorted(days) for slug, days in sorted(opened.items()) if days}
        save_json(STATE_FILE, state)

        # New days.
        first_look = name not in all_days
        days = {day: known_ids for day, known_ids in all_days.get(name, {}).items()
                if day >= cairo_today().isoformat()}
        all_days[name] = days
        for day, whole, listed in new_days(films, days, new_ids):
            if listed and not first_look and not try_send(
                    name, nice_day(day), describe_day(name, day, whole, listed)):
                continue
            days[day] = sorted(set(days.get(day, [])) | {f["id"] for f in films if day in f["days"]})
            save_json(STATE_FILE, state)
        log(f"{name}: OK, {len(films)} movies listed, {sum(f['full'] for f in films)} not bookable, {len(new_ids)} new")

    message = silent = None
    if started:
        message = "👀 Now watching. I'll ping you for anything new.\n" + "\n".join(started)
    elif HEARTBEAT_DAYS and now - state.setdefault("heartbeat", now) > HEARTBEAT_DAYS * 86400:
        message, silent = "🍿 Weekly check-in: still watching for new bookings.", True
    if message:
        try:
            send(config, message, silent=bool(silent))
            state["heartbeat"] = now
        except Exception as error:
            log(f"could not send status message: {error}")
    save_json(STATE_FILE, state)


def cmd_demo():
    """Run the real detection and send samples. Saves nothing."""
    config = load_config()
    broken = []

    def show(text):
        text = "(This is only a test)\n" + text
        print("\nSample message:\n" + text)
        if config:
            send(config, text)

    for name, check in CHECKS.items():
        try:
            films = [film for film in check() if not film.get("maybe")]
        except Exception as error:
            broken.append(name)
            print(f"\n=== {name}: COULD NOT READ IT: {error}")
            continue
        print(f"\n=== {name}: {len(films)} movies on sale")
        for film in films:
            print(f"  - {film['title']}  (first day: {film['first_day']}; {len(film['days'])} days{'; NOT BOOKABLE' * film['full']})")
        if films:
            show(describe(films[-1]))
        days = list(new_days(films, {}, set()))
        if days:
            show(describe_day(name, *days[-1]))
    print("\nSamples sent to Telegram too." if config else "\n(Run setup to get these in Telegram.)")
    if broken:
        sys.exit(f"Could not read: {', '.join(broken)}")


def powershell(script):
    return subprocess.run(["powershell", "-NoProfile", "-Command", script]).returncode


def install_script():
    pythonw = Path(sys.executable).with_name("pythonw.exe")   # runs without a window
    python = pythonw if pythonw.exists() else Path(sys.executable)

    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    argument = f'"{Path(__file__).resolve()}" check'
    return f"""
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute {quote(python)} -Argument {quote(argument)} -WorkingDirectory {quote(HERE)}
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes {CHECK_EVERY_MINUTES})
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 8)
"""


def cmd_install():
    if sys.platform != "win32":
        sys.exit("install is for Windows. Elsewhere, run 'python movie_bot.py check' from cron.")
    need_config()
    script = install_script() + (
        f"Register-ScheduledTask -TaskName {TASK_NAME} -Action $action -Trigger $trigger "
        "-Settings $settings -Force | Out-Null")
    if powershell(script):
        sys.exit("Windows refused to create the scheduled task; see the message above.")
    print(f"Done. Checking every {CHECK_EVERY_MINUTES} minutes while this PC is on and you're signed in.")
    print("If you move this folder, run install again from the new place.")


def cmd_uninstall():
    if powershell(f"Unregister-ScheduledTask -TaskName {TASK_NAME} -Confirm:$false -ErrorAction Stop"):
        sys.exit("Nothing was removed; see the message above.")
    print("Automatic checks stopped.")


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    command = sys.argv[1] if len(sys.argv) == 2 else "help"
    if command in ("setup", "demo", "check", "all", "install", "uninstall"):
        globals()[f"cmd_{command}"]()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
