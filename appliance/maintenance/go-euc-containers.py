#!/usr/bin/env python3
"""GO-EUC appliance: the container images (Maintenance > Containers).

    go-euc-containers.py status            JSON: per image its line, what runs, and the last update
    go-euc-containers.py check             JSON: status, after asking Docker Hub what each line has now (no download)
    go-euc-containers.py start             JSON: start an update in the background (go-euc-backup.py start update)
    go-euc-containers.py update [--restore-point ID]
                                           the update itself (prints its log); the full appliance update runs it
    go-euc-containers.py ref KEY           print the image a container is to use (step1_install_base.sh)
    go-euc-containers.py versions          JSON: the image each container uses now (for a restore point)
    go-euc-containers.py use [--data-only] MANIFEST
                                           start every container on the versions of a restore point (its manifest.json);
                                           --data-only: start the ones whose data was put back, on their current images

Each image follows a line (/opt/go-euc-installer/images.json): a moving tag such as influxdb:2-alpine, or the newest
Docker Hub tag that matches a pattern (grafana/grafana 13.x). The update:
  1. asks Docker Hub what each line points to now, and compares that with the image the container runs;
  2. when something changed, makes a restore point (go-euc-backup.py create --reason update) and stops if it can't;
  3. per container: keeps its current image (goeuc-rollback/<key>:previous), pulls the new one, starts the container on
     it and waits until it is healthy (running, not restarting, its health URL answering); a tag it leaves (grafana 13.4
     for 13.5) is removed, so only the previous image stays, until the next update;
  4. a container that doesn't come back is rolled back: its previous image, and for InfluxDB, Grafana and Portainer
     their data from the restore point. That version is then skipped until the line moves on;
  5. runs the security scan, when the daily scan is on.
The tunnel (cloudflared) and the collectors (Telegraf) read their image from current.env; when they aren't set up, the
update only notes the image they will start on. The Claude agent's image (python) runs only during a design
(go-euc-claude-agent.py): the update downloads it, and the next design starts on it.
"""
import fcntl
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

LINES = "/opt/go-euc-installer/images.json"
STATE_DIR = "/var/lib/go-euc/containers"
STATE = os.path.join(STATE_DIR, "state.json")
RESULT = os.path.join(STATE_DIR, "last-update.json")
CHECK = os.path.join(STATE_DIR, "check.json")
CURRENT_ENV = os.path.join(STATE_DIR, "current.env")
STACK = "/opt/influx-grafana/stack/docker-compose.yml"
CONFIG = "/etc/go-euc/config.env"
BACKUP_CMD = "/usr/local/bin/go-euc-backup.py"
COLLECTOR_CMD = "/usr/local/bin/go-euc-collector.sh"
TUNNEL_CMD = "/usr/local/bin/go-euc-tunnel.py"
JOB = "/var/lib/go-euc/backups/job.json"
JOB_UNIT = "go-euc-maintenance-job"
LOCK = "/run/lock/go-euc-maintenance.lock"
NETWORK = "monitoring_net"
HEALTH_TIMEOUT = 240
PROXIED = ("influxdb", "grafana", "goeucweb", "portainer")  # the containers nginx proxies to
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json"])


class Fail(Exception):
    pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(text):
    print(f"[containers] {text}", flush=True)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    tmp = path + ".new"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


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


def lines():
    data = read_json(LINES)
    if not data or not isinstance(data.get("images"), list):
        raise Fail(f"{LINES} is missing or unreadable.")
    return data["images"]


def docker(*args, timeout=120):
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timed out")


def lock():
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


# ----------------------------------------------------------------------------- where each image is set

def load_state():
    state = read_json(STATE, {}) or {}
    state.setdefault("images", {})
    state.setdefault("skip", {})
    return state


def save_state(state):
    write_json(STATE, state)
    body = "".join(f"{key.upper()}_IMAGE={shlex.quote(v['ref'])}\n" for key, v in sorted(state["images"].items()) if v.get("ref"))
    tmp = CURRENT_ENV + ".new"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("# The image each container starts on (go-euc-containers.py; read by the collectors and the tunnel)\n" + body)
    os.chmod(tmp, 0o644)
    os.replace(tmp, CURRENT_ENV)


def compose_block(text, service):
    return re.search(rf"^  {re.escape(service)}:\n((?:    .*\n|[ \t]*\n)*)", text, re.M)


def compose_ref(service):
    try:
        text = open(STACK, encoding="utf-8").read()
    except OSError:
        return ""
    block = compose_block(text, service)
    m = block and re.search(r"^    image: *(\S+)", block.group(1), re.M)
    return m.group(1).strip("'\"") if m else ""


def set_compose_ref(service, ref):
    text = open(STACK, encoding="utf-8").read()
    block = compose_block(text, service)
    if not block or not re.search(r"^    image: *\S+", block.group(1), re.M):
        raise Fail(f"The compose file has no image line for {service}.")
    new_block = re.sub(r"^    image: *\S+.*$", f"    image: {ref}", block.group(1), count=1, flags=re.M)
    text = text[:block.start(1)] + new_block + text[block.end(1):]
    with open(STACK, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(text)
        fh.truncate()


def containers_of(img):
    """The containers an image runs as (the collectors: one per enabled collector)."""
    if img["kind"] == "collectors":
        r = docker("ps", "-a", "--filter", "label=go-euc.collector", "--format", "{{.Names}}")
        return [n for n in r.stdout.split() if n]
    r = docker("inspect", "-f", "{{.Name}}", img["container"])
    return [img["container"]] if r.returncode == 0 else []


def default_ref(img):
    return f"{img['repo']}:{img.get('tag') or img.get('default')}"


def current_ref(img, state):
    ref = state["images"].get(img["key"], {}).get("ref")
    if ref:
        return ref
    if img["kind"] == "compose":
        ref = compose_ref(img["key"])
    if not ref:
        names = containers_of(img)
        if names:
            ref = docker("inspect", "-f", "{{.Config.Image}}", names[0]).stdout.strip()
    return ref or default_ref(img)


def image_info(ref, version_env=""):
    r = docker("image", "inspect", ref)  # all of it: a template naming a field an image lacks (Labels) fails
    try:
        data = json.loads(r.stdout)[0] if r.returncode == 0 else None
    except (ValueError, IndexError):
        data = None
    if not data:
        return None
    image_id, digests, created = data.get("Id", ""), data.get("RepoDigests") or [], data.get("Created", "")
    env, labels = (data.get("Config") or {}).get("Env") or [], (data.get("Config") or {}).get("Labels") or {}
    version = ""
    for item in env or []:
        k, _, v = item.partition("=")
        if version_env and k == version_env:
            version = v
    version = version or (labels or {}).get("org.opencontainers.image.version", "")
    return {"id": image_id, "digests": [d.split("@", 1)[1] for d in digests or [] if "@" in d], "version": version,
            "created": created}


def running_image(name):
    return docker("inspect", "-f", "{{.Image}}", name).stdout.strip()


def shown(ref, info):
    tag = ref.rsplit(":", 1)[-1] if ":" in ref.rsplit("/", 1)[-1] else "latest"
    if info and info.get("version") and info["version"] not in tag:
        return f"{tag} ({info['version']})"
    return tag


# ----------------------------------------------------------------------------- Docker Hub

def hub_repo(repo):
    return repo if "/" in repo else f"library/{repo}"


def fetch(url, headers=None, method="GET", timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "go-euc-appliance", **(headers or {})}, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def remote_digest(repo, tag):
    scope = urllib.parse.quote(f"repository:{hub_repo(repo)}:pull")
    with fetch(f"https://auth.docker.io/token?service=registry.docker.io&scope={scope}") as resp:
        token = json.load(resp)["token"]
    with fetch(f"https://registry-1.docker.io/v2/{hub_repo(repo)}/manifests/{tag}", method="HEAD",
               headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT}) as resp:
        return resp.headers.get("Docker-Content-Digest", "")


def tag_key(img, tag):
    m = re.match(img["match"], tag)
    return tuple(int(g) for g in m.groups()) if m else None


def newest_tag(img):
    ns, name = hub_repo(img["repo"]).split("/", 1)
    query = urllib.parse.urlencode({"page_size": 100, "ordering": "last_updated", "name": img.get("filter", "")})
    with fetch(f"https://hub.docker.com/v2/namespaces/{ns}/repositories/{name}/tags?{query}") as resp:
        tags = [t["name"] for t in json.load(resp).get("results", [])]
    found = sorted((tag_key(img, t), t) for t in tags if tag_key(img, t) is not None)
    if not found:
        raise Fail(f"Docker Hub lists no {img['repo']} tag for {img['line']}.")
    return found[-1][1]


def plan(state):
    """Per image: what runs now, what its line points to, and whether that differs."""
    out = []
    for img in lines():
        cur = current_ref(img, state)
        row = {"key": img["key"], "img": img, "current": cur, "target": cur, "digest": "", "need": False, "note": ""}
        try:
            if img.get("match"):
                tag = newest_tag(img)
                cur_tag = cur.split(":", 1)[1] if cur.startswith(img["repo"] + ":") else ""
                keep = cur_tag and tag_key(img, cur_tag) is not None and tag_key(img, cur_tag) >= tag_key(img, tag)
                row["target"] = cur if keep else f"{img['repo']}:{tag}"
            else:
                row["target"] = f"{img['repo']}:{img['tag']}"
            row["digest"] = remote_digest(img["repo"], row["target"].split(":", 1)[1])
        except (Fail, OSError, ValueError, KeyError, urllib.error.URLError) as err:
            row["note"] = f"couldn't ask Docker Hub ({err})"
            if not img.get("match") and cur != f"{img['repo']}:{img['tag']}":
                row["target"] = f"{img['repo']}:{img['tag']}"  # onto the line anyway: the pull says whether it exists
        local = image_info(row["target"])
        names = containers_of(img)
        live = names and local and all(running_image(n) == local["id"] for n in names)
        row["need"] = (row["target"] != cur or local is None or (bool(row["digest"]) and row["digest"] not in local["digests"])
                       or (bool(names) and not live))
        if row["need"] and row["digest"] and state["skip"].get(img["key"]) == row["digest"]:
            row.update(need=False, note="skipped: this version was rolled back before; waiting for a newer one")
        if row["need"] and not row["digest"] and row["target"] == cur and local is not None:
            row["need"] = bool(names) and not live  # Docker Hub unknown: only a container that isn't on its image
        row["active"] = bool(names)
        out.append(row)
    return out


# ----------------------------------------------------------------------------- applying an image

def apply_ref(img, ref, state):
    if img["kind"] == "compose":
        set_compose_ref(img["key"], ref)
    state["images"][img["key"]] = {"ref": ref, "since": now()}
    save_state(state)


def recreate(img, ref):
    kind = img["kind"]
    if kind == "compose":
        r = subprocess.run(["docker", "compose", "-f", STACK, "up", "-d", "--no-deps", img["key"]],
                           capture_output=True, text=True, timeout=900)
    elif kind == "portainer":
        docker("rm", "-f", img["container"])
        r = docker("run", "-d", "--name", img["container"], "--restart=always", "--network", NETWORK, "-p", "9443:9443",
                   "-v", "/var/run/docker.sock:/var/run/docker.sock", "-v", "portainer_data:/data", ref,
                   "--base-url", "/portainer")
    elif kind == "tunnel":
        r = subprocess.run([TUNNEL_CMD, "apply"], capture_output=True, text=True, timeout=900)
    elif kind == "collectors":
        r = subprocess.run([COLLECTOR_CMD, "all", "apply-enabled"], capture_output=True, text=True, timeout=1800)
    elif kind == "agent":  # throwaway containers: the next design starts on the new image
        return None
    else:
        raise Fail(f"Unknown kind {kind}.")
    if r.returncode == 0 and img["key"] in PROXIED:  # nginx looks addresses up when it starts: a new container, a new one
        docker("exec", "goeuc-nginx", "nginx", "-s", "reload")
    if r.returncode != 0:
        out = (r.stderr or r.stdout or "").strip().splitlines()
        errors = [line for line in out if re.search(r"error|failed|denied|not found", line, re.I)]
        return [(errors or out or ["failed"])[0].replace("docker: Error response from daemon: ", "")]
    return None


def container_ip(name):
    r = docker("inspect", "-f", "{{range $n, $c := .NetworkSettings.Networks}}{{$c.IPAddress}} {{end}}", name)
    return (r.stdout.split() or [""])[0]


def check_once(img, name, baseline):
    r = docker("inspect", "-f", "{{.State.Running}} {{.State.Restarting}} {{.RestartCount}}", name)
    if r.returncode != 0:
        return False, "the container doesn't exist"
    running, restarting, count = r.stdout.split()
    if running != "true" or restarting == "true":
        return False, "the container isn't running"
    if baseline is not None and int(count) > baseline:
        return False, "the container keeps restarting"
    if img.get("health"):
        url = img["health"].format(ip=container_ip(name))
        try:
            ctx = ssl._create_unverified_context()  # the container's own self-signed certificate (Portainer)
            with urllib.request.urlopen(url, timeout=5, context=ctx) as resp:
                if resp.status >= 500:
                    return False, f"{url} answers {resp.status}"
        except urllib.error.HTTPError as err:
            if err.code >= 500 or img["key"] != "portainer":
                return False, f"its health check answers {err.code}"
        except (OSError, ValueError) as err:
            return False, f"its health check doesn't answer ({getattr(err, 'reason', err)})"
    if img.get("exec_check"):
        r = docker("exec", name, *img["exec_check"])
        if r.returncode != 0:
            return False, f"{' '.join(img['exec_check'])} fails: {(r.stderr or r.stdout).strip()[-200:]}"
    return True, ""


def healthy(img):
    names = containers_of(img)
    if not names:
        return (img["kind"] in ("tunnel", "collectors", "agent")), "the container wasn't created"
    baselines = {}
    for n in names:
        r = docker("inspect", "-f", "{{.RestartCount}}", n)
        baselines[n] = int(r.stdout.strip() or 0) if r.returncode == 0 else None
    deadline, good, why = time.time() + HEALTH_TIMEOUT, 0, ""
    while time.time() < deadline:
        results = [check_once(img, n, baselines[n]) for n in names]
        bad = [w for ok, w in results if not ok]
        if bad and "keeps restarting" in bad[0]:
            return False, bad[0]
        good = 0 if bad else good + 1
        why = bad[0] if bad else ""
        if good >= 3:  # healthy three times, 5 s apart
            return True, ""
        time.sleep(5)
    return False, why or "it didn't become healthy in time"


def scan_enabled():
    return read_env(CONFIG).get("SECURITY_SCAN_ENABLED", "true").lower() not in ("false", "0", "no", "off")


# ----------------------------------------------------------------------------- commands

def cmd_update(restore_point=""):
    held = lock()
    started = now()
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    state = load_state()
    items, rp = [], restore_point
    try:
        log("Asking Docker Hub what each image's line points to")
        rows = plan(state)
        for row in rows:
            if row["note"]:
                log(f"  {row['img']['name']}: {row['note']}")
        todo = [r for r in rows if r["need"]]
        write_json(CHECK, {"checked": now(), "rows": [{k: r[k] for k in ("key", "current", "target", "need", "note")} for r in rows]})
        if not todo:
            result = {"state": "succeeded", "message": "Every container is on the newest image of its line."}
            log(f"RESULT: {result['message']}")
            return finish(result, started, items, rp)
        if not rp and any(r["active"] for r in todo):
            names = ", ".join(r["img"]["name"] for r in todo)
            log(f"Updates for {names}: first a restore point")
            r = subprocess.run([BACKUP_CMD, "create", "--reason", "update", "--note", f"before updating {names}"],
                               capture_output=True, text=True)
            for line in (r.stdout + r.stderr).strip().splitlines():
                print(line, flush=True)
            m = re.search(r"^ID: (\S+)$", r.stdout, re.M)
            if r.returncode != 0 or not m:
                fails = re.findall(r"FAILED: (.*)", r.stdout + r.stderr)
                raise Fail(f"No restore point could be made, so nothing was changed. {fails[-1] if fails else ''}".strip())
            rp = m.group(1)
        for row in todo:
            items.append(update_one(row, state, rp))
        docker("image", "prune", "-f", timeout=600)
        updated = [i for i in items if i["state"] == "updated"]
        rolled = [i for i in items if i["state"] == "rolled-back"]
        optional = {i["key"] for i in lines() if i.get("optional")}  # GO-EUC Web: the appliance works without it
        broken = [i for i in items if i["state"] == "broken" and i["key"] not in optional]
        failed = [i for i in items if i["state"] == "failed" or (i["state"] == "broken" and i["key"] in optional)]
        parts = []
        if updated:
            parts.append("Updated " + ", ".join(f"{i['name']} {i['from']} → {i['to']}" for i in updated) + ".")
        if rolled:
            parts.append("Rolled back " + ", ".join(f"{i['name']} ({i['reason']})" for i in rolled) + ".")
        if broken:
            parts.append("Not running: " + ", ".join(f"{i['name']} ({i['reason']})" for i in broken) + ".")
        if failed:
            parts.append("Not updated: " + ", ".join(f"{i['name']} ({i['reason']})" for i in failed) + ".")
        noted = [i for i in items if i["state"] == "noted"]
        if noted and not (updated or rolled or broken or failed):
            parts.append("Nothing running changed: " + ", ".join(f"{i['name']} will start on {i['to']}" for i in noted) + ".")
        result = {"state": "failed" if broken else "attention" if (rolled or failed) else "succeeded",
                  "message": " ".join(parts) or "Nothing changed."}
        if updated and scan_enabled():
            subprocess.run(["systemctl", "start", "--no-block", "go-euc-security-scan.service"], capture_output=True)
            log("Started the security scan for the new images")
        log(("FAILED: " if broken else "RESULT: ") + result["message"])
        return finish(result, started, items, rp)
    except Fail as err:
        log(f"FAILED: {err}")
        return finish({"state": "failed", "message": str(err)}, started, items, rp)
    finally:
        if held:
            held.close()


def update_one(row, state, rp):
    img, cur, target = row["img"], row["current"], row["target"]
    venv = img.get("version_env", "")
    item = {"key": img["key"], "name": img["name"], "from": shown(cur, image_info(cur, venv)), "to": "", "state": "", "reason": ""}
    names = containers_of(img)
    old_id = running_image(names[0]) if names else (image_info(cur) or {}).get("id", "")
    if old_id:
        docker("tag", old_id, f"goeuc-rollback/{img['key']}:previous")
    log(f"{img['name']}: pulling {target}")
    r = docker("pull", target, timeout=1800)
    info = image_info(target, venv)
    if r.returncode != 0 or not info:
        why = ((r.stderr or r.stdout or "").strip().splitlines() or ["no answer"])[-1][-160:]
        item.update(state="failed", reason=f"the download failed: {why}" if r.returncode else "the image can't be read after the download")
        log(f"  {item['reason']}")
        return item
    item["to"] = shown(target, info)
    if not names:
        apply_ref(img, target, state)
        item.update(state="noted")
        log(f"  not running here: it will start on {target}")
        return item
    apply_ref(img, target, state)
    error = recreate(img, target)
    ok, why = (False, f"it didn't start: {error[0][-160:]}") if error else healthy(img)
    if ok:
        item["state"] = "updated"
        state["skip"].pop(img["key"], None)
        save_state(state)
        if cur != target:  # the old tag only: its image stays one update as goeuc-rollback/<key>:previous, then is pruned
            docker("image", "rm", cur)
        log(f"  {img['name']} runs {item['to']} (was {item['from']})")
        return item
    log(f"  {img['name']} on {target} isn't healthy: {why}. Rolling back to {cur}")
    item["reason"] = why
    bad_digests = info["digests"]
    if old_id:
        docker("tag", old_id, cur)
    if img.get("data") and rp:
        r = subprocess.run([BACKUP_CMD, "restore-part", rp, img["key"]], capture_output=True, text=True)
        for line in (r.stdout + r.stderr).strip().splitlines():
            print(line, flush=True)
    apply_ref(img, cur, state)
    error = recreate(img, cur)
    ok2, why2 = (False, error[0]) if error else healthy(img)
    if bad_digests:
        state["skip"][img["key"]] = row["digest"] or bad_digests[0]
    save_state(state)
    if ok2:
        item["state"] = "rolled-back"
        log(f"  {img['name']} is back on {item['from']}; {item['to']} is skipped until a newer one comes out")
    else:
        item.update(state="broken", reason=f"{why}; and back on {item['from']}: {why2}")
        log(f"  {img['name']} didn't come back on {item['from']} either: {why2}")
    return item


def finish(result, started, items, rp):
    result.update(started=started, finished=now(), items=items, restore_point=rp or "")
    write_json(RESULT, result)
    subprocess.run(["logger", "-t", "go-euc-containers", f"{result['state']}: {result['message'][:400]}"])
    return {"succeeded": 0, "attention": 3}.get(result["state"], 1)  # 3: rolled back or not updated


def cmd_versions():
    state = load_state()
    out = {}
    for img in lines():
        ref = current_ref(img, state)
        names = containers_of(img)
        image_id = running_image(names[0]) if names else ""
        info = image_info(image_id or ref, img.get("version_env", "")) or {}
        out[img["key"]] = {"ref": ref, "id": info.get("id", ""), "version": shown(ref, info), "name": img["name"]}
    return {"ok": True, "images": out}


def cmd_use(manifest_path, data_only=False):
    """Start each container on the image a restore point recorded. The current version of a line is then skipped by
    the update, so a restore isn't undone the next night."""
    held = lock()
    state = load_state()
    try:
        recorded = {} if data_only else (read_json(manifest_path, {}) or {}).get("images", {})
        bad = []
        for img in lines():
            want = recorded.get(img["key"])
            names = containers_of(img)
            if not want or not want.get("ref"):
                if img.get("data") and names:  # its data was put back: start it again on what it ran
                    if recreate(img, current_ref(img, state)) or not healthy(img)[0]:
                        bad.append(img["name"])
                continue
            ref, image_id = want["ref"], want.get("id", "")
            now_id = running_image(names[0]) if names else ""
            if image_id and docker("image", "inspect", image_id).returncode == 0:
                docker("tag", image_id, ref)
            elif docker("pull", ref, timeout=1800).returncode != 0:
                log(f"{img['name']}: {ref} is neither on the appliance nor downloadable; it stays as it is")
                bad.append(img["name"])
                continue
            else:
                log(f"{img['name']}: the exact image of the restore point is gone; using what {ref} points to now")
            changed = bool(now_id) and now_id != (image_info(ref) or {}).get("id")
            if changed:
                skip = (image_info(now_id) or {}).get("digests", [])
                if skip:
                    state["skip"][img["key"]] = skip[0]
            apply_ref(img, ref, state)
            if not names:
                continue
            if changed or img.get("data") or img["kind"] == "compose":
                log(f"{img['name']}: starting on {want.get('version') or ref}")
                error = recreate(img, ref)
                ok, why = (False, error[0]) if error else healthy(img)
                if not ok:
                    log(f"  {img['name']} isn't healthy: {why}")
                    bad.append(img["name"])
        save_state(state)
        if bad:
            log(f"FAILED: Not healthy after the restore: {', '.join(bad)}.")
            return 1
        log("RESULT: " + ("The containers run again." if data_only else "Every container runs the version of the restore point."))
        return 0
    finally:
        if held:
            held.close()


def job_state():
    job = read_json(JOB, {}) or {}
    r = subprocess.run(["systemctl", "is-active", f"{JOB_UNIT}.service"], capture_output=True, text=True)
    job["running"] = r.stdout.strip() in ("active", "activating")
    return job


def cmd_status(check=False):
    state = load_state()
    rows = {}
    if check:
        rows = {r["key"]: r for r in plan(state)}
        write_json(CHECK, {"checked": now(), "rows": [{k: r[k] for k in ("key", "current", "target", "need", "note")}
                                                        for r in rows.values()]})
    cached = read_json(CHECK, {}) or {}
    if not rows:
        rows = {r["key"]: r for r in cached.get("rows", [])}
    images = []
    for img in lines():
        ref = current_ref(img, state)
        names = containers_of(img)
        image_id = running_image(names[0]) if names else ""
        info = image_info(image_id or ref, img.get("version_env", "")) or {}
        states = [docker("inspect", "-f", "{{.State.Status}}", n).stdout.strip() for n in names]
        row = rows.get(img["key"], {})
        images.append({"key": img["key"], "name": img["name"], "line": img["line"], "ref": ref,
                       "version": shown(ref, info), "created": info.get("created", ""), "containers": names,
                       "state": ("not set up" if not names else ", ".join(sorted(set(states)))),
                       "update": bool(row.get("need")) and row.get("current") == ref and (bool(names) or row.get("target") != ref),
                       "target": row.get("target", ""), "note": row.get("note", ""),
                       "skipped": "rolled back before" in row.get("note", "")})
    return {"ok": True, "images": images, "checked": cached.get("checked", ""), "last": read_json(RESULT),
            "job": job_state()}


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd == "ref" and len(args) > 1:  # no root needed: step1 and the collectors ask this
        try:
            img = next(i for i in lines() if i["key"] == args[1])
        except (Fail, StopIteration):
            return 1
        print(current_ref(img, load_state()) if os.path.exists(STATE) or os.path.exists(STACK) else default_ref(img))
        return 0
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    try:
        if cmd in ("status", "check", "versions", "start"):
            if cmd == "start":
                r = subprocess.run([BACKUP_CMD, "start", "update"], capture_output=True, text=True)
                print(r.stdout.strip() or json.dumps({"ok": False, "message": r.stderr.strip()[-300:]}))
                return r.returncode
            out = cmd_versions() if cmd == "versions" else cmd_status(check=cmd == "check")
            print(json.dumps(out))
            return 0
        if cmd == "update":
            rp = args[args.index("--restore-point") + 1] if "--restore-point" in args else ""
            return cmd_update(rp)
        if cmd == "use" and len(args) > 1:
            return cmd_use(args[-1], "--data-only" in args)
    except Fail as err:
        if cmd in ("status", "check", "versions"):
            print(json.dumps({"ok": False, "message": str(err)}))
        else:
            log(f"FAILED: {err}")
        return 1
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
