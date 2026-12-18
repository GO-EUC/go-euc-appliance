#!/usr/bin/env python3
"""Every container image the appliance runs: one JSON list for the security scan workflow's matrix.

    [{"name": "influxdb-2-alpine", "key": "influxdb", "ref": "influxdb:2-alpine", "source": "appliance/images.json",
      "follows": "newest 2.x, Alpine"}, ...,
     {"name": "benchmarkle-runner", "key": "benchmarkle-runner", "ref": "", "build": "appliance/runner", ...}]

key (the image without its version) names the image's code scanning category, so a newer image replaces the older
one's alerts instead of leaving them open.

Where they come from:
  appliance/images.json    the lines the appliance's containers follow (go-euc-containers.py). A line with a pattern
                           (Grafana 13.x) is resolved the way the appliance does it: the newest matching Docker Hub tag,
                           else the line's default. "follows" marks them: their fixes come with upstream's next image.
  pinned in the scripts    the *_IMAGE="..." lines of the shell scripts and the IMAGE / TRIVY_IMAGE constants of the
                           Python scripts, for any image the lines don't cover (Trivy itself).
  appliance/runner         built on the appliance from its Dockerfile, so the workflow builds it too.
"""
import glob
import json
import os
import re
import sys
import urllib.parse
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LINES = os.path.join(ROOT, "appliance", "images.json")
SHELL = re.compile(r'^\s*[A-Z_]*_IMAGE="([^"$]+)"', re.M)
PYTHON = re.compile(r'^(?:[A-Z_]+_)?IMAGE\s*=\s*"([^"]+)"', re.M)


def repo_of(ref):
    ref = ref.split("@")[0]
    return ref.rsplit(":", 1)[0] if ":" in ref.rsplit("/", 1)[-1] else ref


def newest_tag(img):
    """The newest Docker Hub tag that matches the line's pattern (as go-euc-containers.py), or None."""
    repo = img["repo"] if "/" in img["repo"] else f"library/{img['repo']}"
    ns, name = repo.split("/", 1)
    query = urllib.parse.urlencode({"page_size": 100, "ordering": "last_updated", "name": img.get("filter", "")})
    try:
        req = urllib.request.Request(f"https://hub.docker.com/v2/namespaces/{ns}/repositories/{name}/tags?{query}",
                                     headers={"User-Agent": "go-euc-security-scan"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            tags = [t["name"] for t in json.load(resp).get("results", [])]
    except (OSError, ValueError, KeyError) as err:
        print(f"Docker Hub didn't answer for {img['repo']} ({err}): using the line's default.", file=sys.stderr)
        return None
    found = [(tuple(int(g) for g in m.groups()), t) for t in tags for m in [re.match(img["match"], t)] if m]
    return max(found)[1] if found else None


def entry(ref, source, follows=""):
    name = re.sub(r"[^a-z0-9.]+", "-", ref.split("@")[0].lower()).strip("-")
    key = re.sub(r"[^a-z0-9]+", "-", repo_of(ref).lower()).strip("-")
    out = {"name": name, "key": key, "ref": ref, "source": source}
    if follows:
        out["follows"] = follows
    return out


def main():
    out, repos = [], set()
    for img in json.load(open(LINES, encoding="utf-8"))["images"]:
        tag = img.get("tag") or newest_tag(img) or img.get("default")
        out.append(entry(f"{img['repo']}:{tag}", "appliance/images.json", img["line"]))
        repos.add(img["repo"])
    files = [os.path.join(ROOT, "scripts", "step1_install_base.sh")] + sorted(glob.glob(os.path.join(ROOT, "appliance", "maintenance", "*")))
    pinned = {}
    for path in files:
        pattern = SHELL if path.endswith(".sh") else PYTHON if path.endswith(".py") else None
        if not pattern:
            continue
        for ref in pattern.findall(open(path, encoding="utf-8").read()):
            if repo_of(ref) in repos or ref.split("/")[0] == "go-euc":
                continue  # a line's default, or built locally (the runner): see below
            pinned.setdefault(ref, os.path.relpath(path, ROOT))
    out += [entry(ref, source) for ref, source in sorted(pinned.items())]
    out.append({"name": "benchmarkle-runner", "key": "benchmarkle-runner", "ref": "", "build": "appliance/runner",
                "source": "appliance/runner/Dockerfile"})
    if len(out) < 8:
        print(f"Only {len(out)} images found: the lines or pins moved? Fix .github/scripts/pinned-images.py.", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
