#!/usr/bin/env python3
"""GO-EUC appliance: Windows installation ISOs for on-prem benchmarkle image builds (Nutanix CE).

    go-euc-iso <command>          JSON in on stdin, JSON out (the landing page's API backend runs it as root)

Commands:
    status                        every ISO (size, SHA-256, source, its LAN URL), running jobs, updates, disk space
    download      {"slot", "url"} download an ISO into the appliance in the background; without "url" the slot's ISO
                                  from catalogue.json (Microsoft's evaluation ISOs, Nutanix's VirtIO ISO), else that
                                  http(s) link
    upload-start  {"slot", "name", "size"}
                                  begin (or resume) a browser upload: returns the offset to continue from; the chunks
                                  go to /api/iso/upload (go-euc-webfiles.py appends them to the slot's .part file)
    upload-finish {"slot"}        check and publish an uploaded ISO (background)
    cancel        {"slot"}        stop a download or upload and remove its partial file
    delete        {"slot"}        remove an ISO
    check-updates                 ask the source of every ISO whether a newer file exists (HEAD requests only)
    worker <slot>                 internal: the background job of download / upload-finish

Slots, and the file each ISO is published as: windows_server_2022.iso, windows_server_2025.iso, windows_11.iso and
nutanix_virtio.iso (the Nutanix VirtIO drivers).
go-euc-iso-server.py serves them read-only over plain HTTP on port 8090 to private (LAN) addresses, outside nginx and
its login, because Prism Central downloads them itself. Every ISO also has a versioned URL,
http://<appliance>:8090/<version>/<slot>.iso (version = the first 12 characters of its SHA-256): Prism Central names
an image after the file name and reuses it while name and URL match, so after an update the new URL makes it fetch
the new file, still named <slot>.iso.

Files: /var/lib/go-euc/iso (published ISOs, and meta/<slot>.json), /var/lib/go-euc/iso-work (root-only: partial
files, job logs, caches).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ISO_DIR = "/var/lib/go-euc/iso"
META_DIR = os.path.join(ISO_DIR, "meta")
WORK_DIR = "/var/lib/go-euc/iso-work"
BUILTIN_CATALOGUE = "/opt/go-euc-installer/iso/catalogue.json"
REMOTE_CATALOGUE = "https://raw.githubusercontent.com/GO-EUC/go-euc-appliance/main/appliance/iso/catalogue.json"
CATALOGUE_CACHE = os.path.join(WORK_DIR, "catalogue.json")
CATALOGUE_MAX_AGE = 6 * 3600
UPDATES_FILE = os.path.join(WORK_DIR, "updates.json")
SERVER_UNIT = "go-euc-iso-server.service"
PORT = 8090
SELF = os.path.realpath(__file__)
USER_AGENT = "go-euc-appliance"
GIB = 1024 ** 3
MIB = 1024 ** 2
# vendor: where "Download" fetches the slot's ISO from (catalogue.json), and the only hosts its links may use
WINDOWS = {"size": (1 * GIB, 16 * GIB, "a Windows installation ISO is 4 to 8 GB"), "updates": True,
           "vendor": "microsoft", "vendor_name": "Microsoft", "download_label": "Download evaluation"}
VENDOR_HOSTS = {"microsoft": lambda host: host == "microsoft.com" or host.endswith(".microsoft.com"),
                "nutanix": lambda host: host == "download.nutanix.com"}
SLOTS = {
    "windows_server_2022": {"label": "Windows Server 2022", "variable": "NUTANIX_ISO_WS2022", **WINDOWS},
    "windows_server_2025": {"label": "Windows Server 2025", "variable": "NUTANIX_ISO_WS2025", **WINDOWS},
    "windows_11": {"label": "Windows 11", "variable": "NUTANIX_ISO_WIN11", **WINDOWS},
    # The Nutanix VirtIO ISO is public on download.nutanix.com (the link is listed in the Community Edition download
    # thread, behind a My Nutanix login). benchmarkle needs Nutanix's own layout ("Windows Server 2025\x64",
    # "Windows 11\x64") and Nutanix-VirtIO*.msi, both on 1.2.5; the Fedora virtio-win ISO is no substitute.
    "nutanix_virtio": {"label": "Nutanix VirtIO drivers", "variable": "NUTANIX_VIRTIO_ISO", "updates": True,
                       "vendor": "nutanix", "vendor_name": "Nutanix", "download_label": "Download from Nutanix",
                       "size": (10 * MIB, 4 * GIB, "the Nutanix VirtIO ISO is well under 4 GB"),
                       "help": {"summary": "Newer VirtIO version? Where to find its link",
                                "steps": ["Sign in to My Nutanix with your (free) account:",
                                          "Select Community Edition.",
                                          "The Community Edition download thread lists the Nutanix VirtIO links: copy "
                                          "the VirtIO ISO link (it ends in .iso; the x64 and x86 .msi installers "
                                          "listed there are no use here).",
                                          "Come back here, click Paste a link, paste it and click Download. Or "
                                          "download the ISO to this computer and use Upload instead. Either replaces "
                                          "the current version once the new file is complete."],
                                "link": "https://my.nutanix.com/", "link_text": "my.nutanix.com"}},
}
DISK_MARGIN = 2 * GIB                   # left free after a download or upload
CHUNK = 16 * 1024 * 1024                # browser upload chunk (nginx allows 20 MB on /api/iso/upload)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,199}$")


class Fail(Exception):
    pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, data, mode=0o600):
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def remove(*paths):
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def ensure_dirs():
    for path, mode in ((ISO_DIR, 0o755), (META_DIR, 0o755), (WORK_DIR, 0o700)):
        os.makedirs(path, exist_ok=True)
        os.chmod(path, mode)


def need_slot(data):
    slot = str(data.get("slot", ""))
    if slot not in SLOTS:
        raise Fail("Pick Windows Server 2022, Windows Server 2025, Windows 11 or the Nutanix VirtIO drivers.")
    return slot


def iso_path(slot):
    return os.path.join(ISO_DIR, f"{slot}.iso")


def meta_path(slot):
    return os.path.join(META_DIR, f"{slot}.json")


def work(slot, ext):
    """WORK_DIR/<slot>.<ext>: part (partial file), job (what the job does), log, rc, progress."""
    return os.path.join(WORK_DIR, f"{slot}.{ext}")


def unit(slot):
    return f"go-euc-iso-{slot.replace('_', '-')}"


def fmt_gb(size):
    return f"{size / 1e9:.1f} GB"


# ----------------------------------------------------------------------------- jobs

def job_running(slot):
    state = subprocess.run(["systemctl", "is-active", unit(slot)], capture_output=True, text=True).stdout.strip()
    return state in ("active", "activating")


def start_worker(slot):
    for ext in ("log", "rc", "progress"):
        remove(work(slot, ext))
    subprocess.run(["systemctl", "reset-failed", unit(slot)], capture_output=True)
    script = (f"{SELF} worker {slot} >>{work(slot, 'log')} 2>&1; echo $? >{work(slot, 'rc')}")
    result = subprocess.run(["systemd-run", "--unit", unit(slot), "--collect", "--quiet", "-p", "TimeoutStopSec=15",
                             "/bin/bash", "-c", script], capture_output=True, text=True)
    if result.returncode != 0:
        raise Fail(f"Could not start the job: {result.stderr.strip()[:200]}")


def part_size(slot):
    try:
        return os.path.getsize(work(slot, "part"))
    except OSError:
        return 0


def job_status(slot):
    job = read_json(work(slot, "job"))
    running = job_running(slot)
    try:
        log = open(work(slot, "log"), encoding="utf-8", errors="replace").read()
    except OSError:
        log = None
    try:
        code = int(open(work(slot, "rc")).read().strip())
    except (OSError, ValueError):
        code = None
    if running:
        progress = read_json(work(slot, "progress"), {})
        if progress.get("phase"):
            phase, done, total = progress["phase"], progress.get("done"), progress.get("total")
        else:
            phase, done, total = "downloading", part_size(slot), ((job or {}).get("resolved") or {}).get("size")
        state = "running"
    elif job and job.get("kind") == "upload":
        state, phase, done, total = "uploading", "uploading", part_size(slot), job.get("size")
    elif log is not None:
        state, phase, done, total = ("succeeded" if code == 0 else "failed"), None, None, None
    else:
        return {"state": "none"}
    return {"state": state, "kind": (job or {}).get("kind"), "phase": phase, "done": done, "total": total,
            "exit_code": code, "log": "\n".join((log or "").splitlines()[-40:])}


# ----------------------------------------------------------------------------- sources

def valid_catalogue(data):
    isos = (data or {}).get("isos")
    if not isinstance(isos, dict):
        return None
    out = {}
    for slot in SLOTS:
        entry = isos.get(slot) or {}
        url = str(entry.get("url", ""))
        host = urllib.parse.urlsplit(url).hostname or ""
        if url.startswith("https://") and VENDOR_HOSTS[SLOTS[slot]["vendor"]](host):
            out[slot] = {"url": url, "release": str(entry.get("release", ""))[:120]}
    return out or None


def catalogue():
    """The Microsoft evaluation links: GO-EUC/go-euc-appliance main (cached 6 h), else the cache, else the built-in
    copy. Returns ({slot: {url, release}}, source)."""
    cached = read_json(CATALOGUE_CACHE) or {}
    previous = valid_catalogue(cached.get("data"))
    if time.time() - cached.get("fetched", 0) < CATALOGUE_MAX_AGE:
        # A failed fetch is remembered too, so an appliance without internet doesn't wait on every status call
        if previous:
            return previous, "GitHub" if not cached.get("failed") else "GitHub (cached)"
        return valid_catalogue(read_json(BUILTIN_CATALOGUE)) or {}, "built in"
    data = None
    try:
        req = urllib.request.Request(REMOTE_CATALOGUE, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as res:
            raw = json.loads(res.read(65536).decode("utf-8"))
        data = raw if valid_catalogue(raw) else None
    except (OSError, ValueError, urllib.error.URLError):
        data = None
    ensure_dirs()
    if data:
        write_json(CATALOGUE_CACHE, {"fetched": time.time(), "data": data})
        return valid_catalogue(data), "GitHub"
    write_json(CATALOGUE_CACHE, {"fetched": time.time(), "data": cached.get("data"), "failed": True})
    if previous:
        return previous, "GitHub (cached)"
    return valid_catalogue(read_json(BUILTIN_CATALOGUE)) or {}, "built in"


def resolve(url):
    """Follow redirects with HEAD (or a 1-byte GET where HEAD is refused): {url, size, etag, last_modified, file}."""
    def ask(method, extra):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, **extra})
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.geturl(), res.headers, res.status
    try:
        final, headers, _ = ask("HEAD", {})
        size = headers.get("Content-Length")
    except urllib.error.HTTPError as err:
        if err.code not in (403, 405, 501):
            raise Fail(f"The link answered HTTP {err.code}.")
        try:
            final, headers, status = ask("GET", {"Range": "bytes=0-0"})
        except (urllib.error.URLError, OSError) as err2:
            raise Fail(f"The link can't be reached: {err2}")
        total = re.search(r"/(\d+)$", headers.get("Content-Range", ""))
        size = total.group(1) if total else (headers.get("Content-Length") if status == 200 else None)
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise Fail(f"The link can't be reached: {getattr(err, 'reason', err)}")
    name = os.path.basename(urllib.parse.unquote(urllib.parse.urlsplit(final).path)) or "download.iso"
    return {"url": final, "size": int(size) if size and size.isdigit() else None,
            "etag": headers.get("ETag") or None, "last_modified": headers.get("Last-Modified") or None, "file": name}


def check_size(size, slot):
    low, high, expect = SLOTS[slot]["size"]
    if size is not None and not low <= size <= high:
        raise Fail(f"That file is {fmt_gb(size)}: {expect}.")


def check_disk(needed):
    free = shutil.disk_usage(WORK_DIR).free
    if free < needed + DISK_MARGIN:
        raise Fail(f"Not enough free disk space: {fmt_gb(needed)} needed plus {fmt_gb(DISK_MARGIN)} to spare, "
                   f"{fmt_gb(free)} free. Delete an ISO you don't use, or give the appliance a bigger disk "
                   "(it grows its file system by itself).")


def lan_ip():
    out = subprocess.run(["ip", "-4", "-o", "route", "get", "1.1.1.1"], capture_output=True, text=True).stdout
    m = re.search(r"\bsrc (\d+\.\d+\.\d+\.\d+)", out)
    if m:
        return m.group(1)
    out = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    return out[0] if out else "127.0.0.1"


# ----------------------------------------------------------------------------- commands

def cmd_status(_):
    ensure_dirs()
    ip = lan_ip()
    base = f"http://{ip}:{PORT}"
    updates = read_json(UPDATES_FILE, {})
    cat, cat_source = catalogue()
    isos = []
    for slot, info in SLOTS.items():
        meta = read_json(meta_path(slot)) if os.path.exists(iso_path(slot)) else None
        entry = {"slot": slot, "label": info["label"], "variable": info["variable"], "file": f"{slot}.iso",
                 "present": bool(meta), "job": job_status(slot), "evaluation": cat.get(slot),
                 "updates": info["updates"], "vendor": info["vendor"], "vendor_name": info["vendor_name"],
                 "download_label": info["download_label"], "help": info.get("help")}
        if meta:
            entry.update({k: meta.get(k) for k in ("size", "sha256", "version", "source", "source_url", "release",
                                                    "original_name", "updated")})
            entry["url"] = f"{base}/{meta['version']}/{slot}.iso"
            entry["url_latest"] = f"{base}/{slot}.iso"
            entry["update"] = (updates.get("slots") or {}).get(slot)
        isos.append(entry)
    usage = shutil.disk_usage(WORK_DIR)
    server = subprocess.run(["systemctl", "is-active", SERVER_UNIT], capture_output=True, text=True).stdout.strip()
    return {"ok": True, "server": {"running": server == "active", "port": PORT, "base_url": base},
            "disk": {"free": usage.free, "total": usage.total}, "catalogue": cat_source,
            "updates_checked": updates.get("checked"), "chunk": CHUNK, "isos": isos}


def cmd_download(data):
    ensure_dirs()
    slot = need_slot(data)
    if job_running(slot):
        raise Fail(f"{SLOTS[slot]['label']} is already being downloaded or checked.")
    url = str(data.get("url") or "").strip()
    if url:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or len(url) > 2000:
            raise Fail("Paste an http:// or https:// link to the ISO file.")
        source, release = "url", ""
    else:
        entry = catalogue()[0].get(slot)
        if not entry:
            raise Fail(f"No {SLOTS[slot]['vendor_name']} download link is known for {SLOTS[slot]['label']}: "
                       "paste a link instead.")
        url, source, release = entry["url"], SLOTS[slot]["vendor"], entry["release"]
    found = resolve(url)
    check_size(found["size"], slot)
    old = read_json(work(slot, "job")) or {}
    resume = (old.get("kind") == "download" and (old.get("resolved") or {}).get("url") == found["url"]
              and (old.get("resolved") or {}).get("size") == found["size"] and found["size"] is not None)
    if not resume:
        remove(work(slot, "part"))
    check_disk((found["size"] or 8 * GIB) - part_size(slot))
    write_json(work(slot, "job"), {"kind": "download", "slot": slot, "url": url, "source": source, "release": release,
                                    "resolved": found, "started": now()})
    start_worker(slot)
    size = f" ({fmt_gb(found['size'])})" if found["size"] else ""
    return {"ok": True, "message": f"Downloading {found['file']}{size} as {slot}.iso"
                                   f"{', resuming the partial download' if resume and part_size(slot) else ''}."}


def cmd_upload_start(data):
    ensure_dirs()
    slot = need_slot(data)
    if job_running(slot):
        raise Fail(f"{SLOTS[slot]['label']} is busy: wait for its download or check to finish, or cancel it.")
    name = os.path.basename(str(data.get("name", "")).strip())
    if not NAME_RE.match(name) or not name.lower().endswith(".iso"):
        raise Fail("Choose an .iso file.")
    try:
        size = int(data.get("size"))
    except (TypeError, ValueError):
        raise Fail("The file size is missing.")
    check_size(size, slot)
    old = read_json(work(slot, "job")) or {}
    offset = part_size(slot) if (old.get("kind") == "upload" and old.get("name") == name and old.get("size") == size) else 0
    if offset == 0 or offset > size:
        offset = 0
        remove(work(slot, "part"))
        fd = os.open(work(slot, "part"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
    check_disk(size - offset)
    write_json(work(slot, "job"), {"kind": "upload", "slot": slot, "name": name, "size": size,
                                    "started": old.get("started") if offset else now()})
    for ext in ("log", "rc", "progress"):
        remove(work(slot, ext))
    return {"ok": True, "offset": offset, "chunk": CHUNK,
            "message": f"Resuming the upload of {name} at {fmt_gb(offset)}." if offset else f"Uploading {name}."}


def cmd_upload_finish(data):
    slot = need_slot(data)
    job = read_json(work(slot, "job")) or {}
    if job.get("kind") != "upload":
        raise Fail("No upload is waiting for this ISO.")
    if part_size(slot) != job.get("size"):
        raise Fail(f"The upload is incomplete: {fmt_gb(part_size(slot))} of {fmt_gb(job['size'])} arrived.")
    start_worker(slot)
    return {"ok": True, "message": f"Checking {job['name']} and publishing it as {slot}.iso."}


def cmd_cancel(data):
    slot = need_slot(data)
    subprocess.run(["systemctl", "stop", unit(slot)], capture_output=True)
    remove(*(work(slot, ext) for ext in ("part", "job", "progress", "log", "rc")))
    return {"ok": True, "message": f"Stopped; the partial {SLOTS[slot]['label']} file is removed."}


def cmd_delete(data):
    slot = need_slot(data)
    if job_running(slot):
        raise Fail("Cancel its download first.")
    remove(iso_path(slot), meta_path(slot))
    updates = read_json(UPDATES_FILE, {})
    (updates.get("slots") or {}).pop(slot, None)
    if updates:
        write_json(UPDATES_FILE, updates)
    return {"ok": True, "message": f"{slot}.iso deleted."}


def cmd_check_updates(_):
    ensure_dirs()
    cat = catalogue()[0]
    results = {}
    for slot in SLOTS:
        meta = read_json(meta_path(slot)) if os.path.exists(iso_path(slot)) else None
        if not meta or not SLOTS[slot]["updates"] or meta.get("source") not in (SLOTS[slot]["vendor"], "url"):
            continue
        entry = cat.get(slot) if meta["source"] == SLOTS[slot]["vendor"] else {"url": meta.get("source_url"), "release": ""}
        if not entry or not entry.get("url"):
            continue
        try:
            found = resolve(entry["url"])
        except Fail as err:
            results[slot] = {"available": False, "error": str(err)}
            continue
        had = meta.get("resolved") or {}
        reasons = []
        if entry.get("release") and entry["release"] != meta.get("release"):
            reasons.append(entry["release"])
        if found["url"] != had.get("url"):
            reasons.append(f"new file {found['file']}")
        elif found["etag"] and had.get("etag") and found["etag"] != had.get("etag"):
            reasons.append("the file changed")
        elif found["size"] and found["size"] != meta.get("size"):
            reasons.append("the file size changed")
        results[slot] = {"available": bool(reasons), "detail": ", ".join(reasons), "size": found["size"],
                         "release": entry.get("release") or meta.get("release")}
    write_json(UPDATES_FILE, {"checked": now(), "slots": results})
    status = cmd_status(None)
    count = sum(1 for r in results.values() if r.get("available"))
    status["message"] = (f"{count} update{'s' if count != 1 else ''} available." if count
                         else "Every downloaded ISO is up to date." if results else "No downloaded ISO to check.")
    return status


# ----------------------------------------------------------------------------- worker

def progress(slot, phase, done=None, total=None):
    write_json(work(slot, "progress"), {"phase": phase, "done": done, "total": total})


def is_iso(path):
    """ISO 9660 primary volume descriptor ("CD001" at byte 32769); Microsoft's UDF media carry it too."""
    with open(path, "rb") as fh:
        fh.seek(32769)
        return fh.read(5) == b"CD001"


def worker(slot):
    job = read_json(work(slot, "job"))
    if not job:
        raise Fail("no job")
    part = work(slot, "part")
    if job["kind"] == "download":
        found = job["resolved"]
        expected = found.get("size")
        print(f"[iso] {SLOTS[slot]['label']}: {job['url']}", flush=True)
        print(f"[iso] file {found['file']}{f' ({fmt_gb(expected)})' if expected else ''}", flush=True)
        if not (expected and part_size(slot) == expected):
            if part_size(slot):
                print(f"[iso] resuming at {fmt_gb(part_size(slot))}", flush=True)
            curl = ["curl", "-fL", "--retry", "5", "--retry-delay", "15", "--retry-all-errors", "--connect-timeout", "30",
                    "--speed-limit", "10240", "--speed-time", "300", "-sS", "-C", "-", "-A", USER_AGENT,
                    "-o", part, found["url"]]
            rc = subprocess.run(curl).returncode
            if rc != 0:
                raise Fail(f"the download stopped (curl exit code {rc}); press Download again to resume it")
        if expected and part_size(slot) != expected:
            raise Fail(f"downloaded {part_size(slot)} bytes, expected {expected}; press Download again to resume")
        source = {"source": job["source"], "source_url": job["url"], "release": job.get("release", ""),
                  "original_name": found["file"], "resolved": found}
    else:
        print(f"[iso] {SLOTS[slot]['label']}: uploaded {job['name']} ({fmt_gb(job['size'])})", flush=True)
        source = {"source": "upload", "source_url": None, "release": "", "original_name": job["name"], "resolved": None}

    progress(slot, "checking")
    if not is_iso(part):
        remove(part, work(slot, "job"))
        raise Fail("this is not an ISO image (no ISO 9660 volume descriptor); the file was removed")
    total = os.path.getsize(part)
    check_size(total, slot)
    digest = hashlib.sha256()
    done, last = 0, 0.0
    print("[iso] computing SHA-256", flush=True)
    with open(part, "rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(block)
            done += len(block)
            if time.time() - last > 2:
                progress(slot, "hashing", done, total)
                last = time.time()
    sha = digest.hexdigest()
    os.chmod(part, 0o644)
    os.replace(part, iso_path(slot))
    write_json(meta_path(slot), {"slot": slot, "size": total, "sha256": sha, "version": sha[:12], "updated": now(),
                                 **source}, mode=0o644)
    remove(work(slot, "job"), work(slot, "progress"))
    updates = read_json(UPDATES_FILE, {})
    if (updates.get("slots") or {}).pop(slot, None) is not None:
        write_json(UPDATES_FILE, updates)
    print(f"[iso] published {slot}.iso ({fmt_gb(total)}), SHA-256 {sha}", flush=True)
    print(f"[iso] URL: http://{lan_ip()}:{PORT}/{sha[:12]}/{slot}.iso", flush=True)


COMMANDS = {"status": cmd_status, "download": cmd_download, "upload-start": cmd_upload_start,
            "upload-finish": cmd_upload_finish, "cancel": cmd_cancel, "delete": cmd_delete,
            "check-updates": cmd_check_updates}


def main():
    if os.geteuid() != 0:
        print(json.dumps({"ok": False, "message": "go-euc-iso must run as root"}))
        return 1
    if len(sys.argv) == 3 and sys.argv[1] == "worker" and sys.argv[2] in SLOTS:
        try:
            worker(sys.argv[2])
            return 0
        except Fail as err:
            remove(work(sys.argv[2], "progress"))
            print(f"[iso] ERROR: {err}", flush=True)
            return 1
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__, file=sys.stderr)
        return 2
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    try:
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        print(json.dumps({"ok": False, "message": "Invalid request."}))
        return 1
    try:
        result = COMMANDS[sys.argv[1]](data)
    except Fail as err:
        result = {"ok": False, "message": str(err)}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
