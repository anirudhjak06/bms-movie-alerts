#!/usr/bin/env python3
"""
BMS Movie Alerts: get alerted the moment a BookMyShow show opens for booking.

Watches one or more cinema pages for one or more dates and alerts you when your
movie (optionally in a specific language and format) has shows listed with at least
2 seats free, optionally only for shows starting within a time window you choose.

Alerts: a loud alarm on your Android phone (Termux) or a spoken alert on macOS,
plus an optional Telegram message.

Usage:
  python bms_watch.py            start watching (Ctrl+C to stop)
  python bms_watch.py --list     show which movies, languages and formats are listed
  python bms_watch.py --once     run one check and print the result
  python bms_watch.py --test     test the alarm (and Telegram, if set up)
  python bms_watch.py --config other.env   use a different settings file

Settings: config.env next to this script (copy config.example.env). See README.md.
Only standard-library Python is needed, plus Chromium (see README).
"""
import datetime
import hashlib
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.2.0"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MIN_INTERVAL = 60  # be polite to BookMyShow: never check more often than this

DEFAULTS = {
    "CINEMA_URL": "",
    "DATES": "",
    "MOVIE": "",
    "LANGUAGE": "",
    "FORMAT": "",
    "SHOW_TIME_FROM": "",
    "SHOW_TIME_TO": "",
    "CHECK_EVERY_SECONDS": "150",
    "JITTER_SECONDS": "20",
    "FETCH_MODE": "chromium",
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_CHAT_ID": "",
    "PHONE_ALARM": "true",
    "ALARM_ROUNDS": "15",
    "NOTIFY_WHEN_DATE_OPENS": "true",
    "HEARTBEAT_HOUR": "9",
    "FAIL_ALERT_AFTER": "5",
    "STOP_AFTER_FOUND": "false",
    "CHROMIUM_PATH": "",
    "STATE_FILE": "",
}
CFG = dict(DEFAULTS)

UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/149.0.0.0 Mobile Safari/537.36")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# BookMyShow's "AvailStatus" codes, as its seat-selection screen labels them.
SEAT_STATUS = {"0": "Sold Out", "1": "Almost Full", "2": "Filling Fast", "3": "Available"}
# Only these are sure to have at least 2 seats left. "Almost Full" can mean a single seat.
BOOKABLE_STATUSES = {"2", "3"}


# --------------------------------------------------------------------------- config

class ConfigError(Exception):
    pass


def load_config(path):
    if not os.path.exists(path):
        raise ConfigError(
            f"Settings file not found: {path}\n"
            "Copy config.example.env to config.env and fill it in (see README, step 5).")
    for n, raw in enumerate(open(path, encoding="utf-8"), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{path} line {n}: expected KEY=VALUE, got: {line}")
        k, v = line.split("=", 1)
        k = k.strip().upper()
        v = v.split(" #")[0].strip().strip('"').strip("'")
        if k not in DEFAULTS:
            print(f"Warning: unknown setting {k} in {path} (ignored)")
            continue
        CFG[k] = v


def parse_cinemas():
    urls = [u.strip() for u in re.split(r"[,\s]+", CFG["CINEMA_URL"]) if u.strip()]
    if not urls:
        raise ConfigError("CINEMA_URL is empty. Paste the cinema page link from BookMyShow (README, step 4).")
    out = []
    for u in urls:
        m = re.search(r"bookmyshow\.com/cinemas/([^/]+)/([^/]+)/buytickets/([^/?#]+)", u)
        if not m:
            raise ConfigError(
                f"This doesn't look like a BookMyShow cinema page link:\n  {u}\n"
                "It should look like https://in.bookmyshow.com/cinemas/<city>/<cinema>/buytickets/<CODE>/<date>")
        out.append({"city": m.group(1), "slug": m.group(2), "code": m.group(3)})
    return out


def parse_dates():
    raw = [d.strip() for d in re.split(r"[,\s]+", CFG["DATES"]) if d.strip()]
    if not raw:
        raise ConfigError("DATES is empty. Example: DATES=2026-12-18  (several: 2026-12-18,2026-12-19)")
    dates = []
    for d in raw:
        digits = d.replace("-", "").replace("/", "")
        try:
            if len(digits) != 8 or not digits.isdigit():
                raise ValueError
            datetime.datetime.strptime(digits, "%Y%m%d")
        except ValueError:
            raise ConfigError(f"Bad date '{d}'. Use YEAR-MONTH-DAY with 2-digit month and day, "
                              "e.g. 18 Dec 2026 = 2026-12-18 (not 18-12-2026)")
        dates.append(digits)
    return sorted(set(dates))


def as_list(value):
    return [norm(x) for x in value.split(",") if x.strip()]


def clock_minutes(text):
    """'14:00', '2:00 PM', '2 PM' or '02:00PM' -> minutes after midnight; None if not a time."""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([AP])\.?M\.?", norm(text)) or \
        re.fullmatch(r"(\d{1,2}):(\d{2})()", norm(text))
    if not m:
        return None
    h, mins, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if mins > 59 or (ampm and not 1 <= h <= 12) or (not ampm and h > 23):
        return None
    if ampm:
        h = h % 12 + (12 if ampm == "P" else 0)
    return h * 60 + mins


def time_window():
    """(from, to) in minutes after midnight from SHOW_TIME_FROM / SHOW_TIME_TO, or None for no limit."""
    raw_from, raw_to = CFG["SHOW_TIME_FROM"].strip(), CFG["SHOW_TIME_TO"].strip()
    if not raw_from and not raw_to:
        return None
    bounds = []
    for name, raw, default in (("SHOW_TIME_FROM", raw_from, 0), ("SHOW_TIME_TO", raw_to, 23 * 60 + 59)):
        mins = clock_minutes(raw) if raw else default
        if mins is None:
            raise ConfigError(f"Bad {name} '{raw}'. Use a time like 14:00 or 2:00 PM "
                              "(leave it empty for no limit).")
        bounds.append(mins)
    return tuple(bounds)


def in_window(mins, window):
    if window is None:
        return True
    start, end = window
    if start <= end:
        return start <= mins <= end
    return mins >= start or mins <= end  # window crosses midnight, e.g. 22:00 to 01:00


def fmt_clock(mins):
    return datetime.time(mins // 60, mins % 60).strftime("%I:%M %p").lstrip("0")


def validate():
    cinemas, dates = parse_cinemas(), parse_dates()
    if not CFG["MOVIE"].strip():
        raise ConfigError("MOVIE is empty. Example: MOVIE=Avengers")
    time_window()  # raise a clear error now for a bad SHOW_TIME_FROM / SHOW_TIME_TO
    if int(CFG["CHECK_EVERY_SECONDS"]) < MIN_INTERVAL:
        print(f"Note: CHECK_EVERY_SECONDS raised to {MIN_INTERVAL} (minimum, to avoid getting blocked).")
        CFG["CHECK_EVERY_SECONDS"] = str(MIN_INTERVAL)
    return cinemas, dates


# --------------------------------------------------------------------------- helpers

def norm(s):
    return " ".join(str(s or "").upper().split())


def log(*a):
    print(datetime.datetime.now().strftime("%d %b %H:%M:%S"), *a, flush=True)


def today_ist():
    return datetime.datetime.now(IST).strftime("%Y%m%d")


def pretty_date(code):
    return datetime.datetime.strptime(code, "%Y%m%d").strftime("%a %d %b")


def page_url(cinema, date):
    return (f"https://in.bookmyshow.com/cinemas/{cinema['city']}/{cinema['slug']}"
            f"/buytickets/{cinema['code']}/{date}")


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def target_label():
    bits = [CFG["MOVIE"]]
    if CFG["LANGUAGE"]:
        bits.append(CFG["LANGUAGE"])
    if CFG["FORMAT"]:
        bits.append(CFG["FORMAT"])
    window = time_window()
    if window:
        bits.append(f"shows {fmt_clock(window[0])} to {fmt_clock(window[1])}")
    return " / ".join(bits)


# --------------------------------------------------------------------------- state

def state_path():
    if CFG["STATE_FILE"]:
        return os.path.expanduser(CFG["STATE_FILE"])
    key = "|".join([CFG["CINEMA_URL"], CFG["DATES"], CFG["MOVIE"], CFG["LANGUAGE"], CFG["FORMAT"]])
    return os.path.join(SCRIPT_DIR, f".state-{hashlib.sha1(key.encode()).hexdigest()[:10]}.json")


def load_state():
    try:
        return json.load(open(state_path()))
    except Exception:
        return {"alerted": [], "date_open": [], "fails": 0, "heartbeat": "", "found_any": False}


def save_state(st):
    json.dump(st, open(state_path(), "w"))


# --------------------------------------------------------------------------- fetching

def parse_html(html, how):
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*([\s\S]*?)</script>", html)
    if not m:
        title = re.search(r"<title>([^<]*)", html)
        hint = f' (page title: "{title.group(1).strip()}")' if title else ""
        raise RuntimeError(f"No showtime data in the page via {how}{hint}. Possibly blocked by a bot check.")
    return json.loads(m.group(1).strip().rstrip(";"))


def find_chromium():
    if CFG["CHROMIUM_PATH"]:
        return CFG["CHROMIUM_PATH"]
    for name in ("chromium-browser", "chromium", "google-chrome", "google-chrome-stable"):
        if shutil.which(name):
            return shutil.which(name)
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if os.path.exists(mac):
        return mac
    return None


def fetch_chromium(url):
    exe = find_chromium()
    if not exe:
        raise RuntimeError("Chromium not found. On Termux: pkg install x11-repo && pkg install chromium")
    # These exact options are verified to get through on Termux. Note: plain "--headless",
    # not "--headless=new", and a normal phone user agent (headless Chrome's default is blocked).
    r = subprocess.run([exe, "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                        f"--user-agent={UA}", "--dump-dom", url],
                       capture_output=True, text=True, timeout=120)
    if not r.stdout.strip():
        raise RuntimeError("Chromium returned an empty page (it may have crashed; try again).")
    return parse_html(r.stdout, "chromium")


def fetch_plain(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,*/*;q=0.8", "Accept-Language": "en-IN,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return parse_html(r.read().decode("utf-8", "replace"), "plain request")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"BookMyShow returned HTTP {e.code}")


def fetch_state(url):
    mode = CFG["FETCH_MODE"].lower()
    if mode == "plain":
        return fetch_plain(url)
    if mode == "auto":
        try:
            return fetch_plain(url)
        except RuntimeError:
            return fetch_chromium(url)
    return fetch_chromium(url)


# --------------------------------------------------------------------------- parsing

def extract(state, date):
    """Return the page's date status and every movie/language/format with its shows."""
    queries = ((state or {}).get("venueShowtimesFunctionalApi") or {}).get("queries") or {}
    q = next((x for x in queries.values()
              if isinstance(x, dict) and (x.get("data") or {}).get("showDetailsTransformed")), None)
    if not q:
        raise RuntimeError("BookMyShow page layout changed: showtimes not found. The script needs an update.")
    d = q["data"]
    t = d["showDetailsTransformed"]
    served = str(t.get("Date"))
    entry = next((x for x in d.get("ShowDatesArray") or [] if x.get("DateCode") == date), None)
    # A date that isn't open yet redirects to today's page, so "served == date" means open.
    is_open = served == date or (entry is not None and entry.get("isDisabled") is False)
    listings = []
    for ev in t.get("Event") or []:
        for ch in ev.get("ChildEvents") or []:
            listings.append({
                "movie": ev.get("EventTitle", ""),
                "language": ch.get("EventLanguage", ""),
                "format": ch.get("EventDimension", ""),
                "shows": [{"time": s.get("ShowTime"), "screen": s.get("ScreenName") or "",
                           "id": str(s.get("SessionId")), "min": s.get("MinPrice"), "max": s.get("MaxPrice"),
                           "time_code": s.get("ShowTimeCode"), "status": s.get("AvailStatus"),
                           "category_statuses": [c.get("AvailStatus") for c in s.get("Categories") or []
                                                 if isinstance(c, dict)]}
                          for s in ch.get("ShowTimes") or []],
            })
    venue = (t.get("Venues") or {}).get("VenueName") or ""
    return {"served_date": served, "is_open": is_open, "venue": venue, "listings": listings,
            "date_known": entry is not None}


def matches(listing):
    if norm(CFG["MOVIE"]) not in norm(listing["movie"]):
        return False
    langs, fmts = as_list(CFG["LANGUAGE"]), as_list(CFG["FORMAT"])
    if langs and norm(listing["language"]) not in langs:
        return False
    if fmts and norm(listing["format"]) not in fmts:
        return False
    return True


def show_minutes(show):
    """Show start as minutes after midnight, in the cinema's local time as BookMyShow lists it."""
    code = str(show.get("time_code") or "")
    if re.fullmatch(r"\d{4}", code) and int(code[:2]) < 24 and int(code[2:]) < 60:
        return int(code[:2]) * 60 + int(code[2:])
    return clock_minutes(show.get("time") or "")


def seat_status(show):
    """Best seat status of the show: its best seat category, else the show-level status; None if unknown."""
    known = [str(x) for x in show.get("category_statuses") or [] if str(x) in SEAT_STATUS]
    if not known and str(show.get("status")) in SEAT_STATUS:
        known = [str(show.get("status"))]
    return max(known) if known else None


def skip_reason(show, window):
    """Why a matching show must not alert, or None if it should. Anything uncertain is skipped."""
    mins = show_minutes(show)
    if window is not None and mins is None:
        return "show time unreadable"
    if not in_window(mins, window):
        return "outside time window"
    status = seat_status(show)
    if status is None:
        return "seat status unknown"
    if status not in BOOKABLE_STATUSES:
        return f"{SEAT_STATUS[status]}, fewer than 2 seats for sure"
    return None


def check(cinema, date):
    info = extract(fetch_state(page_url(cinema, date)), date)
    window = time_window()
    shows, skipped, others = [], [], set()
    if info["served_date"] == date:
        for l in info["listings"]:
            if matches(l):
                for s in l["shows"]:
                    show = {**s, "language": l["language"], "format": l["format"]}
                    reason = skip_reason(show, window)
                    if reason:
                        skipped.append({**show, "skip_reason": reason})
                    else:
                        shows.append({**show, "seats": SEAT_STATUS[seat_status(show)]})
            elif norm(CFG["MOVIE"]) in norm(l["movie"]):
                others.add(f"{l['language']} {l['format']}")
    return {**info, "shows": shows, "skipped": skipped, "other_formats": sorted(others)}


# --------------------------------------------------------------------------- alerts

def telegram(text):
    tok, chat = CFG["TELEGRAM_BOT_TOKEN"], CFG["TELEGRAM_CHAT_ID"]
    if not tok or not chat:
        return False  # Telegram is optional
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=30).read()
        return True
    except urllib.error.HTTPError as e:
        hint = {401: "bot token is wrong", 400: "chat ID is wrong, or you never messaged the bot"}.get(e.code, "")
        log(f"Telegram error {e.code} {hint}")
    except Exception as e:
        log("Telegram error:", e)
    return False


def _run(*args):
    try:
        subprocess.run(args, timeout=60, capture_output=True)
    except Exception:
        pass


def strip_html(s):
    return re.sub(r"<[^>]+>", "", s).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def notify(html, title="BMS Movie Alerts"):
    """Status message: phone notification (Termux) or Mac notification, plus Telegram if set up."""
    plain = strip_html(html)
    if shutil.which("termux-notification"):
        _run("termux-notification", "--id", "bms-status", "--title", title, "--content", plain)
    elif platform.system() == "Darwin":
        _run("osascript", "-e", f'display notification {json.dumps(plain)} with title {json.dumps(title)}')
    telegram(html)


def alarm(text, rounds=None):
    if CFG["PHONE_ALARM"].lower() != "true":
        return
    rounds = rounds or int(CFG["ALARM_ROUNDS"])
    if shutil.which("termux-tts-speak"):  # Android (Termux:API)
        _run("termux-notification", "--id", "bms", "--title", "BOOKING OPEN", "--content", text,
             "--priority", "max", "--sound", "--vibrate", "1000,500,1000,500,1000")
        _run("termux-volume", "alarm", "15")
        for _ in range(rounds):
            _run("termux-vibrate", "-f", "-d", "2000")
            _run("termux-tts-speak", "-s", "ALARM", "-r", "0.9", text)
            time.sleep(1)
    elif platform.system() == "Darwin" and shutil.which("say"):  # macOS
        _run("osascript", "-e", f'display notification "{text}" with title "BOOKING OPEN"')
        for _ in range(rounds):
            _run("say", text)
    else:
        for _ in range(rounds):
            print("\a*** BOOKING OPEN ***", text, flush=True)
            time.sleep(1)


def alert_found(result, cinema, date, fresh_ids):
    lines = []
    for s in result["shows"]:
        price = ""
        try:
            if s["min"]:
                lo, hi = round(float(s["min"])), round(float(s["max"] or s["min"]))
                price = f" (Rs {lo}" + (f"-{hi}" if hi != lo else "") + ")"
        except ValueError:
            pass
        tag = "NEW " if s["id"] in fresh_ids else ""
        lines.append(f"{tag}{esc(s['time'])} {esc(s['language'])} {esc(s['format'])}"
                     + (f" - {esc(s['screen'])}" if s["screen"] else "") + price + f" [{s['seats']}]")
    url = page_url(cinema, date)
    telegram(f"<b>BOOKING OPEN: {esc(target_label())}</b>\n{pretty_date(date)}, {esc(result['venue'])}\n\n"
             + "\n".join(lines) + f'\n\n<a href="{url}">Book now on BookMyShow</a>')
    times = ", ".join(sorted({s["time"] for s in result["shows"] if s["id"] in fresh_ids}))
    speech = f"Booking open. {CFG['MOVIE']}. {pretty_date(date)}. Shows at {times}."
    alarm(speech)


# --------------------------------------------------------------------------- commands

def cmd_list(cinemas, dates):
    for c in cinemas:
        for d in dates:
            info = extract(fetch_state(page_url(c, d)), d)
            print(f"\n=== {info['venue'] or c['slug']} | {pretty_date(d)} ===")
            if info["served_date"] != d:
                print(f"Not open for booking yet. BookMyShow showed {pretty_date(info['served_date'])} instead,")
                print("listed below so you can copy the exact LANGUAGE / FORMAT spelling:")
            by_movie = {}
            for l in info["listings"]:
                by_movie.setdefault(l["movie"], []).append(l)
            for movie, ls in by_movie.items():
                print(f"\n  MOVIE: {movie}")
                for l in ls:
                    print(f"    LANGUAGE={l['language']:<10} FORMAT={l['format']:<18} ({len(l['shows'])} shows)")
    print()


def cmd_once(cinemas, dates):
    for c in cinemas:
        for d in dates:
            r = check(c, d)
            print(json.dumps({"cinema": r["venue"] or c["slug"], "date": d, "date_open": r["is_open"],
                              "page_showed_date": r["served_date"], "matching_shows": r["shows"],
                              "skipped_shows": r["skipped"],
                              "other_formats_of_movie": r["other_formats"]}, indent=2))


def cmd_test():
    print("Alarm: playing a short test alarm now...")
    if CFG["PHONE_ALARM"].lower() != "true":
        print("  (PHONE_ALARM=false, so no alarm. Set it to true in config.env.)")
    elif not shutil.which("termux-tts-speak") and platform.system() != "Darwin":
        print("  Termux:API tools not found: run  pkg install termux-api  and install the Termux:API app.")
    alarm("This is a test alarm from BMS Movie Alerts.", rounds=2)
    if CFG["TELEGRAM_BOT_TOKEN"] and CFG["TELEGRAM_CHAT_ID"]:
        ok = telegram(f"Test from BMS Movie Alerts. Telegram works.\nWatching: {esc(target_label())}")
        print("Telegram:", "sent" if ok else "NOT sent (see message above)")
    else:
        print("Telegram: not set up (optional), skipped.")
    print("Test finished.")


def watch(cinemas, dates):
    st = load_state()
    interval, jitter = int(CFG["CHECK_EVERY_SECONDS"]), int(CFG["JITTER_SECONDS"])
    fail_after = int(CFG["FAIL_ALERT_AFTER"])
    if shutil.which("termux-wake-lock"):
        _run("termux-wake-lock")
    log(f"BMS Movie Alerts {VERSION}: watching {target_label()} | {len(cinemas)} cinema(s) | "
        f"dates {', '.join(pretty_date(d) for d in dates)} | every ~{interval}s. Ctrl+C to stop.")

    while True:
        active = [d for d in dates if d >= today_ist()]
        if not active:
            log("All dates have passed. Stopping.")
            notify(f"BMS Movie Alerts stopped: all dates for {esc(target_label())} have passed.")
            break
        for c in cinemas:
            for d in active:
                try:
                    r = check(c, d)
                except Exception as e:
                    st["fails"] += 1
                    log(f"check failed ({st['fails']} in a row): {e}")
                    n = st["fails"]
                    if n == fail_after or (n > fail_after and (n - fail_after) % 25 == 0):
                        notify(f"<b>BMS Movie Alerts problem:</b> {n} checks in a row failed.\n{esc(e)}")
                    continue
                st["fails"] = 0
                key = f"{c['code']}:{d}"
                log(f"{c['slug']} {d}: open={r['is_open']} matching_shows={len(r['shows'])}"
                    + "".join(f" | skipped {s['time']}: {s['skip_reason']}" for s in r["skipped"]))
                unreadable = [s for s in r["skipped"] if s["skip_reason"] in ("seat status unknown",
                                                                              "show time unreadable")]
                if unreadable and key not in st.setdefault("format_warned", []):
                    notify(f"<b>BMS Movie Alerts problem:</b> {len(unreadable)} show(s) of {esc(target_label())} "
                           f"on {pretty_date(d)} at {esc(r['venue'])} could not be checked "
                           f"({esc(unreadable[0]['skip_reason'])}), so no alert was sent for them. "
                           "BookMyShow may have changed its page; the script may need an update.\n\n"
                           f'<a href="{page_url(c, d)}">Open BookMyShow</a>')
                    st["format_warned"].append(key)
                if r["shows"]:
                    seen = set(st["alerted"])
                    fresh = {f"{key}:{s['id']}" for s in r["shows"]} - seen
                    if fresh:
                        alert_found(r, c, d, {x.rsplit(':', 1)[1] for x in fresh})
                        st["alerted"] = sorted(seen | fresh)
                        st["found_any"] = True
                elif (not r["skipped"] and r["is_open"] and key not in st["date_open"]
                      and CFG["NOTIFY_WHEN_DATE_OPENS"].lower() == "true"):
                    # Listed shows that were skipped (time window / seats) send nothing, not even this.
                    others = ", ".join(r["other_formats"]) or "no shows of this movie yet"
                    notify(f"<b>{pretty_date(d)} booking is open</b> at {esc(r['venue'])}, but nothing matches "
                             f"{esc(target_label())} yet. Still watching.\nOther formats: {esc(others)}\n\n"
                             f'<a href="{page_url(c, d)}">Open BookMyShow</a>')
                    st["date_open"].append(key)
                save_state(st)
                time.sleep(random.uniform(2, 6))  # small gap between pages

        hb = CFG["HEARTBEAT_HOUR"].strip()
        now = datetime.datetime.now(IST)
        if hb and now.hour >= int(hb) and st["heartbeat"] != now.strftime("%Y%m%d"):
            telegram(f"BMS Movie Alerts is running: {esc(target_label())}, "
                     f"{', '.join(pretty_date(d) for d in active)}. Nothing yet.")
            st["heartbeat"] = now.strftime("%Y%m%d")
        save_state(st)

        if st["found_any"] and CFG["STOP_AFTER_FOUND"].lower() == "true":
            log("Found shows and STOP_AFTER_FOUND=true. Stopping.")
            break
        time.sleep(max(MIN_INTERVAL, interval + random.randint(-jitter, jitter)))
    if shutil.which("termux-wake-unlock"):
        _run("termux-wake-unlock")


def main():
    args = sys.argv[1:]
    cfg_path = os.path.join(SCRIPT_DIR, "config.env")
    if "--config" in args:
        i = args.index("--config")
        cfg_path = os.path.expanduser(args[i + 1])
    if "--version" in args:
        print(VERSION)
        return
    try:
        load_config(cfg_path)
        if "--test" in args:
            cmd_test()
            return
        cinemas, dates = validate()
        if "--list" in args:
            cmd_list(cinemas, dates)
        elif "--once" in args:
            cmd_once(cinemas, dates)
        else:
            watch(cinemas, dates)
    except ConfigError as e:
        print(f"\nSettings problem:\n{e}\n")
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
