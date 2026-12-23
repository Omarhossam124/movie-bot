"""Telegram alert for every new movie that opens for booking.

Watches VOX Cinemas Egypt, Scene Cinemas CFC and Scene Cinemas District 5.
Needs only Python 3.9+ (nothing to pip install).

    python movie_bot.py setup         connect your Telegram bot (do this first)
    python movie_bot.py demo          prove it works: sends one sample per cinema
    python movie_bot.py check         check the cinemas once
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
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- settings ---

CHECK_EVERY_MINUTES = 10
HEARTBEAT_DAYS = 7          # quiet "still watching" message; 0 turns it off
WARN_AFTER_FAILURES = 12    # failed checks in a row before you are warned
FORGET_AFTER_DAYS = 30      # a movie gone this long pings again if it comes back

VOX = "https://egy.voxcinemas.com"
SCENE = "https://scenecinemas.com/english"

# ------------------------------------------------------------------- files ---

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"   # holds your bot token: keep it private
STATE_FILE = HERE / "state.json"     # remembers which movies you already know about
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
    """Return the page text, or None if the page does not exist.

    Uses http.client because urllib always sends "Connection: close", and the
    VOX server never answers requests that do.
    """
    headers = {"User-Agent": "movie-booking-alert/1.0", "Accept": "*/*", "Connection": "keep-alive"}
    for _ in range(5):  # follow a few redirects
        parts = urllib.parse.urlsplit(url)
        connection = http.client.HTTPSConnection(parts.netloc, timeout=25)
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


# Each cinema check below takes the set of movies you already know about and returns
#   (every movie id on its pages right now, [details of each NEW movie open for booking])

# --------------------------------------------------------------------- VOX ---

def check_vox(known):
    films = {}
    for page in ("whatson", "comingsoon"):
        text = fetch(f"{VOX}/movies/{page}") or ""
        cards = re.findall(r'data-slug="([^"]+)"[^>]*?data-title="([^"]*)"', text)
        if not cards:
            raise RuntimeError(f"no movies found on the VOX '{page}' page; its layout may have changed")
        for slug, title in cards:
            # Coming-soon movies count only once they have a link to showtimes.
            if page == "whatson" or f"/movies/{slug}#showtimes" in text:
                films[slug] = html.unescape(title)

    new = []
    for slug, title in films.items():
        if slug not in known:
            url = f"{VOX}/movies/{slug}"
            places, first_day = parse_vox_film(fetch(url) or "")
            if places:
                new.append({"id": slug, "title": title, "cinema": "VOX Cinemas",
                            "places": places, "first_day": first_day, "url": url + "#showtimes"})
    return set(films), new


def parse_vox_film(text):
    """Return ({branch: number of bookable showings}, first bookable day)."""
    def count(part):
        return len(set(re.findall(r'/booking/([\w-]+)"', part)))

    places = {}
    # Each branch is a heading followed by its booking links.
    for block in text.split('<h3 class="highlight">')[1:]:
        if count(block):
            places[html.unescape(block.split("<", 1)[0]).strip()] = count(block)
    if not places and count(text):
        places["Egypt"] = count(text)
    day = re.search(r'class="date-filter".*?<li>\s*<(?:span|a)[^>]*>([^<]+)<', text, re.S)
    return places, html.unescape(day.group(1)).strip() if day else ""


# ------------------------------------------------------------------- Scene ---

def scene_program(text):
    marker = "window.SCENE_BRANCH_PROGRAM = "
    start = (text or "").find(marker)
    if start < 0:
        raise RuntimeError("movie data missing from the Scene page; its layout may have changed")
    return json.JSONDecoder().raw_decode(text[start + len(marker):])[0]


def scene_shows(film):
    """Return {day: number of bookable showings}."""
    days = film.get("days") or {}
    if not isinstance(days, dict):   # an empty list when there are none
        return {}
    counts = {day: sum(len(group.get("shows") or []) for group in groups)
              for day, groups in days.items()}
    return {day: count for day, count in counts.items() if count}


def check_scene(branch, known):
    program = scene_program(fetch(f"{SCENE}/{branch}"))
    if not program.get("films"):
        raise RuntimeError("the Scene page lists no movies at all; its layout may have changed")
    films = {}
    for film in program["films"] + [b["movie"] for b in program.get("banners") or [] if b.get("movie")]:
        films.setdefault(film["slug"], film)

    new = []
    for slug, film in films.items():
        if slug in known:
            continue
        url = f"{SCENE}/{branch}/movie-details/{slug}.html"
        shows = scene_shows(film)
        if not shows:
            # The home page only covers the next 7 days. A movie's own page starts at
            # its first bookable day, so early pre-bookings show up there instead.
            text = fetch(url)
            own = scene_program(text).get("film") if text else None
            if own and own.get("slug") == slug:
                shows = scene_shows(own)
        if shows:
            new.append({"id": slug, "title": film.get("titleEn") or film["title"],
                        "cinema": "Scene Cinemas", "places": {program["branchName"]: sum(shows.values())},
                        "first_day": f"{datetime.fromisoformat(min(shows)):%a %d %b %Y}", "url": url})
    return set(films), new


CHECKS = {
    "VOX Cinemas Egypt": check_vox,
    "Scene CFC": lambda known: check_scene("cfc", known),
    "Scene District 5": lambda known: check_scene("d5", known),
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


def describe(film):
    lines = ["🚨 BOOKING IS OPEN", f"🎬 {film['title']}", film["cinema"]]
    lines += [f"📍 {place}: {count} showing{'s' * (count != 1)}" for place, count in film["places"].items()]
    if film["first_day"]:
        lines.append(f"📅 First day: {film['first_day']}")
    return "\n".join(lines + ["", film["url"]])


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


def cmd_check():
    config = need_config()
    state = load_json(STATE_FILE, {})
    seen = state.setdefault("seen", {})          # {cinema: {movie id: last time it was there}}
    failures = state.setdefault("failures", {})
    now = time.time()
    started = []

    for name, check in CHECKS.items():
        first_run = name not in seen
        known = dict(seen.get(name, {}))
        try:
            present, new = check(set(known))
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

        # Refreshed once a day at most, so the saved file rarely changes (GitHub stores each change).
        known = {slug: now if slug in present and now - last > 86400 else last
                 for slug, last in known.items()}
        known = {slug: last for slug, last in known.items() if now - last < FORGET_AFTER_DAYS * 86400}
        if first_run:
            # Already open when you started: remember these without a ping for each.
            known.update({film["id"]: now for film in new})
            started.append(f"• {name}: {len(new)} movies already open")
            log(f"{name}: first check, {len(new)} movies already open")
        else:
            pinged = 0
            for film in new:
                try:
                    send(config, describe(film))
                except Exception as error:  # not remembered, so it is retried next time
                    log(f"{name}: {film['title']} is open but the message failed: {error}")
                    continue
                pinged += 1
                known[film["id"]] = now
                seen[name] = known
                save_json(STATE_FILE, state)
                log(f"{name}: pinged you about {film['title']}")
            log(f"{name}: OK, {len(present)} movies, {pinged} new")
        seen[name] = known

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
    """Run the real detection and show one open movie per cinema. Saves nothing."""
    config = load_config()
    broken = []
    for name, check in CHECKS.items():
        try:
            _, films = check(set())
        except Exception as error:
            broken.append(name)
            print(f"\n=== {name}: COULD NOT READ IT: {error}")
            continue
        print(f"\n=== {name}: {len(films)} movies open for booking")
        for film in films:
            print(f"  - {film['title']}  ({film['first_day']}, {sum(film['places'].values())} showings)")
        if films:
            sample = "(This is only a test)\n" + describe(films[-1])
            print("\nSample message:\n" + sample)
            if config:
                send(config, sample)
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
    if command in ("setup", "demo", "check", "install", "uninstall"):
        globals()[f"cmd_{command}"]()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
