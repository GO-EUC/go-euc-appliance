#!/usr/bin/env python3
"""GO-EUC appliance: which appliance release this is, whether GitHub has a newer one, and installing it in place.

    go-euc-release.py status            JSON: installed release, latest release on GitHub, update available, the last
                                        install (state, log)
    go-euc-release.py check             status, asking GitHub again (ignores the 6-hour cache)
    go-euc-release.py install [tag]     install a release's scripts and pages (default: the latest) in the background
                                        (systemd unit go-euc-release-install); follow it with status
    go-euc-release.py run <tag>         what install runs: the install itself, in the foreground
    go-euc-release.py rollback <dir>    put back the files a release replaced (/var/backups/go-euc/release-*), from
                                        Maintenance > Backups

The installed release is /etc/go-euc/release (APPLIANCE_RELEASE=v4.1, APPLIANCE_COMMIT=..., stamped by the image build;
"dev" for a build that wasn't a release). Releases come from https://github.com/GO-EUC/go-euc-appliance/releases: only
a published release (not a draft or pre-release) is installed, from its tag's source.

What an install does:
  0. runs the full appliance update first (OS packages, containers, dashboards, Telegraf); stops when it fails;
  1. downloads the release's source and checks that it is that tag's commit;
  2. installs exactly the files the image build copies in (the --copy-in lines of appliance/build-appliance.sh, except
     the dashboard bundle and Telegraf, which the full update refreshes), with the build's links and service enables;
  3. writes the landing page from the release's go-euc-firstboot.sh, and the page assets and Research Builder;
  4. applies the idempotent configuration steps: go-euc-local-access.sh, go-euc-sso.py apply (nginx, Grafana) and
     go-euc-tunnel.py apply (a GO-EUC tunnel's cloudflared);
  5. restarts the appliance's own services, and rebuilds the runner image when its Dockerfile changed;
  6. stamps /etc/go-euc/release;
  7. moves the containers onto the release's image lines (go-euc-containers.py update).
Before step 2 it makes a restore point (go-euc-backup.py: data and container versions) and stops when it can't.
Every file it replaces is kept under /var/backups/go-euc/release-<from>-<time>/ first; when a step fails, all of them
are put back and the services restarted, so the appliance stays on the release it had.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

REPO = "GO-EUC/go-euc-appliance"
RELEASE_FILE = "/etc/go-euc/release"
STATE_DIR = "/var/lib/go-euc/release"
CACHE = os.path.join(STATE_DIR, "latest.json")
LOG = os.path.join(STATE_DIR, "install.log")
RESULT = os.path.join(STATE_DIR, "install.json")
BACKUP_ROOT = "/var/backups/go-euc"
UNIT = "go-euc-release-install"
PUBLIC_DIR = "/opt/influx-grafana/public"
SKIP = ("Dashboards.zip", "Telegraf")  # refreshed by the full update, not part of the release source
SERVICES = ("go-euc-webfiles", "go-euc-iso-server")
BACKUP_CMD = "/usr/local/bin/go-euc-backup.py"
CONTAINERS_CMD = "/usr/local/bin/go-euc-containers.py"
TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+(\.[0-9]+)?$")


class Fail(Exception):
    pass


def log(text):
    print(text, flush=True)


def read_env(path):
    out = {}
    try:
        for line in open(path, encoding="utf-8"):
            m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
            if m:
                out[m.group(1)] = m.group(2).strip("'\"")
    except OSError:
        pass
    return out


def installed():
    r = read_env(RELEASE_FILE)
    return {"release": r.get("APPLIANCE_RELEASE", ""), "commit": r.get("APPLIANCE_COMMIT", ""),
            "installed": r.get("APPLIANCE_INSTALLED", "") or r.get("APPLIANCE_BUILT", "")}


def version_key(tag):
    m = re.match(r"^v(\d+)\.(\d+)(?:\.(\d+))?$", tag or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def github(path, timeout=20):
    req = urllib.request.Request(f"https://api.github.com{path}", headers={
        "Accept": "application/vnd.github+json", "User-Agent": "go-euc-appliance", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as err:
        raise Fail(f"GitHub answered HTTP {err.code} on {path}.")
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise Fail(f"Can't reach GitHub ({getattr(err, 'reason', err)}).")


def latest(force=False):
    """The newest published release ({tag, name, url, published, notes}); cached 6 hours, failures too."""
    try:
        if not force and time.time() - os.path.getmtime(CACHE) < 6 * 3600:
            return json.load(open(CACHE, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    try:
        rel = github(f"/repos/{REPO}/releases/latest")
        out = {"tag": rel.get("tag_name", ""), "name": rel.get("name", ""), "url": rel.get("html_url", ""),
               "published": rel.get("published_at", ""), "notes": (rel.get("body") or "")[:4000], "error": ""}
    except Fail as err:
        out = {"tag": "", "error": str(err)}
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    return out


def job_state():
    r = subprocess.run(["systemctl", "show", "-p", "ActiveState", "-p", "Result", f"{UNIT}.service"], capture_output=True, text=True)
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    try:
        result = json.load(open(RESULT, encoding="utf-8"))
    except (OSError, ValueError):
        result = {}
    try:
        text = open(LOG, encoding="utf-8", errors="replace").read()[-20000:]
    except OSError:
        text = ""
    running = props.get("ActiveState") in ("active", "activating")
    return {"state": "running" if running else result.get("state", "none"), "log": text,
            "tag": result.get("tag", ""), "finished": result.get("finished", ""), "message": result.get("message", "")}


def status(force=False):
    mine, new = installed(), latest(force)
    have, want = version_key(mine["release"]), version_key(new.get("tag"))
    if have:
        available = bool(want) and want > have
    elif mine["release"] == "dev" and mine["installed"]:
        # A development build: a release published after it was built or installed is newer
        available = bool(want) and (new.get("published") or "") > mine["installed"]
    else:
        available = False  # no stamp (a hand-patched appliance): can't tell, so never offer a possible downgrade
    return {"ok": True, "installed": mine, "latest": new, "update_available": available,
            "comparable": have is not None, "job": job_state()}


# ----------------------------------------------------------------------------- install

def manifest(src):
    """The build's own list (appliance/build-appliance.sh): copy-ins, links and enabled services."""
    text = open(os.path.join(src, "appliance", "build-appliance.sh"), encoding="utf-8").read()
    copies = [(a, b) for a, b in re.findall(r'--copy-in "\$\{ROOT_DIR\}/([^":]+):([^"]+)"', text)
              if os.path.basename(a) not in SKIP]
    links = re.findall(r'--run-command "ln -sf (/\S+) (/\S+)"', text)
    if len(copies) < 20:
        raise Fail("The release's build-appliance.sh doesn't list its files as expected: not installing it.")
    return copies, links


def backup(paths, root):
    for path in paths:
        if os.path.lexists(path):
            dest = os.path.join(root, path.lstrip("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.copytree(path, dest, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(path, dest, follow_symlinks=False)
    with open(os.path.join(root, "paths.json"), "w", encoding="utf-8") as fh:
        json.dump(sorted(paths), fh)


def restore(root):
    paths = json.load(open(os.path.join(root, "paths.json"), encoding="utf-8"))
    for path in paths:
        saved = os.path.join(root, path.lstrip("/"))
        if os.path.lexists(saved):
            if os.path.isdir(saved) and not os.path.islink(saved):
                shutil.copytree(saved, path, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(saved, path, follow_symlinks=False)
        elif os.path.isfile(path):
            os.remove(path)  # new in the failed release


def install_tree(src, copies):
    """Copies like virt-customize --copy-in: a file into the directory, a directory (recursively) into it."""
    for rel, dest_dir in copies:
        source = os.path.join(src, rel)
        if not os.path.exists(source):
            raise Fail(f"The release has no {rel}.")
        os.makedirs(dest_dir, exist_ok=True)
        target = os.path.join(dest_dir, os.path.basename(rel))
        if os.path.isdir(source):
            shutil.copytree(source, target, dirs_exist_ok=True)
        else:
            tmp = target + ".new"
            shutil.copy2(source, tmp)
            exe = dest_dir in ("/usr/local/bin",) or rel.endswith("step1_install_base.sh")
            os.chmod(tmp, 0o755 if exe else 0o644)
            os.replace(tmp, target)


def landing_page(src):
    """The landing page as the release's first boot writes it (a static block, no substitutions)."""
    text = open(os.path.join(src, "appliance", "firstboot", "go-euc-firstboot.sh"), encoding="utf-8").read()
    start = text.find('cat > "${PUBLIC_INDEX_FILE}" <<\'EOF\'\n')
    if start < 0:
        raise Fail("The release's go-euc-firstboot.sh has no landing page block.")
    start = text.index("\n", start) + 1
    end = text.find("\nEOF\n", start)
    page = text[start:end + 1]
    if "<html" not in page or "</html>" not in page:
        raise Fail("The release's landing page looks incomplete: not installing it.")
    return page


TELEGRAF_REFRESH = "/usr/local/bin/go-euc-refresh-telegraf.sh"


def telegraf_refresh_script(src):
    """go-euc-refresh-telegraf.sh as the release's first boot writes it (a static block), or None in an older release."""
    text = open(os.path.join(src, "appliance", "firstboot", "go-euc-firstboot.sh"), encoding="utf-8").read()
    start = text.find('cat > "${TELEGRAF_REFRESH_SCRIPT}" <<\'EOF\'\n')
    if start < 0:
        return None
    start = text.index("\n", start) + 1
    end = text.find("\nEOF\n", start)
    script = text[start:end + 1]
    return script if script.startswith("#!/usr/bin/env bash") and "telegraf.exe" in script else None


def sha(path):
    try:
        return hashlib.sha256(open(path, "rb").read()).hexdigest()
    except OSError:
        return ""


def run(*args, check=True, timeout=1800):
    r = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    for line in (r.stdout + r.stderr).strip().splitlines()[-15:]:
        log(f"    {line}")
    if check and r.returncode != 0:
        raise Fail(f"{os.path.basename(args[0])} {' '.join(args[1:2])} failed (exit code {r.returncode}).")
    return r


def do_install(tag):
    if not TAG_RE.match(tag or ""):
        raise Fail("A release tag looks like v4.1.")
    rel = github(f"/repos/{REPO}/releases/tags/{tag}")
    if rel.get("draft") or rel.get("prerelease"):
        raise Fail(f"{tag} is a draft or pre-release: only published releases are installed.")
    ref = github(f"/repos/{REPO}/git/ref/tags/{tag}")
    obj = ref.get("object") or {}
    commit = obj.get("sha", "")
    if obj.get("type") == "tag":  # annotated tag: its commit
        commit = (github(f"/repos/{REPO}/git/tags/{commit}").get("object") or {}).get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        raise Fail(f"Can't find the commit of {tag}.")
    mine = installed()
    if os.path.exists("/usr/local/bin/go-euc-appliance-update.sh"):
        log("==> Full appliance update: OS packages, containers, dashboards, Telegraf (this takes a while)")
        r = subprocess.run(["/usr/local/bin/go-euc-appliance-update.sh"], stdout=sys.stdout, stderr=sys.stdout, timeout=5400)
        if r.returncode != 0:
            raise Fail(f"The full appliance update failed (exit code {r.returncode}): the scripts and pages were not changed.")
        if os.path.exists("/var/run/reboot-required"):
            log("==> An OS update needs a restart: restart the appliance after this update.")
    work = os.path.join(STATE_DIR, f"src-{tag}")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, mode=0o700)
    archive = os.path.join(work, "source.tar.gz")
    log(f"==> Downloading {REPO} {tag} ({commit[:12]})")
    req = urllib.request.Request(f"https://codeload.github.com/{REPO}/tar.gz/{commit}", headers={"User-Agent": "go-euc-appliance"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(archive, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    with tarfile.open(archive) as tar:
        top = {m.name.split("/", 1)[0] for m in tar.getmembers()}
        if len(top) != 1 or not next(iter(top)).endswith(commit):
            raise Fail("The downloaded source isn't that release's commit.")
        tar.extractall(work, filter="data")
    src = os.path.join(work, next(iter(top)))
    copies, links = manifest(src)
    page = landing_page(src)
    refresh = telegraf_refresh_script(src)
    targets = [os.path.join(d, os.path.basename(r)) for r, d in copies]
    extra = [TELEGRAF_REFRESH, os.path.join(PUBLIC_DIR, "index.html"), os.path.join(PUBLIC_DIR, "builder"), os.path.join(PUBLIC_DIR, "assets"),
             os.path.join(PUBLIC_DIR, "login"),
             RELEASE_FILE] + [b for _, b in links]
    root = os.path.join(BACKUP_ROOT, f"release-{mine['release'] or 'unknown'}-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    point = ""
    if os.path.exists(BACKUP_CMD):  # data and container versions, with a link to the file backup below
        log("==> Restore point (data and container versions) before the release")
        r = run(BACKUP_CMD, "create", "--reason", "release", "--note", f"before {tag}", "--files", os.path.basename(root),
                check=False)
        m = re.search(r"^ID: (\S+)$", r.stdout, re.M)
        if r.returncode != 0 or not m:
            raise Fail("No restore point could be made, so the release wasn't installed (see the log; free disk space?).")
        point = m.group(1)
    log(f"==> Backing up the files it replaces: {root}")
    backup(targets + extra, root)
    runner_before = sha("/opt/go-euc-installer/runner/Dockerfile")
    links_before = {name for _, name in links if os.path.lexists(name)}
    try:
        log(f"==> Installing {len(copies)} files and folders (the image build's list)")
        install_tree(src, copies)
        for target, name in links:
            if re.search(r"/(multi-user|timers)\.target\.wants/", name) or (os.path.lexists(name) and not os.path.islink(name)):
                continue  # services and timers: enabled below, only when new
            tmp = name + ".new"
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.symlink(target, tmp)
            os.replace(tmp, name)
        log("==> Landing page, page assets and Research Builder")
        tmp = os.path.join(PUBLIC_DIR, "index.html.new")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(page)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(PUBLIC_DIR, "index.html"))
        if refresh:  # written by first boot only, so an update brings it here (the full update runs it)
            with open(TELEGRAF_REFRESH + ".new", "w", encoding="utf-8") as fh:
                fh.write(refresh)
            os.chmod(TELEGRAF_REFRESH + ".new", 0o755)
            os.replace(TELEGRAF_REFRESH + ".new", TELEGRAF_REFRESH)
        for sub in ("assets", "builder", "login"):
            source = os.path.join("/opt/go-euc-installer/web", sub)
            if os.path.isdir(source):
                shutil.copytree(source, os.path.join(PUBLIC_DIR, sub), dirs_exist_ok=True)
                for name in os.listdir(os.path.join(PUBLIC_DIR, sub)):
                    os.chmod(os.path.join(PUBLIC_DIR, sub, name), 0o644)
        log("==> systemd units")
        run("systemctl", "daemon-reload")
        # A service the release adds is enabled; the ones the appliance already has keep their state (first boot and
        # its clean-up disable themselves once the appliance is set up).
        for target, name in links:
            unit = os.path.basename(target)
            if "/multi-user.target.wants/" in name and name not in links_before and not re.search(r"firstboot|postsetup|autogrow", unit):
                run("systemctl", "enable", unit, check=False)
            elif "/timers.target.wants/" in name and name not in links_before:
                run("systemctl", "enable", "--now", unit, check=False)  # a new timer: on now, not only after a restart
        log("==> Configuration steps (nginx allow-lists, Google sign-in, Grafana)")
        run("/usr/local/bin/go-euc-local-access.sh")
        if os.path.exists("/usr/local/bin/go-euc-sso.py"):
            run("/usr/local/bin/go-euc-sso.py", "apply")
        if os.path.exists("/usr/local/bin/go-euc-tunnel.py"):  # a GO-EUC tunnel: cloudflared on this release's image
            run("/usr/local/bin/go-euc-tunnel.py", "apply", check=False)
        if os.path.exists("/usr/local/bin/go-euc-security-scan.py"):  # its daily timer follows the appliance's setting
            run("/usr/local/bin/go-euc-security-scan.py", "status", check=False)
        if sha("/opt/go-euc-installer/runner/Dockerfile") != runner_before and os.path.exists("/usr/local/bin/go-euc-runner.sh"):
            log("==> The runner image changed: rebuilding it (a few minutes)")
            run("/usr/local/bin/go-euc-runner.sh", "build")
            status_out = run("/usr/local/bin/go-euc-runner.sh", "status", check=False).stdout
            if '"registered": true' in status_out:
                run("/usr/local/bin/go-euc-runner.sh", "restart")
        log("==> Restarting the appliance's services")
        for svc in SERVICES:
            run("systemctl", "restart", svc, check=False)
    except (Fail, OSError, subprocess.SubprocessError) as err:
        log(f"==> Failed: {err}. Putting the previous files back.")
        restore(root)
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        subprocess.run(["/usr/local/bin/go-euc-local-access.sh"], capture_output=True)
        for svc in SERVICES:
            subprocess.run(["systemctl", "restart", svc], capture_output=True)
        raise Fail(f"{err} The appliance stays on {mine['release'] or 'its previous files'} (backup: {root}).")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    stamp = {"APPLIANCE_RELEASE": tag, "APPLIANCE_COMMIT": commit,
             "APPLIANCE_INSTALLED": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with open(RELEASE_FILE, "w", encoding="utf-8") as fh:
        fh.write("".join(f"{k}={v}\n" for k, v in stamp.items()))
    os.chmod(RELEASE_FILE, 0o644)
    try:
        os.remove(CACHE)
    except OSError:
        pass
    if os.path.exists(CONTAINERS_CMD):  # the release's image lines (images.json) may have moved
        log("==> Containers on the release's image lines")
        run(CONTAINERS_CMD, "update", *(["--restore-point", point] if point else []), check=False, timeout=7200)
    log(f"==> Done: the appliance runs {tag}. Reload the page.")


def cmd_run(tag):
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        do_install(tag)
        result = {"state": "succeeded", "message": f"The appliance runs {tag}."}
        code = 0
    except Fail as err:
        log(f"==> {err}")
        result = {"state": "failed", "message": str(err)}
        code = 1
    result.update(tag=tag, started=started, finished=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    with open(RESULT, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    return code


def cmd_install(tag):
    if job_state()["state"] == "running":
        raise Fail("An appliance update is already running.")
    tag = tag or latest(force=True).get("tag", "")
    if not TAG_RE.match(tag or ""):
        raise Fail("GitHub has no appliance release to install.")
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    open(LOG, "w").close()
    try:
        os.remove(RESULT)
    except OSError:
        pass
    subprocess.run(["systemctl", "reset-failed", f"{UNIT}.service"], capture_output=True)
    r = subprocess.run(["systemd-run", "--unit", UNIT, "--collect", "--quiet", "-p", f"StandardOutput=append:{LOG}",
                        "-p", f"StandardError=append:{LOG}", sys.executable, os.path.abspath(__file__), "run", tag],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise Fail(f"Couldn't start the update: {r.stderr.strip()[-200:]}")
    return {"ok": True, "tag": tag, "message": f"Installing appliance release {tag}: follow it in Activity."}


def cmd_rollback(root):
    """Put back the appliance files a release (or a branch install) replaced: Maintenance > Backups."""
    root = os.path.realpath(root)
    if os.path.dirname(root) != BACKUP_ROOT or not os.path.exists(os.path.join(root, "paths.json")):
        print("[release] Not a file backup of a release.", flush=True)
        return 1
    log(f"==> Putting back the files of {os.path.basename(root)}")
    try:
        restore(root)
    except (OSError, ValueError) as err:
        log(f"==> FAILED: {err}")
        return 1
    run("systemctl", "daemon-reload", check=False)
    run("/usr/local/bin/go-euc-local-access.sh", check=False)
    if os.path.exists("/usr/local/bin/go-euc-sso.py"):
        run("/usr/local/bin/go-euc-sso.py", "apply", check=False)
    log("==> RESULT: The appliance files are back; its services restart now. Reload the page in a minute.")
    for svc in SERVICES:  # last: this restarts the page's own API
        subprocess.run(["systemctl", "restart", "--no-block", svc], capture_output=True)
    return 0


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "rollback" and len(sys.argv) > 2:
        if os.geteuid() != 0:
            os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
        return cmd_rollback(sys.argv[2])
    if cmd not in ("status", "check", "install", "run"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    if cmd == "run":
        return cmd_run(sys.argv[2] if len(sys.argv) > 2 else "")
    try:
        out = status(force=cmd == "check") if cmd in ("status", "check") else cmd_install(sys.argv[2] if len(sys.argv) > 2 else "")
    except Fail as err:
        out = {"ok": False, "message": str(err)}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
