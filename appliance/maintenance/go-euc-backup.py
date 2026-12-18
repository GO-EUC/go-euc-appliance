#!/usr/bin/env python3
"""GO-EUC appliance: backups (Maintenance > Backups).

    go-euc-backup.py list                      JSON: every backup on the appliance, the disk space, and the running job
    go-euc-backup.py job                       JSON: the running (or last) maintenance job and its log
    go-euc-backup.py start ACTION [ARGS]       JSON: run an action in the background (go-euc-maintenance-job):
                                                 create | export | update (the containers) | restore ID [options]
    go-euc-backup.py create [--reason R] [--note TEXT] [--files DIR]
                                               make a restore point (prints its log; the last line is "ID: <id>")
    go-euc-backup.py restore ID [--with-grafana | --data-only]
                                               put a backup back (prints its log); --data-only: a restore point's
                                               data, with the containers staying on their current versions
    go-euc-backup.py restore-part ID KEY       put one container's data back (influxdb, grafana, portainer); leaves
                                               the container stopped (the container update's rollback)
    go-euc-backup.py delete ID                 JSON
    go-euc-backup.py path ID                   JSON: the file or folder to download
    go-euc-backup.py upload-start              JSON in {"name", "size"}: get ready for an upload in chunks
    go-euc-backup.py upload-finish             JSON: check the uploaded file and add it to the backups

Three kinds, under /var/backups/go-euc:
  restore-points/<id>/   a restore point: InfluxDB, Grafana and Portainer data as files (each container paused for the
                         copy, so it is consistent without stopping anything), and the container versions that ran.
                         Made before every container update and appliance release, and when asked. Restores on this
                         appliance only: data and versions exactly as they were. The newest 5 automatic ones are kept,
                         the ones made by hand until deleted.
  go-euc-backup-*.tar.gz an export (go-euc-backup.sh): every bucket as line protocol, collector settings, Grafana. Made to
                         move to a new appliance: restoring it there adds the data to that appliance's own buckets.
  release-*/ branch-*/   the appliance files an appliance release replaced (go-euc-release.py); restoring puts them back.
"""
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone

BACKUP_ROOT = "/var/backups/go-euc"
POINTS = os.path.join(BACKUP_ROOT, "restore-points")
UPLOADS = os.path.join(BACKUP_ROOT, "uploads")
STATE_DIR = "/var/lib/go-euc/backups"
JOB = os.path.join(STATE_DIR, "job.json")
JOB_LOG = os.path.join(STATE_DIR, "job.log")
JOB_UNIT = "go-euc-maintenance-job"
LOCK = "/run/lock/go-euc-maintenance.lock"
CREDENTIALS = "/opt/influx-grafana/credentials.env"
RELEASE_FILE = "/etc/go-euc/release"
CONTAINERS_CMD = "/usr/local/bin/go-euc-containers.py"
RELEASE_CMD = "/usr/local/bin/go-euc-release.py"
EXPORT_CMD = "/usr/local/bin/go-euc-backup.sh"
IMPORT_CMD = "/usr/local/bin/go-euc-restore.sh"
FORMAT = "go-euc-restore-point/1"
AUTO_KEEP = 5
SPARE_BYTES = 2 * 1024 ** 3
MAX_UPLOAD = 50 * 1024 ** 3
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
REASONS = {"manual": "Made by hand", "update": "Before a container update", "release": "Before an appliance release",
           "restore": "Before a restore"}
# The data each restore point holds: the folder, the parts in it, and the container that writes it.
PARTS = {
    "influxdb": {"container": "influxdb", "base": "/opt/influx-grafana/stack/influxdb", "items": ["data", "config"]},
    "grafana": {"container": "grafana", "base": "/opt/influx-grafana/stack/grafana", "items": ["data"]},
    "portainer": {"container": "portainer", "base": "/var/lib/docker/volumes/portainer_data", "items": ["_data"]},
}


class Fail(Exception):
    pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(text):
    print(f"[backup] {text}", flush=True)


def read_env(path):
    out = {}
    try:
        for line in open(path, encoding="utf-8"):
            m = re.match(r"^(?:export\s+)?([A-Za-z0-9_]+)=(.*)$", line.strip())
            if m:
                try:
                    out[m.group(1)] = shlex.split(m.group(2))[0] if m.group(2) else ""
                except (ValueError, IndexError):
                    out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def machine_id():
    try:
        return open("/etc/machine-id", encoding="utf-8").read().strip()
    except OSError:
        return ""


def docker(*args, timeout=120):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def size_of(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def lock():
    """One maintenance step at a time (updates, backups, restores). A step started by another one inherits its lock."""
    if os.environ.get("GOEUC_MAINTENANCE_LOCKED") == "1":
        return None
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    fh = open(LOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Fail("Another maintenance step (an update, backup or restore) is running: try again when it has finished.")
    os.environ["GOEUC_MAINTENANCE_LOCKED"] = "1"
    return fh


# ----------------------------------------------------------------------------- the list

def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def export_manifest(path):
    """An export's manifest.json: from its sidecar, else read from the archive (it is the last member) and kept."""
    side = path[:-len(".tar.gz")] + ".json"
    m = read_json(side)
    if m is not None:
        return m
    m = {}
    try:
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                if member.name.lstrip("./") == "manifest.json" and member.isfile():
                    m = json.load(tar.extractfile(member))
                    break
    except (OSError, tarfile.TarError, ValueError):
        return {"unreadable": True}
    try:
        with open(side, "w", encoding="utf-8") as fh:
            json.dump(m, fh)
        os.chmod(side, 0o600)
    except OSError:
        pass
    return m


def backups():
    items = []
    if os.path.isdir(POINTS):
        for name in os.listdir(POINTS):
            m = read_json(os.path.join(POINTS, name, "manifest.json"))
            if not m or name.startswith("."):
                continue
            items.append({"id": name, "kind": "restore-point", "created": m.get("created"), "reason": m.get("reason"),
                          "reason_text": REASONS.get(m.get("reason"), m.get("reason")), "note": m.get("note", ""),
                          "size": size_of(os.path.join(POINTS, name)), "parts": m.get("parts", {}),
                          "buckets": m.get("buckets", []), "images": m.get("images", {}), "release": m.get("release", ""),
                          "files": m.get("files") or "", "this_appliance": m.get("machine_id") in ("", machine_id())})
    if os.path.isdir(BACKUP_ROOT):
        for name in os.listdir(BACKUP_ROOT):
            path = os.path.join(BACKUP_ROOT, name)
            if name.startswith("go-euc-backup-") and name.endswith(".tar.gz") and os.path.isfile(path):
                m = export_manifest(path)
                items.append({"id": name, "kind": "export", "created": m.get("created_utc") or
                              datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "size": os.path.getsize(path), "source": m.get("source_hostname", ""),
                              "buckets": m.get("buckets", []), "grafana": bool(m.get("grafana_db")),
                              "unreadable": bool(m.get("unreadable"))})
            elif re.match(r"^(release|branch)-", name) and os.path.isdir(path) and os.path.exists(os.path.join(path, "paths.json")):
                m = re.match(r"^(release|branch)-(.+)-(\d{14})$", name)
                created = (datetime.strptime(m.group(3), "%Y%m%d%H%M%S").astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                           if m else datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                items.append({"id": name, "kind": "files", "created": created, "size": size_of(path),
                              "release": (m.group(2) if m else ""), "branch": name.startswith("branch-")})
    items.sort(key=lambda i: i.get("created") or "", reverse=True)
    return items


def find(item_id):
    if not ID_RE.match(item_id or ""):
        raise Fail("Unknown backup.")
    for item in backups():
        if item["id"] == item_id:
            return item
    raise Fail("That backup doesn't exist (any more).")


def item_path(item):
    if item["kind"] == "restore-point":
        return os.path.join(POINTS, item["id"])
    return os.path.join(BACKUP_ROOT, item["id"])


def cmd_list():
    os.makedirs(BACKUP_ROOT, mode=0o700, exist_ok=True)
    disk = shutil.disk_usage(BACKUP_ROOT)
    data = sum(size_of(os.path.join(p["base"], i)) for p in PARTS.values() for i in p["items"]
               if os.path.exists(os.path.join(p["base"], i)))
    items = backups()
    return {"ok": True, "backups": items, "disk": {"free": disk.free, "total": disk.total},
            "used": sum(i["size"] for i in items), "data_size": data, "keep_automatic": AUTO_KEEP, "job": job_state()}


# ----------------------------------------------------------------------------- restore points

def current_versions():
    try:
        r = subprocess.run([CONTAINERS_CMD, "versions"], capture_output=True, text=True, timeout=120)
        return json.loads(r.stdout or "{}").get("images", {})
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def bucket_names():
    env = read_env(CREDENTIALS)
    org, token = env.get("SAVED_INFLUX_ADMIN_ORG"), env.get("SAVED_INFLUX_ADMIN_TOKEN")
    if not org or not token:
        return []
    r = docker("exec", "influxdb", "influx", "bucket", "list", "--org", org, "--token", token, "--hide-headers", timeout=60)
    if r.returncode != 0:
        return []
    return sorted(line.split()[1] for line in r.stdout.splitlines() if len(line.split()) > 1 and not line.split()[1].startswith("_"))


def prune_automatic(protect=""):
    auto = [i for i in backups() if i["kind"] == "restore-point" and i.get("reason") != "manual" and i["id"] != protect]
    for item in auto[AUTO_KEEP:]:
        shutil.rmtree(item_path(item), ignore_errors=True)
        log(f"Removed the older automatic restore point {item['id']} (the newest {AUTO_KEEP} are kept)")


def create(reason="manual", note="", files="", protect=""):
    if reason not in REASONS:
        raise Fail("Unknown reason.")
    os.makedirs(POINTS, mode=0o700, exist_ok=True)
    held = lock()
    try:
        need = sum(size_of(os.path.join(p["base"], i)) for p in PARTS.values() for i in p["items"]
                   if os.path.exists(os.path.join(p["base"], i)))
        free = shutil.disk_usage(POINTS).free
        if free < need + SPARE_BYTES:
            raise Fail(f"Not enough disk space for a restore point: {need / 1024 ** 3:.1f} GB of data, "
                       f"{free / 1024 ** 3:.1f} GB free (2 GB stays spare). Delete older backups, or grow the disk.")
        point_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{reason}"
        work = os.path.join(POINTS, f".{point_id}.partial")
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work, mode=0o700)
        log(f"Restore point {point_id} ({REASONS[reason].lower()})")
        parts = {}
        try:
            buckets = bucket_names()
            images = current_versions()
            for key, part in PARTS.items():
                items = [i for i in part["items"] if os.path.exists(os.path.join(part["base"], i))]
                if not items:
                    continue
                running = docker("inspect", "-f", "{{.State.Running}}", part["container"]).stdout.strip() == "true"
                if running:  # paused, not stopped: its files hold still for the copy, and nothing restarts
                    docker("pause", part["container"])
                started = time.time()
                try:
                    r = subprocess.run(["tar", "-C", part["base"], "--use-compress-program=gzip -1", "-cf",
                                        os.path.join(work, f"{key}.tar.gz"), *items], capture_output=True, text=True)
                finally:
                    if running:
                        docker("unpause", part["container"])
                if r.returncode not in (0, 1):  # 1: a file changed while read (only when the container wasn't running)
                    raise Fail(f"Copying the {key} data failed: {(r.stderr or '').strip()[-200:]}")
                size = os.path.getsize(os.path.join(work, f"{key}.tar.gz"))
                parts[key] = {"size": size, "data": sum(size_of(os.path.join(part["base"], i)) for i in items)}
                log(f"  {key}: {size / 1024 ** 2:.1f} MB ({'paused' if running else 'not running'} {time.time() - started:.0f} s)")
            manifest = {"format": FORMAT, "id": point_id, "created": now(), "reason": reason, "note": note[:200],
                        "machine_id": machine_id(), "hostname": os.uname().nodename,
                        "release": read_env(RELEASE_FILE).get("APPLIANCE_RELEASE", ""), "files": files or None,
                        "parts": parts, "buckets": buckets, "images": images}
            with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, indent=1)
            for name in os.listdir(work):
                os.chmod(os.path.join(work, name), 0o600)
            os.rename(work, os.path.join(POINTS, point_id))
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        if reason != "manual":
            prune_automatic(protect)
        total = sum(p["size"] for p in parts.values())
        log(f"RESULT: Restore point {point_id} made ({total / 1024 ** 2:.1f} MB).")
        print(f"ID: {point_id}", flush=True)
        return point_id
    finally:
        if held:
            held.close()


def restore_part(point_dir, key):
    """Put one container's data back from a restore point. The container is stopped and stays stopped."""
    part = PARTS[key]
    archive = os.path.join(point_dir, f"{key}.tar.gz")
    if not os.path.exists(archive):
        return False
    docker("stop", "-t", "30", part["container"], timeout=90)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    moved = []
    try:
        for item in part["items"]:
            path = os.path.join(part["base"], item)
            if os.path.lexists(path):
                aside = os.path.join(part["base"], f".{item}.before-restore-{stamp}")
                os.rename(path, aside)
                moved.append((aside, path))
        r = subprocess.run(["tar", "-C", part["base"], "--same-owner", "-xzf", archive], capture_output=True, text=True)
        if r.returncode != 0:
            raise Fail(f"Unpacking the {key} data failed: {(r.stderr or '').strip()[-200:]}")
    except BaseException:
        for aside, path in moved:
            if os.path.lexists(path):
                shutil.rmtree(path, ignore_errors=True)
            os.rename(aside, path)
        raise
    for aside, _ in moved:
        shutil.rmtree(aside, ignore_errors=True)
    log(f"  {key}: data put back")
    return True


def restore_point(item, data_only=False):
    path = item_path(item)
    if not item.get("this_appliance"):
        raise Fail("This restore point was made on another appliance: a restore point only restores where it was made. "
                   "To move data to a new appliance, use an export.")
    log(f"Restoring restore point {item['id']}: first a restore point of how things are now, so this can be undone")
    create("restore", f"before restoring {item['id']}", protect=item["id"])
    log("Putting the data back (the containers stop for this)")
    for key in PARTS:
        restore_part(path, key)
    if data_only:
        log("Starting the containers again (on their current versions)")
        r = subprocess.run([CONTAINERS_CMD, "use", "--data-only", os.path.join(path, "manifest.json")], text=True)
    else:
        log("Starting the containers on the versions of the restore point")
        r = subprocess.run([CONTAINERS_CMD, "use", os.path.join(path, "manifest.json")], text=True)
    if r.returncode != 0:
        raise Fail("The data is back, but a container isn't healthy after starting: see the log.")
    if not data_only and item.get("files") and os.path.isdir(os.path.join(BACKUP_ROOT, item["files"])):
        log(f"Putting back the appliance files of before that release ({item['files']})")
        r = subprocess.run([RELEASE_CMD, "rollback", os.path.join(BACKUP_ROOT, item["files"])], text=True)
        if r.returncode != 0:
            raise Fail("The data and containers are back, but putting back the appliance files failed: see the log.")
    log(f"RESULT: Restored {item['id']}{' (data only)' if data_only else ''}.")


def cmd_restore(item_id, with_grafana=False, data_only=False):
    item = find(item_id)
    held = lock()
    try:
        if item["kind"] == "restore-point":
            restore_point(item, data_only)
        elif item["kind"] == "export":
            log(f"Importing export {item['id']} into this appliance's buckets")
            args = [IMPORT_CMD, item_path(item)] + (["--with-grafana"] if with_grafana else [])
            if subprocess.run(args, text=True).returncode != 0:
                raise Fail("The import failed: see the log.")
            log(f"RESULT: Imported {item['id']}.")
        else:
            log(f"Putting back the appliance files of {item['id']}")
            if subprocess.run([RELEASE_CMD, "rollback", item_path(item)], text=True).returncode != 0:
                raise Fail("Putting back the files failed: see the log.")
            log(f"RESULT: Put back the appliance files of {item['id']}.")
    finally:
        if held:
            held.close()


def cmd_delete(item_id):
    item = find(item_id)
    path = item_path(item)
    if os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
        try:
            os.remove(path[:-len(".tar.gz")] + ".json")
        except OSError:
            pass
    return {"ok": True, "message": f"Deleted {item_id}."}


def cmd_path(item_id):
    item = find(item_id)
    path = item_path(item)
    host = os.uname().nodename.split(".")[0]
    names = {"restore-point": f"go-euc-restore-point-{host}-{item['id']}.tar", "export": item["id"],
             "files": f"go-euc-files-{host}-{item['id']}.tar"}
    return {"ok": True, "path": path, "dir": os.path.isdir(path), "name": names[item["kind"]], "kind": item["kind"],
            "size": item["size"]}


# ----------------------------------------------------------------------------- uploads

def upload_paths():
    return os.path.join(UPLOADS, "upload.part"), os.path.join(UPLOADS, "upload.json")


def cmd_upload_start():
    try:
        req = json.loads(sys.stdin.read() or "{}")
        name, size = str(req.get("name", "")), int(req.get("size", 0))
    except (ValueError, TypeError):
        raise Fail("Bad request.")
    if not re.match(r"^[A-Za-z0-9._ ()-]{1,160}\.(tar|tar\.gz|tgz)$", name):
        raise Fail("Upload a backup: a .tar (restore point) or .tar.gz (export) file.")
    os.makedirs(UPLOADS, mode=0o700, exist_ok=True)
    if size <= 0 or size > MAX_UPLOAD:
        raise Fail("That file is empty or too large.")
    if shutil.disk_usage(UPLOADS).free < size * 2 + SPARE_BYTES:
        raise Fail("Not enough disk space for that upload (it needs twice its size while it is checked).")
    part, meta = upload_paths()
    open(part, "wb").close()
    os.chmod(part, 0o600)
    with open(meta, "w", encoding="utf-8") as fh:
        json.dump({"name": name, "size": size, "started": now()}, fh)
    return {"ok": True, "offset": 0}


def cmd_upload_finish():
    part, meta = upload_paths()
    info = read_json(meta) or {}
    try:
        if not os.path.exists(part) or os.path.getsize(part) != info.get("size"):
            raise Fail("The upload is incomplete: start it again.")
        try:
            tar = tarfile.open(part, "r:*")
        except tarfile.TarError:
            raise Fail("That file isn't a backup (not a tar archive).")
        with tar:
            names = tar.getnames()
            # A restore point: <id>/manifest.json in a plain tar.
            point = [n for n in names if re.match(r"^\.?/?[A-Za-z0-9._-]+/manifest\.json$", n)]
            if point and len(point) == 1:
                m = json.load(tar.extractfile(point[0]))
                point_id = point[0].lstrip("./").split("/")[0]
                if m.get("format") != FORMAT or not ID_RE.match(point_id):
                    raise Fail("That archive isn't a GO-EUC restore point.")
                if m.get("machine_id") not in ("", machine_id()):
                    raise Fail("That restore point was made on another appliance: it restores only there. To move data "
                               "to this appliance, upload an export (Export for a new appliance) instead.")
                if os.path.exists(os.path.join(POINTS, point_id)):
                    raise Fail(f"Restore point {point_id} is already on this appliance.")
                os.makedirs(POINTS, mode=0o700, exist_ok=True)
                for member in tar.getmembers():
                    if not member.name.lstrip("./").startswith(point_id + "/") and member.name.lstrip("./") != point_id:
                        raise Fail("That archive holds more than one restore point.")
                tar.extractall(POINTS, filter="data")
                return {"ok": True, "message": f"Restore point {point_id} added: restore it from the list."}
            if any(n.lstrip("./") == "manifest.json" for n in names) and any(n.lstrip("./").startswith("influx/") for n in names):
                m = json.load(tar.extractfile(next(n for n in names if n.lstrip("./") == "manifest.json")))
                if m.get("format") != 1:
                    raise Fail("That export comes from a newer appliance release: update this appliance first.")
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                host = re.sub(r"[^A-Za-z0-9-]", "-", str(m.get("source_hostname", "upload")))[:40] or "upload"
                dest = os.path.join(BACKUP_ROOT, f"go-euc-backup-{host}-uploaded-{stamp}.tar.gz")
            else:
                raise Fail("That file isn't a GO-EUC restore point or export.")
        os.rename(part, dest)
        os.chmod(dest, 0o600)
        export_manifest(dest)
        return {"ok": True, "message": f"Export from {m.get('source_hostname', 'another appliance')} added: "
                                       "use Import on it to add its data to this appliance."}
    finally:
        for path in (part, meta):
            try:
                os.remove(path)
            except OSError:
                pass


# ----------------------------------------------------------------------------- the background job

def unit_active():
    r = subprocess.run(["systemctl", "is-active", f"{JOB_UNIT}.service"], capture_output=True, text=True)
    return r.stdout.strip() in ("active", "activating")


def job_state():
    job = read_json(JOB) or {}
    running = unit_active()
    if job.get("state") == "running" and not running:
        job.update(state="failed", message="The step stopped before it finished (the appliance may have restarted).")
    try:
        with open(JOB_LOG, encoding="utf-8", errors="replace") as fh:
            text = fh.read()[-60000:]
    except OSError:
        text = ""
    job.update(running=running, log=text)
    return job


ACTIONS = {
    "create": ("Restore point", lambda a: [sys.executable, os.path.abspath(__file__), "create", "--reason", "manual"]),
    "export": ("Export for a new appliance", lambda a: [EXPORT_CMD]),
    "update": ("Container update", lambda a: [CONTAINERS_CMD, "update"]),
    "restore": ("Restore", lambda a: [sys.executable, os.path.abspath(__file__), "restore", *a]),
}


def cmd_start(action, args):
    if action not in ACTIONS:
        raise Fail("Unknown action.")
    if unit_active():
        raise Fail(f"{(read_json(JOB) or {}).get('title', 'A maintenance step')} is running: wait for it to finish.")
    title, argv = ACTIONS[action]
    if action == "restore":
        item = find(args[0] if args else "")
        title = {"restore-point": "Restore", "export": "Import export", "files": "Restore appliance files"}[item["kind"]]
        args = [item["id"]] + [a for a in ("--with-grafana", "--data-only") if a in args]
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    open(JOB_LOG, "w").close()
    os.chmod(JOB_LOG, 0o600)
    job = {"action": action, "title": title, "args": args, "started": now(), "state": "running"}
    with open(JOB, "w", encoding="utf-8") as fh:
        json.dump(job, fh)
    subprocess.run(["systemctl", "reset-failed", f"{JOB_UNIT}.service"], capture_output=True)
    r = subprocess.run(["systemd-run", "--unit", JOB_UNIT, "--collect", "--quiet", "-p", "Nice=10",
                        "-p", "IOSchedulingClass=best-effort", "-p", f"StandardOutput=append:{JOB_LOG}",
                        "-p", f"StandardError=append:{JOB_LOG}", sys.executable, os.path.abspath(__file__), "job-run",
                        "--", *argv(args)], capture_output=True, text=True)
    if r.returncode != 0:
        job.update(state="failed", message="Couldn't start it.", finished=now())
        with open(JOB, "w", encoding="utf-8") as fh:
            json.dump(job, fh)
        raise Fail(f"Couldn't start it: {r.stderr.strip()[-200:]}")
    return {"ok": True, "message": f"{title}: started, follow it in Activity.", "job": job_state()}


def cmd_job_run(argv):
    started = time.time()
    rc = subprocess.run(argv).returncode
    job = read_json(JOB) or {}
    try:
        lines = open(JOB_LOG, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        lines = []
    results = [line.split("RESULT:", 1)[1].strip() for line in lines if "RESULT:" in line]
    fails = [line.split("FAILED:", 1)[1].strip() for line in lines if "FAILED:" in line]
    message = (fails[-1] if rc and fails else results[-1] if results else
               (lines[-1].strip() if lines else "")) or ("Done." if rc == 0 else f"It failed (exit code {rc}).")
    job.update(state="succeeded" if rc == 0 else "failed", message=message[:400], finished=now(),
               seconds=round(time.time() - started))
    with open(JOB, "w", encoding="utf-8") as fh:
        json.dump(job, fh)
    subprocess.run(["logger", "-t", "go-euc-maintenance", f"{job.get('title', 'job')}: {job['state']}: {message[:300]}"])
    return rc


# ----------------------------------------------------------------------------- main

def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    json_cmds = {"list": lambda: cmd_list(), "job": lambda: {"ok": True, **job_state()},
                 "start": lambda: cmd_start(args[1] if len(args) > 1 else "", args[2:]),
                 "delete": lambda: cmd_delete(args[1] if len(args) > 1 else ""),
                 "path": lambda: cmd_path(args[1] if len(args) > 1 else ""),
                 "upload-start": cmd_upload_start, "upload-finish": cmd_upload_finish}
    if cmd in json_cmds:
        try:
            out = json_cmds[cmd]()
        except Fail as err:
            out = {"ok": False, "message": str(err)}
        print(json.dumps(out))
        return 0 if out.get("ok") else 1
    try:
        if cmd == "job-run":
            return cmd_job_run(args[args.index("--") + 1:])
        if cmd == "create":
            opts = dict(zip(args[1::2], args[2::2]))
            create(opts.get("--reason", "manual"), opts.get("--note", ""), opts.get("--files", ""))
            return 0
        if cmd == "restore" and len(args) > 1:
            cmd_restore(args[1], "--with-grafana" in args, "--data-only" in args)
            return 0
        if cmd == "restore-part" and len(args) > 2 and args[2] in PARTS:
            item = find(args[1])
            if item["kind"] != "restore-point":
                raise Fail("Only a restore point holds container data.")
            return 0 if restore_part(item_path(item), args[2]) else 1
    except Fail as err:
        log(f"FAILED: {err}")
        return 1
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
