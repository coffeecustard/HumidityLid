"""Server-side notifications (ntfy) and scheduled jobs. Standard library only.

Per location the server adds only what the ESP32 cannot send itself:
- No data: the newest reading is older than NO_DATA_HOURS. Sent once.
- Back online: the first new reading after a no-data alert. Sent once.
- Weekly summary at WEEKLY_DAY / WEEKLY_TIME (local time, TZ).

It also makes the daily database backup.

What was sent is kept in the notify_state table, so a restart does not send
again. A failed ntfy call changes no state, so the next check retries it.
Checks run in their own thread with their own connections and never touch
the ingest path.
"""

import datetime
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request

import db

log = logging.getLogger("humiditylid.notify")

CHECK_SECONDS = 60
NTFY_TIMEOUT = 10
BACKUP_KEEP = 7

# Weekly "All good" needs every location below this humidity and above this battery.
GOOD_HUMIDITY_BELOW = 15
GOOD_BATTERY_ABOVE = 30

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

WEEKLY_KEY = "weekly_last_slot"
NO_DATA_PREFIX = "no_data:"


# ---------- settings ----------

class SettingsError(ValueError):
    pass


def parse_settings(env):
    """Validate the notification settings. Raises SettingsError with a readable message."""
    host = (env.get("NTFY_HOST") or "").strip().rstrip("/")
    topic = (env.get("NTFY_TOPIC") or "").strip()
    if bool(host) != bool(topic):
        missing = "NTFY_TOPIC" if host else "NTFY_HOST"
        raise SettingsError(f"{missing} is empty; set both NTFY_HOST and NTFY_TOPIC, "
                            "or leave both empty to turn notifications off")
    if host and not host.startswith(("http://", "https://")):
        raise SettingsError("NTFY_HOST must start with http:// or https://")
    if topic and not TOPIC_RE.match(topic):
        raise SettingsError("NTFY_TOPIC may only use A-Z a-z 0-9 _ - (at most 64)")
    day = (env.get("WEEKLY_DAY") or "sun").strip().lower()[:3]
    if day not in WEEKDAYS:
        raise SettingsError("WEEKLY_DAY must be one of " + ", ".join(WEEKDAYS))
    match = TIME_RE.match((env.get("WEEKLY_TIME") or "18:00").strip())
    if not match:
        raise SettingsError("WEEKLY_TIME must be HH:MM (24 h)")
    return {
        "ntfy_url": host + "/" + topic if host else None,  # None: notifications off
        "weekly_day": WEEKDAYS.index(day),
        "weekly_time": (int(match.group(1)), int(match.group(2))),
    }


# ---------- ntfy ----------

def ntfy_sender(url, timeout=NTFY_TIMEOUT):
    """Return send(title, message, priority, tags) -> bool that posts to ntfy."""
    def send(title, message, priority="default", tags=""):
        request = urllib.request.Request(url, data=message.encode("utf-8"), method="POST")
        # HTTP headers are Latin-1; keep titles plain ASCII (spec section 9).
        request.add_header("Title", title.encode("ascii", "replace").decode("ascii"))
        request.add_header("Priority", priority)
        if tags:
            request.add_header("Tags", tags)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                ok = 200 <= response.status < 300
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("ntfy send failed (%s): %s", title, exc)
            return False
        if not ok:
            log.warning("ntfy answered HTTP %s for %s", response.status, title)
        return ok
    return send


# ---------- text ----------

def format_age(seconds):
    """Same wording as the page: 'just now', '12 min', '5 h', '3 d'."""
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min"
    if s < 48 * 3600:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def _ago(seconds):
    age = format_age(seconds)
    return age if age == "just now" else age + " ago"


def _value(entry, name):
    v = entry["values"].get(name)
    return None if v is None else v["value"]


def _pct(value):
    # Floor, so a value just under a threshold never reads as the threshold.
    return f"{math.floor(value)}%"


def weekly_message(locations, now, no_data_hours, live=None):
    """(title, message, all_good) for the weekly summary.

    live: locations that write to the dashboard (None = all). Only those can
    count as stale, so imported history before cutover is not reported.
    """
    if not locations:
        return "HumidityLid: check", "Check: no readings received yet.", False
    summaries, problems = [], []
    for entry in locations:
        name = entry["location"]
        humidity = _value(entry, "humidity")
        battery = _value(entry, "battery_pct")
        battery = None if battery is None else min(battery, 100)
        age = now - entry["last_seen"]
        parts = [
            f"{_pct(humidity)} humidity" if humidity is not None else "no humidity reading",
            f"battery {_pct(battery)}" if battery is not None else "no battery reading",
            f"last seen {_ago(age)}",
        ]
        summaries.append(f"{name} {', '.join(parts)}")
        if age > no_data_hours * 3600 and (live is None or name in live):
            problems.append(f"{name} has sent nothing for {format_age(age)}")
        if humidity is None:
            problems.append(f"{name} has no humidity reading")
        elif humidity >= GOOD_HUMIDITY_BELOW:
            problems.append(f"{name} humidity is {_pct(humidity)}")
        if battery is None:
            problems.append(f"{name} has no battery reading")
        elif battery <= GOOD_BATTERY_ABOVE:
            problems.append(f"{name} battery is {_pct(battery)}")
    status = "; ".join(summaries)
    if not problems:
        return "HumidityLid: all good", f"All good: {status}", True
    return "HumidityLid: check", f"Check: {'; '.join(problems)}. Now: {status}", False


# ---------- time ----------

def _local(now, tz):
    """Naive local wall-clock datetime for Unix time `now` (tz None = process TZ)."""
    return datetime.datetime.fromtimestamp(now, tz).replace(tzinfo=None)


def _timestamp(local, tz):
    """Unix time for a naive local wall-clock datetime."""
    if tz is None:
        return time.mktime(local.timetuple())
    return local.replace(tzinfo=tz).timestamp()


def last_weekly_slot(now, weekday, hour, minute, tz=None):
    """Unix time of the most recent weekly slot at or before `now`."""
    local = _local(now, tz)
    slot = (local - datetime.timedelta(days=(local.weekday() - weekday) % 7)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    if slot > local:
        slot -= datetime.timedelta(days=7)
    return int(_timestamp(slot, tz))


# ---------- checker ----------

class Checker:
    """One pass of all scheduled checks per run_once(now). Tests call it with a fake clock.

    send None means notifications are off: only the daily backup runs.
    """

    def __init__(self, db_path, send, no_data_hours, weekly_day, weekly_time,
                 backup_dir=None, tz=None):
        self.db_path = db_path
        self.send = send
        self.no_data_hours = no_data_hours
        self.weekly_day = weekly_day
        self.weekly_time = weekly_time
        self.backup_dir = backup_dir
        self.tz = tz

    def run_once(self, now):
        if self.send is None:
            self._check_backup(now)
            return
        conn = db.connect(self.db_path)
        try:
            locations = db.latest_status(conn)
            live = db.live_locations(conn)
            for entry in locations:
                # Only locations the device has written to the dashboard
                # itself; imported history never alerts.
                if entry["location"] in live:
                    self._check_no_data(conn, entry, now)
            self._check_weekly(conn, locations, live, now)
        finally:
            conn.close()
        self._check_backup(now)

    def _check_no_data(self, conn, entry, now):
        name = entry["location"]
        key = NO_DATA_PREFIX + name
        last_seen = entry["last_seen"]
        stale = now - last_seen > self.no_data_hours * 3600
        raw = db.get_state(conn, key)
        state = json.loads(raw) if raw else None

        if state is None:
            # First check since this location went live: note it without
            # sending anything. If it is somehow already old, stay quiet
            # until it sends again.
            db.set_state(conn, key, json.dumps({"alerted": False, "silent": stale, "last_seen": last_seen}))
            if stale:
                log.info("%s: newest reading is already old; no alert for this one", name)
            return

        if state.get("alerted") or state.get("silent"):
            if last_seen > state["last_seen"]:
                if state.get("alerted"):
                    gap = last_seen - state["last_seen"]
                    humidity = _value(entry, "humidity")
                    battery = _value(entry, "battery_pct")
                    details = []
                    if humidity is not None:
                        details.append(f"humidity {humidity:.1f}%")
                    if battery is not None:
                        details.append(f"battery {_pct(min(battery, 100))}")
                    message = f"New reading from {name} after {format_age(gap)} without data."
                    if details:
                        message += " Now " + ", ".join(details) + "."
                    if not self.send(f"{name} back online", message, "default", "white_check_mark"):
                        return  # retry at the next check
                db.set_state(conn, key, json.dumps({"alerted": False, "silent": False, "last_seen": last_seen}))
            return

        if stale:
            when = _local(last_seen, self.tz).strftime("%Y-%m-%d %H:%M")
            message = (f"No reading from {name} for {format_age(now - last_seen)}. "
                       f"Last reading: {when}. Check the sensor's battery and WiFi.")
            if self.send(f"No data from {name}", message, "high", "warning"):
                db.set_state(conn, key, json.dumps({"alerted": True, "silent": False, "last_seen": last_seen}))

    def _check_weekly(self, conn, locations, live, now):
        slot = last_weekly_slot(now, self.weekly_day, *self.weekly_time, tz=self.tz)
        last = db.get_state(conn, WEEKLY_KEY)
        if last is None:
            # First start: begin with the next slot instead of sending at once.
            db.set_state(conn, WEEKLY_KEY, str(slot))
            return
        if int(last) >= slot:
            return
        title, message, good = weekly_message(locations, now, self.no_data_hours, live)
        priority, tags = ("low", "white_check_mark") if good else ("high", "warning")
        if self.send(title, message, priority, tags):
            db.set_state(conn, WEEKLY_KEY, str(slot))

    def _check_backup(self, now):
        if not self.backup_dir:
            return
        today = _local(now, self.tz).date()
        name = f"{db.BACKUP_PREFIX}{today:%Y%m%d}{db.BACKUP_SUFFIX}"
        if os.path.exists(os.path.join(self.backup_dir, name)):
            return
        try:
            path = db.backup(self.db_path, self.backup_dir, keep=BACKUP_KEEP, today=today)
            log.info("backup written: %s", path)
        except Exception as exc:  # noqa: BLE001 - a failed backup is retried next check
            log.error("backup failed: %s", exc)


def start_thread(checker, interval=CHECK_SECONDS, clock=time.time):
    """Run checker.run_once every `interval` seconds in a daemon thread."""
    def loop():
        while True:
            try:
                checker.run_once(clock())
            except Exception:  # noqa: BLE001 - keep checking after any error
                log.exception("scheduled check failed")
            time.sleep(interval)
    thread = threading.Thread(target=loop, name="notify", daemon=True)
    thread.start()
    return thread
