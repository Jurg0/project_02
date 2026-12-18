#!/usr/bin/env python3
"""Watch a cleverQ appointment page and notify when appointments are bookable.

The page is a JavaScript app, so instead of driving a browser this script makes
the same requests the page makes when you click
  Gesundheitsamt -> Bereich -> Anliegen -> "Weiter zur Terminauswahl":

  1. load the page (yields the session cookie, CSRF token and booking session key)
  2. /sites/info                           -> the services ("Bereich 1", ...)
  3. /appointments/available_days          -> days with free appointments
  4. /appointments/available_time_slots    -> the times on those days

It only reads availability. It never reserves or books anything.

Usage:
  python3 termin_watch.py                        # check every 10 minutes
  python3 termin_watch.py --service "Bereich 2"  # only watch one area
  python3 termin_watch.py --ntfy TOPIC           # also push to your phone (ntfy app)
  python3 termin_watch.py --once                 # single check (exit 0 = found)
  python3 termin_watch.py --test-notify          # check that notifications show

Phone push: install the ntfy app, subscribe to a topic name of your choice and
pass the same name with --ntfy. Anyone who knows the topic name can read and
send its messages, so use a long random one.

Needs only the Python standard library (3.8+).
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import http.cookiejar
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

DEFAULT_URL = (
    "https://cqm3.cleverq.de/public/appointments/LK_MK_OD_strausberg/index.html?lang=de"
)
# Identifies honestly as a script. The server hands out no booking session to
# clients it classifies as bots (e.g. curl, headless Chrome); if this stops
# working, that is the first thing to look at.
USER_AGENT = "Mozilla/5.0 (compatible; termin-watch/1.0; personal appointment availability check)"
MIN_INTERVAL_MINUTES = 2
MAX_DAYS_WITH_TIMES = 5  # only fetch the time slots for the first few days
TIMEOUT = 30


class CheckError(Exception):
    """A check could not be completed (network trouble, changed page, ...)."""


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


class Site:
    """One visit to the appointment page: fresh cookies, token and session key."""

    def __init__(self, page_url: str):
        parts = urllib.parse.urlsplit(page_url)
        m = re.search(r"/public/appointments/([^/]+)/", parts.path)
        if not m:
            raise CheckError(f"Not a cleverQ appointment URL: {page_url}")
        self.page_url = page_url
        self.site_url_name = m.group(1)
        self.locale = urllib.parse.parse_qs(parts.query).get("lang", ["de"])[0]
        self.api = f"{parts.scheme}://{parts.netloc}/api/external/v4/sites"
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        self._headers = {"User-Agent": USER_AGENT}

        page = self._get(page_url)
        csrf = re.search(r'name="csrf-token"\s+content="([^"]+)"', page)
        props = re.search(r'data-react-props="([^"]+)"', page)
        if not csrf or not props:
            raise CheckError("Page layout changed: CSRF token or app data not found")
        self.session_key = json.loads(html.unescape(props.group(1))).get("booking_session_key")
        if not self.session_key:
            raise CheckError(
                "The server issued no booking session (it does this for clients it "
                "considers bots). Checks cannot work until that changes."
            )
        self._headers.update(
            {"X-CSRF-Token": csrf.group(1), "Accept": "application/json", "Referer": page_url}
        )
        self.info = self._api(f"/info?{urllib.parse.urlencode({'site_url_name': self.site_url_name, 'locale': self.locale})}")

    def _get(self, url: str) -> str:
        req = urllib.request.Request(url, headers=self._headers)
        try:
            with self._opener.open(req, timeout=TIMEOUT) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise CheckError(f"HTTP {e.code} for {url.split('?')[0]}: {body}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise CheckError(f"Network error: {e}") from e

    def _api(self, path: str):
        body = self._get(self.api + path)
        try:
            return json.loads(body)
        except ValueError as e:
            raise CheckError(f"Unexpected (non-JSON) answer from {path.split('?')[0]}") from e

    def _query(self, service: dict, extra: list) -> str:
        subtasks = [
            t for t in service.get("subtasks") or []
            if t.get("used_for_appointments", True)
            and not t.get("info_only")
            and not t.get("internal_usage_only")
        ]
        # One request ("Vorgang") of the service's first bookable concern,
        # which is what the page preselects.
        item = {"subtask_id": subtasks[0]["id"], "number": 1} if subtasks else {}
        return urllib.parse.urlencode(
            [("service_id", service["id"])]
            + extra
            + [
                ("subtask_items[]", json.dumps(item, separators=(",", ":"))),
                ("booking_session_key", self.session_key),
            ]
        )

    def available_days(self, service: dict) -> list[str]:
        today = dt.date.today()
        query = self._query(
            service,
            [
                ("from_day", today.isoformat()),
                ("to_day", (today + dt.timedelta(days=366)).isoformat()),
                ("mode_active", "false"),
            ],
        )
        data = self._api(f"/{self.info['id']}/appointments/available_days?{query}")
        return sorted(d["day"] for d in data.get("available_days", []) if d.get("day"))

    def free_times(self, service: dict, day: str):
        """Free times on a day, or None if the answer could not be interpreted."""
        query = self._query(service, [("day", day), ("show_all", "true")])
        data = self._api(f"/{self.info['id']}/appointments/available_time_slots?{query}")
        slots = data.get("available_time_slots")
        if not isinstance(slots, list):
            return None
        # "available" is 0 for booked/past slots (the page greys those out).
        return [
            str(s.get("time_of_slot") or s.get("slot"))
            for s in slots
            if isinstance(s, dict) and s.get("available", 1) != 0
        ]


def check(page_url: str, wanted: list[str]) -> dict[str, dict[str, list[str] | None]]:
    """Return {service name: {day: free times or None}} for days with openings."""
    site = Site(page_url)
    services = [
        s for s in site.info.get("services", [])
        if not s.get("info_only") and not s.get("visible_only_for_desks")
    ]
    if wanted:
        services = [
            s for s in services
            if any(w.lower() in s["name"].lower() or w == str(s["id"]) for w in wanted)
        ]
    if not services:
        names = ", ".join(repr(s["name"].strip()) for s in site.info.get("services", []))
        raise CheckError(f"No matching service. The page offers: {names}")

    found: dict[str, dict[str, list[str] | None]] = {}
    for service in services:
        name = service["name"].strip()
        for i, day in enumerate(site.available_days(service)):
            times = None
            if i < MAX_DAYS_WITH_TIMES:
                try:
                    times = site.free_times(service, day)
                except CheckError as e:
                    log(f"  could not read times for {day}: {e}")
            if times == []:
                continue  # day is listed, but every slot on it is taken
            found.setdefault(name, {})[day] = times
    return found


def describe(found: dict) -> list[str]:
    lines = []
    for name, days in found.items():
        for day, times in days.items():
            nice = dt.date.fromisoformat(day).strftime("%a %d.%m.%Y")
            if times:
                shown = ", ".join(times[:6]) + (" ..." if len(times) > 6 else "")
                lines.append(f"{name}: {nice} ({len(times)} free: {shown})")
            else:
                lines.append(f"{name}: {nice}")
    return lines


def notify(title: str, message: str) -> None:
    """Desktop notification (macOS, Linux); always also rings the terminal bell."""
    print("\a", end="", flush=True)
    sound = None
    if sys.platform == "darwin":
        cmd = ["osascript"]
        for line in (
            "on run argv",
            'display notification (item 1 of argv) with title (item 2 of argv) sound name "Glass"',
            "end run",
        ):
            cmd += ["-e", line]
        cmd += [message, title]
    elif shutil.which("notify-send"):
        # "critical" keeps the notification on screen until it is dismissed.
        # The body is escaped because notification daemons interpret markup.
        cmd = ["notify-send", "--app-name=Termin-Watch", "--urgency=critical",
               "--icon=appointment-new", "--", title, html.escape(message, quote=False)]
        if shutil.which("canberra-gtk-play"):
            sound = ["canberra-gtk-play", "--id=message-new-instant"]
    else:
        log("No desktop notification: 'notify-send' not found (sudo apt install libnotify-bin)")
        return
    try:
        subprocess.run(cmd, check=True, timeout=15, capture_output=True)
        if sound:
            subprocess.run(sound, timeout=15, capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        # Typical on Linux without a graphical session (cron, ssh, systemd service).
        detail = (getattr(e, "stderr", b"") or b"").decode("utf-8", "replace").strip()
        log(f"Could not show a desktop notification: {detail or e}")


def push_ntfy(server: str, topic: str, title: str, message: str, click_url: str) -> None:
    """Push to phones subscribed to the ntfy topic; tapping opens click_url."""
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "click": click_url,
        "priority": 4,  # high: makes a sound / vibrates even in a quiet channel
        "tags": ["calendar"],
    }
    req = urllib.request.Request(
        server,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "termin-watch/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        log(f"ntfy push failed: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:200]}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log(f"ntfy push failed: {e}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Notify when cleverQ appointments become available.")
    ap.add_argument("--url", default=DEFAULT_URL, help="appointment page to watch")
    ap.add_argument("--interval", type=float, default=10, metavar="MINUTES",
                    help=f"minutes between checks (default 10, minimum {MIN_INTERVAL_MINUTES})")
    ap.add_argument("--service", action="append", default=[], metavar="NAME",
                    help='only watch services whose name contains NAME, e.g. "Bereich 2" (repeatable)')
    ap.add_argument("--once", action="store_true",
                    help="check once and exit (0 = appointments found, 1 = none, 2 = error)")
    ap.add_argument("--open", action="store_true",
                    help="also open the booking page in the browser when appointments appear")
    ap.add_argument("--ntfy", metavar="TOPIC", default=os.environ.get("NTFY_TOPIC"),
                    help="also push to this ntfy topic (default: $NTFY_TOPIC)")
    ap.add_argument("--ntfy-server", metavar="URL", default="https://ntfy.sh",
                    help="ntfy server to publish to (default https://ntfy.sh)")
    ap.add_argument("--test-notify", action="store_true", help="send a test notification and exit")
    args = ap.parse_args()

    def alert(title: str, short: str, full: str) -> None:
        notify(title, short)
        if args.ntfy:
            push_ntfy(args.ntfy_server, args.ntfy, title, full, args.url)

    if args.test_notify:
        text = "Test: so sieht eine Benachrichtigung aus."
        alert("Termin-Watch", text, text)
        return 0

    interval = max(args.interval, MIN_INTERVAL_MINUTES) * 60
    already_reported: set[tuple[str, str]] = set()

    while True:
        try:
            found = check(args.url, args.service)
        except CheckError as e:
            log(f"Check failed: {e}")
            if args.once:
                return 2
        else:
            current = {(name, day) for name, days in found.items() for day in days}
            if not current:
                log("No appointments available.")
            else:
                lines = describe(found)
                log(f"APPOINTMENTS AVAILABLE on {len(current)} day(s):")
                for line in lines:
                    print(f"    {line}", flush=True)
                print(f"    Book here: {args.url}", flush=True)
                # Notify only when something new shows up, not on every check.
                if current - already_reported:
                    more = f" (+{len(lines) - 1} more)" if len(lines) > 1 else ""
                    full = "\n".join(lines[:10]) + ("\n..." if len(lines) > 10 else "")
                    alert("Termine verfügbar!", lines[0] + more, full)
                    if args.open:
                        webbrowser.open(args.url)
            already_reported = current
            if args.once:
                return 0 if current else 1

        # A little jitter so the checks do not hit the server on a fixed beat.
        time.sleep(interval * random.uniform(0.9, 1.1))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        sys.exit(130)
