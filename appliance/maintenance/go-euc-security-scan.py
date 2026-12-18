#!/usr/bin/env python3
"""GO-EUC appliance: scan the images of the running containers for known vulnerabilities (Trivy).

    go-euc-security-scan.py status          JSON: the last scan (per image: counts, worst findings), whether a scan is
                                            running, the daily scan on or off and its next run
    go-euc-security-scan.py start           start a scan in the background (systemd unit go-euc-security-scan)
    go-euc-security-scan.py set   {...}     daily scan on or off (stdin JSON: {"enabled": true})
    go-euc-security-scan.py run             what the unit runs: the scan itself, in the foreground

What a scan does: every image a running container uses (InfluxDB, Grafana, nginx, Portainer, GO-EUC Web, the Telegraf
collectors, cloudflared, the runner) is saved with `docker save` to a temporary file and scanned by Trivy's own
container, which only gets that file read-only: no Docker socket, so the scanner can't reach the containers. Trivy's
vulnerability database (about 2 GB) is kept in the Docker volume goeuc-trivy-cache and refreshed by each scan; a scan
needs about 5 GB free. The result lands in
/var/lib/go-euc/security-scan/result.json (Maintenance > Security scan, and Activity) and one line per scan in the
system log (journalctl -t go-euc-security-scan).

The daily scan: go-euc-security-scan.timer, at a random moment between 03:00 and 06:00 (missed runs are caught up at
the next boot). On by default; SECURITY_SCAN_ENABLED in /etc/go-euc/config.env. A scan reports, it never changes a
container: fixing a finding is the full update (patches within the pinned versions) or a new appliance release.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

# Trivy's own image, pinned by digest (moves forward with appliance releases, like the other pinned images).
TRIVY_IMAGE = "aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"
CACHE_VOLUME = "goeuc-trivy-cache"
CONFIG = "/etc/go-euc/config.env"
STATE_DIR = "/var/lib/go-euc/security-scan"
RESULT = os.path.join(STATE_DIR, "result.json")
LOG = os.path.join(STATE_DIR, "scan.log")
WORK_ROOT = "/var/tmp"
UNIT = "go-euc-security-scan"
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
MAX_FINDINGS = 40          # per image, in result.json: the criticals and highs, those with a fix first
SPARE_BYTES = 2 * 1024**3  # free space to keep beside an image's temporary copy
DB_SPARE_BYTES = 5 * 1024**3  # free space a scan needs: Trivy's database (about 2 GB) and an image's copy


class Fail(Exception):
    pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(text):
    print(text, flush=True)  # the journal
    with open(LOG, "a", encoding="utf-8") as fh:  # the page's Activity entry
        fh.write(text + "\n")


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


def write_config(key, value):
    try:
        lines = open(CONFIG, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    keep = [l for l in lines if not re.match(r"^\s*(export\s+)?%s=" % key, l)] + [f"{key}={shlex.quote(value)}"]
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG + ".tmp", "w", encoding="utf-8") as fh:
        fh.write("\n".join(keep) + "\n")
    os.replace(CONFIG + ".tmp", CONFIG)


def enabled():
    return read_config().get("SECURITY_SCAN_ENABLED", "true") != "false"


def systemctl(*args):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True)


def sync_timer():
    """The timer follows the setting. Also enables it on an appliance that got this script with a release install
    (which enables new services, but doesn't start a new timer)."""
    active = systemctl("is-active", f"{UNIT}.timer").stdout.strip() == "active"
    if enabled() and not active:
        systemctl("enable", "--now", f"{UNIT}.timer")
    elif not enabled() and active:
        systemctl("disable", "--now", f"{UNIT}.timer")


def next_run():
    text = systemctl("show", f"{UNIT}.timer", "-p", "NextElapseUSecRealtime", "--value").stdout.strip()
    if not text or text in ("n/a", "0"):
        return ""
    d = subprocess.run(["date", "-u", "-d", text, "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True)
    return d.stdout.strip() if d.returncode == 0 else ""


def running():
    return systemctl("is-active", f"{UNIT}.service").stdout.strip() in ("active", "activating")


def last_result():
    try:
        return json.load(open(RESULT, encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ----------------------------------------------------------------------------- commands

def cmd_status(_=None):
    sync_timer()
    try:
        text = open(LOG, encoding="utf-8", errors="replace").read()[-8000:]
    except OSError:
        text = ""
    return {"ok": True, "enabled": enabled(), "next_run": next_run() if enabled() else "", "running": running(),
            "log": text if running() else "", "last": last_result()}


def cmd_start(_=None):
    if running():
        return {"ok": True, "running": True, "message": "A security scan is already running: follow it in Activity."}
    systemctl("reset-failed", f"{UNIT}.service")
    r = systemctl("start", "--no-block", f"{UNIT}.service")
    if r.returncode != 0:
        raise Fail(f"Couldn't start the scan: {r.stderr.strip()[-200:]}")
    return {"ok": True, "running": True, "message": "Security scan started: follow it in Activity."}


def cmd_set(data):
    on = bool(data.get("enabled"))
    write_config("SECURITY_SCAN_ENABLED", "true" if on else "false")
    sync_timer()
    out = cmd_status()
    out["message"] = (f"Daily security scan on: next scan {out['next_run'] or 'soon'}." if on else "Daily security scan off.")
    return out


# ----------------------------------------------------------------------------- the scan

def docker(*args, timeout=600):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def images_in_use():
    """{image id: {"names": [tags], "containers": [names]}} for every running container."""
    r = docker("ps", "--format", "{{.ID}}")
    if r.returncode != 0:
        raise Fail(f"Docker doesn't answer: {r.stderr.strip()[-200:]}")
    ids = r.stdout.split()
    if not ids:
        return {}
    r = docker("inspect", "--format", "{{.Image}}|{{.Name}}|{{.Config.Image}}", *ids)
    out = {}
    for line in r.stdout.splitlines():
        image_id, name, ref = (line.split("|") + ["", ""])[:3]
        if not image_id or ref.startswith("aquasec/trivy"):
            continue
        e = out.setdefault(image_id, {"refs": [], "containers": []})
        e["containers"].append(name.lstrip("/"))
        if ref and ref not in e["refs"]:
            e["refs"].append(ref)
    for image_id, e in out.items():
        r = docker("image", "inspect", "--format", "{{json .RepoTags}}|{{.Size}}", image_id)
        tags, _, size = r.stdout.strip().partition("|")
        try:
            e["tags"] = json.loads(tags) or []
        except ValueError:
            e["tags"] = []
        e["size"] = int(size) if size.isdigit() else 0
        # The name to show: the tag the container was started with, else the image's own tag
        refs = [x for x in e["refs"] if not x.startswith("sha256:")]
        e["image"] = (refs or e["tags"] or [image_id[7:19]])[0]
    return out


def summarize(report):
    counts = {s: {"total": 0, "fixable": 0} for s in SEVERITIES}
    findings, seen = [], set()
    for res in report.get("Results") or []:
        for v in res.get("Vulnerabilities") or []:
            key = (v.get("VulnerabilityID"), v.get("PkgName"), v.get("InstalledVersion"))
            if key in seen:
                continue
            seen.add(key)
            sev = v.get("Severity", "UNKNOWN")
            sev = sev if sev in counts else "UNKNOWN"
            fixed = v.get("FixedVersion") or ""
            counts[sev]["total"] += 1
            counts[sev]["fixable"] += 1 if fixed else 0
            if sev in ("CRITICAL", "HIGH"):
                findings.append({"id": v.get("VulnerabilityID", ""), "severity": sev, "package": v.get("PkgName", ""),
                                 "installed": v.get("InstalledVersion", ""), "fixed": fixed,
                                 "title": (v.get("Title") or "")[:160], "url": v.get("PrimaryURL", ""),
                                 "layer": "os" if res.get("Class") == "os-pkgs" else "app"})
    findings.sort(key=lambda f: (f["severity"] != "CRITICAL", not f["fixed"], f["id"]))
    meta = report.get("Metadata") or {}
    os_info = meta.get("OS") or {}
    return {"counts": counts, "findings": findings[:MAX_FINDINGS], "more": max(0, len(findings) - MAX_FINDINGS),
            "os": " ".join(x for x in (os_info.get("Family", ""), os_info.get("Name", "")) if x),
            "os_eol": bool(os_info.get("EOSL")), "created": (meta.get("ImageConfig") or {}).get("created", "")[:10]}


def scan_one(image_id, entry, work):
    free = shutil.disk_usage(work).free
    if entry["size"] and free < entry["size"] + SPARE_BYTES:
        raise Fail(f"not enough free disk to scan it ({free // 1024**2} MB free)")
    tar = os.path.join(work, "image.tar")
    r = docker("save", "-o", tar, image_id, timeout=1800)
    if r.returncode != 0:
        raise Fail(f"docker save failed: {r.stderr.strip()[-200:]}")
    try:
        os.chmod(work, 0o755)
        os.chmod(tar, 0o644)
        r = docker("run", "--rm", "--name", "goeuc-trivy", "-v", f"{CACHE_VOLUME}:/root/.cache",
                   "-v", f"{work}:/scan:ro", TRIVY_IMAGE, "image", "--quiet", "--scanners", "vuln",
                   "--skip-db-update", "--skip-java-db-update", "--format", "json", "--input", "/scan/image.tar",
                   timeout=1800)
    finally:
        os.remove(tar)
    if r.returncode != 0:
        raise Fail(f"Trivy failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return summarize(json.loads(r.stdout or "{}"))


def cmd_run(_=None):
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    open(LOG, "w").close()  # each scan starts a fresh log
    result = {"started": now(), "state": "running", "images": []}
    try:
        log("==> Trivy and its vulnerability database")
        free = shutil.disk_usage(WORK_ROOT).free
        if free < DB_SPARE_BYTES:
            raise Fail(f"only {free // 1024**2} MB free on the disk: a scan needs about {DB_SPARE_BYTES // 1024**3} GB")
        r = docker("pull", "-q", TRIVY_IMAGE, timeout=900)
        if r.returncode != 0:
            raise Fail(f"Couldn't download Trivy: {r.stderr.strip()[-200:]}")
        r = docker("run", "--rm", "--name", "goeuc-trivy", "-v", f"{CACHE_VOLUME}:/root/.cache", TRIVY_IMAGE,
                   "image", "--download-db-only", "--quiet", timeout=900)
        if r.returncode != 0:
            raise Fail(f"Couldn't download Trivy's vulnerability database: {(r.stderr or r.stdout).strip()[-200:]}")
        # Not the Java database (1.5 GB, only to name jar files without their metadata)
        docker("run", "--rm", "-v", f"{CACHE_VOLUME}:/root/.cache", TRIVY_IMAGE, "clean", "--java-db")
        v = docker("run", "--rm", "-v", f"{CACHE_VOLUME}:/root/.cache", TRIVY_IMAGE, "version", "--format", "json")
        try:
            ver = json.loads(v.stdout)
            result["trivy"] = ver.get("Version", "")
            result["db_updated"] = ((ver.get("VulnerabilityDB") or {}).get("UpdatedAt") or "")[:19]
        except ValueError:
            pass
        images = images_in_use()
        log(f"==> {len(images)} images in use")
        for image_id, entry in sorted(images.items(), key=lambda kv: kv[1]["image"]):
            item = {"image": entry["image"], "id": image_id[7:19], "containers": sorted(entry["containers"])}
            log(f"--> {entry['image']} ({', '.join(item['containers'])})")
            work = tempfile.mkdtemp(prefix="go-euc-trivy-", dir=WORK_ROOT)
            try:
                item.update(scan_one(image_id, entry, work))
                c = item["counts"]
                log(f"    critical {c['CRITICAL']['total']} ({c['CRITICAL']['fixable']} with a fix), "
                    f"high {c['HIGH']['total']} ({c['HIGH']['fixable']} with a fix)"
                    + ("; its OS is end of life" if item["os_eol"] else ""))
            except (Fail, OSError, ValueError, subprocess.TimeoutExpired) as err:
                item["error"] = str(err)
                log(f"    not scanned: {err}")
            finally:
                shutil.rmtree(work, ignore_errors=True)
            result["images"].append(item)
        scanned = [i for i in result["images"] if "counts" in i]
        crit = sum(i["counts"]["CRITICAL"]["total"] for i in scanned)
        crit_fix = sum(i["counts"]["CRITICAL"]["fixable"] for i in scanned)
        high_fix = sum(i["counts"]["HIGH"]["fixable"] for i in scanned)
        eol = [i["image"] for i in scanned if i["os_eol"]]
        failed = [i["image"] for i in result["images"] if "error" in i]
        result["totals"] = {"critical": crit, "critical_fixable": crit_fix, "high_fixable": high_fix,
                            "images": len(result["images"]), "eol": eol, "failed": failed}
        result["state"] = "attention" if crit_fix or eol else "succeeded"
        parts = [f"{len(scanned)} images scanned", f"{crit} critical ({crit_fix} with a fix)", f"{high_fix} high with a fix"]
        if eol:
            parts.append(f"end-of-life OS in {', '.join(eol)}")
        if failed:
            parts.append(f"not scanned: {', '.join(failed)}")
        result["message"] = "; ".join(parts) + "."
    except (Fail, OSError, subprocess.SubprocessError) as err:
        result.update(state="failed", message=f"The security scan failed: {err}")
    result["finished"] = now()
    log(f"==> {result['message']}")
    subprocess.run(["logger", "-t", UNIT, "-p", "user.warning" if result["state"] != "succeeded" else "user.info",
                    result["message"]], capture_output=True)
    with open(RESULT + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    os.chmod(RESULT + ".tmp", 0o644)
    os.replace(RESULT + ".tmp", RESULT)
    return 1 if result["state"] == "failed" else 0


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("status", "start", "set", "run"):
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
        out = {"status": cmd_status, "start": cmd_start, "set": cmd_set}[cmd](data)
    except Fail as err:
        out = {"ok": False, "message": str(err)}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
