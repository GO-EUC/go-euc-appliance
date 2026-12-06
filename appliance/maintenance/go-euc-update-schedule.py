#!/usr/bin/env python3
"""GO-EUC appliance: scheduled full updates in a maintenance window.

    go-euc-update-schedule.py status        JSON: the schedule, the next run, the last run, whether a restart is pending
    go-euc-update-schedule.py set   {...}   save and apply the schedule (stdin JSON):
                                            {"enabled": true, "frequency": "daily|weekly|monthly", "day": "mon".."sun" or
                                             1-28, "start": "02:00", "end": "04:00", "reboot": true}
    go-euc-update-schedule.py run           what the timer runs: the full update, then a restart when an OS update
                                            needs one and the window is still open

The window: the timer fires at a random moment in the first half of the window (systemd RandomizedDelaySec), so
appliances don't all update at the same minute and the update has the second half to finish. A restart happens only
when /var/run/reboot-required exists, restarts are allowed, and the window hasn't closed. A missed window (appliance
off) is not caught up outside it. When this appliance's self-hosted runner is running a job (a research or an image
build), the window is skipped: the update can restart Docker and so the runner.

Settings: UPDATE_SCHEDULE_* in /etc/go-euc/config.env. Units: go-euc-scheduled-update.timer/.service. The scheduled
update replaces the older daily container-only timer (go-euc-upgrade.timer), which is switched off while a schedule is
on. New appliance releases are not installed by the schedule: that is Maintenance > Update appliance.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone

CONFIG = "/etc/go-euc/config.env"
UNIT = "go-euc-scheduled-update"
TIMER_FILE = f"/etc/systemd/system/{UNIT}.timer"
SERVICE_FILE = f"/etc/systemd/system/{UNIT}.service"
LEGACY_TIMER = "go-euc-upgrade.timer"
LOG = "/var/log/go-euc-scheduled-update.log"
RESULT = "/var/lib/go-euc/scheduled-update.json"
UPDATE_CMD = "/usr/local/bin/go-euc-appliance-update.sh"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = dict(zip(DAYS, ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")))
TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")
KEYS = ("UPDATE_SCHEDULE_ENABLED", "UPDATE_SCHEDULE_FREQUENCY", "UPDATE_SCHEDULE_DAY", "UPDATE_SCHEDULE_START",
        "UPDATE_SCHEDULE_END", "UPDATE_SCHEDULE_REBOOT")


class Fail(Exception):
    pass


def read_config():
    out = {}
    try:
        for line in open(CONFIG, encoding="utf-8"):
            m = re.match(r"^(?:export\s+)?([A-Z0-9_]+)=(.*)$", line.strip())
            if m:
                try:
                    out[m.group(1)] = shlex.split(m.group(2))[0] if m.group(2) else ""
                except (ValueError, IndexError):
                    out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def write_config(values):
    try:
        lines = open(CONFIG, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    keep = [l for l in lines if not re.match(r"^\s*(export\s+)?(%s)=" % "|".join(KEYS), l)]
    keep += [f"{k}={shlex.quote(str(v))}" for k, v in values.items()]
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG + ".tmp", "w", encoding="utf-8") as fh:
        fh.write("\n".join(keep) + "\n")
    os.replace(CONFIG + ".tmp", CONFIG)


def schedule():
    c = read_config()
    freq = c.get("UPDATE_SCHEDULE_FREQUENCY", "weekly")
    return {"enabled": c.get("UPDATE_SCHEDULE_ENABLED", "false") == "true",
            "frequency": freq if freq in ("daily", "weekly", "monthly") else "weekly",
            "day": c.get("UPDATE_SCHEDULE_DAY", "sun"), "start": c.get("UPDATE_SCHEDULE_START", "02:00"),
            "end": c.get("UPDATE_SCHEDULE_END", "04:00"), "reboot": c.get("UPDATE_SCHEDULE_REBOOT", "true") == "true"}


def minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def window_minutes(start, end):
    """Length of the window; an end before the start crosses midnight (22:00-02:00)."""
    return (minutes(end) - minutes(start)) % (24 * 60) or 24 * 60


def on_calendar(sc):
    hh, mm = sc["start"].split(":")
    if sc["frequency"] == "daily":
        return f"*-*-* {hh}:{mm}:00"
    if sc["frequency"] == "weekly":
        return f"{DAY_NAMES[sc['day']]} *-*-* {hh}:{mm}:00"
    return f"*-*-{int(sc['day']):02d} {hh}:{mm}:00"


def validate(data):
    freq = str(data.get("frequency", ""))
    if freq not in ("daily", "weekly", "monthly"):
        raise Fail("Pick daily, weekly or monthly.")
    day = str(data.get("day", "")).lower()
    if freq == "weekly" and day not in DAYS:
        raise Fail("Pick the day of the week.")
    if freq == "monthly":
        if not day.isdigit() or not 1 <= int(day) <= 28:
            raise Fail("Pick a day of the month from 1 to 28 (every month has those).")
        day = str(int(day))
    if freq == "daily":
        day = ""
    start, end = str(data.get("start", "")), str(data.get("end", ""))
    if not TIME_RE.match(start) or not TIME_RE.match(end):
        raise Fail("The window's start and end look like 02:00.")
    if window_minutes(start, end) < 60:
        raise Fail("Make the window at least an hour long: an update with a restart can take that.")
    return {"enabled": bool(data.get("enabled")), "frequency": freq, "day": day, "start": start, "end": end,
            "reboot": bool(data.get("reboot", True))}


def systemctl(*args):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True)


def apply(sc):
    if not sc["enabled"]:
        systemctl("disable", "--now", f"{UNIT}.timer")
        for path in (TIMER_FILE, SERVICE_FILE):
            try:
                os.remove(path)
            except OSError:
                pass
        systemctl("daemon-reload")
        return
    delay = window_minutes(sc["start"], sc["end"]) * 60 // 2
    with open(SERVICE_FILE, "w", encoding="utf-8") as fh:
        fh.write("[Unit]\nDescription=GO-EUC scheduled full update (Maintenance > Scheduled updates)\n"
                 "Wants=network-online.target\nAfter=network-online.target docker.service\n\n"
                 f"[Service]\nType=oneshot\nExecStart=/usr/bin/python3 {os.path.abspath(__file__)} run\nTimeoutStartSec=3h\n")
    with open(TIMER_FILE, "w", encoding="utf-8") as fh:
        fh.write("[Unit]\nDescription=GO-EUC scheduled full update window\n\n"
                 f"[Timer]\nOnCalendar={on_calendar(sc)}\nRandomizedDelaySec={delay}\nPersistent=false\n"
                 f"Unit={UNIT}.service\n\n[Install]\nWantedBy=timers.target\n")
    systemctl("daemon-reload")
    r = systemctl("enable", "--now", f"{UNIT}.timer")
    if r.returncode != 0:
        raise Fail(f"systemd refused the schedule: {r.stderr.strip()[-200:]}")
    systemctl("disable", "--now", LEGACY_TIMER)  # superseded: the full update includes the containers


def next_run():
    """When the timer fires next (the window's start plus this time's random delay), as UTC ISO. systemctl prints it
    as text ("Sun 2026-12-13 02:05:04 UTC"; systemd 255 ignores --timestamp=unix here), which date(1) reads."""
    r = systemctl("show", f"{UNIT}.timer", "-p", "NextElapseUSecRealtime", "--value")
    text = r.stdout.strip()
    m = re.match(r"^@(\d+)$", text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not text or text in ("n/a", "0"):
        return ""
    d = subprocess.run(["date", "-u", "-d", text, "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True)
    return d.stdout.strip() if d.returncode == 0 else ""


def last_result():
    try:
        return json.load(open(RESULT, encoding="utf-8"))
    except (OSError, ValueError):
        return None


def cmd_status(_=None):
    sc = schedule()
    legacy = systemctl("is-enabled", LEGACY_TIMER).stdout.strip()
    return {"ok": True, "schedule": sc, "next_run": next_run() if sc["enabled"] else "", "last": last_result(),
            "reboot_pending": os.path.exists("/var/run/reboot-required"), "legacy_timer": legacy == "enabled",
            "timezone": datetime.now().astimezone().tzname() or "", "days": list(DAYS)}


def cmd_set(data):
    sc = validate(data)
    write_config({"UPDATE_SCHEDULE_ENABLED": "true" if sc["enabled"] else "false", "UPDATE_SCHEDULE_FREQUENCY": sc["frequency"],
                  "UPDATE_SCHEDULE_DAY": sc["day"], "UPDATE_SCHEDULE_START": sc["start"], "UPDATE_SCHEDULE_END": sc["end"],
                  "UPDATE_SCHEDULE_REBOOT": "true" if sc["reboot"] else "false"})
    apply(sc)
    out = cmd_status()
    out["message"] = (f"Scheduled updates on: next window {out['next_run'] or '?'}." if sc["enabled"]
                      else "Scheduled updates off.")
    return out


def runner_busy():
    """Whether this appliance's runner is running a GitHub job (a research or an image build)."""
    try:
        out = subprocess.run(["/usr/local/bin/go-euc-benchmarkle.py", "status"], input="", capture_output=True, text=True, timeout=120).stdout
        gh = (json.loads(out).get("runner") or {}).get("github") or {}
        return bool(gh.get("busy"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def cmd_run(_=None):
    sc = schedule()
    started = datetime.now()
    end = started.replace(hour=minutes(sc["end"]) // 60, minute=minutes(sc["end"]) % 60, second=0, microsecond=0)
    if end <= started:
        end += timedelta(days=1)
    end = min(end, started + timedelta(minutes=window_minutes(sc["start"], sc["end"])))
    result = {"started": started.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with open(LOG, "a", encoding="utf-8") as log:
        log.write(f"\n[scheduled-update] {result['started']} window {sc['start']}-{sc['end']}\n")
        log.flush()
        if runner_busy():
            log.write("[scheduled-update] skipped: the self-hosted runner is running a job\n")
            result.update(state="skipped", message="Skipped: the self-hosted runner was running a job.")
        else:
            r = subprocess.run([UPDATE_CMD], stdout=log, stderr=log, timeout=3 * 3600)
            ok = r.returncode == 0
            result.update(state="succeeded" if ok else "failed",
                          message="Full update done." if ok else f"The full update failed (exit code {r.returncode}): see {LOG}.")
            if ok and os.path.exists("/var/run/reboot-required"):
                if sc["reboot"] and datetime.now() < end:
                    result["message"] += " Restarting for an OS update."
                    result["restarted"] = True
                else:
                    result["message"] += " An OS update needs a restart" + (" (the window had closed)." if sc["reboot"] else ".")
        result["finished"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        log.write(f"[scheduled-update] {result['finished']} {result['message']}\n")
    os.makedirs(os.path.dirname(RESULT), exist_ok=True)
    with open(RESULT, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    if result.get("restarted"):
        subprocess.run(["systemctl", "reboot"])
    return 0 if result["state"] != "failed" else 1


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("status", "set", "run"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    if cmd == "run":
        return cmd_run()
    data = {}
    if cmd == "set":
        try:
            data = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            data = {}
    try:
        out = cmd_status() if cmd == "status" else cmd_set(data)
    except Fail as err:
        out = {"ok": False, "message": str(err)}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
