#!/usr/bin/env python3
"""GO-EUC appliance: an MCP server, so a person's own Claude (Claude Code on their laptop) can hand Testing work to the
appliance: design a research with the appliance's agent, check it, open the pull request, start and follow runs.

    go-euc-mcp.py http            stdin {"authorization", "external", "body"}: one MCP request (Streamable HTTP, JSON
                                  answers); stdout {"status", "body", "headers"}. go-euc-webfiles.py serves it at /mcp.
    go-euc-mcp.py token-create    stdin {"name", "by"}: a new access token (shown once; only its hash is stored)
    go-euc-mcp.py token-list      JSON: the tokens (name, who made it, when, last used), never the tokens themselves
    go-euc-mcp.py token-revoke    stdin {"id"}

Access: an "Authorization: Bearer goeuc_mcp_..." token made under Setup > Claude (by someone signed in to the
appliance), and only from the appliance's own network: from outside (the GO-EUC tunnel, port forwards) only Google
sign-in counts, and an MCP client can't do that. Each tool is one go-euc-benchmarkle.py command, the same as the
landing page's buttons; a client such as Claude Code asks the person before each call unless they allowed the tool.
"""
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone

TOKENS = "/etc/go-euc/mcp-tokens.json"
BENCHMARKLE = "/usr/local/bin/go-euc-benchmarkle.py"
PROTOCOL = "2025-06-18"
PREFIX = "goeuc_mcp_"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_tokens():
    try:
        with open(TOKENS, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) and isinstance(data.get("tokens"), list) else {"tokens": []}
    except (OSError, ValueError):
        return {"tokens": []}


def write_tokens(data):
    os.makedirs(os.path.dirname(TOKENS), exist_ok=True)
    tmp = TOKENS + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, TOKENS)


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def find_token(authorization):
    parts = (authorization or "").split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].startswith(PREFIX):
        return None
    want = digest(parts[1].strip())
    data = read_tokens()
    for t in data["tokens"]:
        if hmac.compare_digest(t.get("sha256", ""), want):
            if time.time() - t.get("used_ts", 0) > 300:  # not on every request
                t["used"], t["used_ts"] = now(), time.time()
                write_tokens(data)
            return t
    return None


def cmd_token_create(data):
    name = str(data.get("name") or "").strip()[:60] or "Claude Code"
    token = PREFIX + secrets.token_urlsafe(32)
    store = read_tokens()
    if len(store["tokens"]) >= 20:
        return {"ok": False, "message": "There are 20 tokens already: revoke one first."}
    entry = {"id": secrets.token_hex(6), "name": name, "by": str(data.get("by") or "")[:120], "created": now(),
             "sha256": digest(token), "hint": token[-4:], "used": ""}
    store["tokens"].append(entry)
    write_tokens(store)
    return {"ok": True, "token": token, "id": entry["id"],
            "message": f"Token “{name}” made. Copy it now: the appliance only keeps a fingerprint of it."}


def cmd_token_list(_):
    return {"ok": True, "tokens": [{k: t.get(k, "") for k in ("id", "name", "by", "created", "used", "hint")}
                                   for t in read_tokens()["tokens"]]}


def cmd_token_revoke(data):
    store = read_tokens()
    keep = [t for t in store["tokens"] if t.get("id") != data.get("id")]
    if len(keep) == len(store["tokens"]):
        return {"ok": False, "message": "No such token."}
    store["tokens"] = keep
    write_tokens(store)
    return {"ok": True, "message": "Token revoked: clients using it are refused from now on."}


# ----------------------------------------------------------------------------- tools

def benchmarkle(command, payload=None, timeout=300):
    try:
        r = subprocess.run([BENCHMARKLE, command], input=json.dumps(payload or {}), capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "The appliance took too long."}
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        return {"ok": False, "message": (r.stderr or r.stdout).strip()[-300:] or "Unexpected answer."}


def overview(_):
    s = benchmarkle("status")
    if not s.get("ok"):
        return s
    clouds = {c: {"ready": (s.get(c) or {}).get("ready"), "missing": (s.get(c) or {}).get("missing")}
              for c in ("azure", "aws", "gcp", "nutanix", "vsphere", "proxmox") if isinstance(s.get(c), dict)}
    return {"ok": True, "repository": s.get("repo"), "ref": s.get("ref"), "github": s.get("github"),
            "environment": s.get("environment"), "clouds": clouds,
            "claude": {"seat": (s.get("claude") or {}).get("configured")},
            "runner": {k: (s.get("runner") or {}).get(k) for k in ("name", "registered", "matches_environment")}}


def design(args):
    out = benchmarkle("claude-research", {"prompt": args.get("description", ""), "cloud": args.get("cloud", "azure"),
                                          "current": args.get("current")}, timeout=1300)
    if out.get("ok"):
        out.pop("steps", None)
    return out


def start_run(args):
    """A file of the repository (config) or a whole research (research): exactly what was sent, so the command itself
    refuses both or neither."""
    payload = {"validate_only": bool(args.get("validate_only")), "analyse": args.get("analyse", True)}
    if args.get("config"):
        payload["config"] = args["config"]
    if args.get("research") is not None:
        payload["file"] = args["research"]
    return benchmarkle("run-research", payload)


OBJ = {"type": "object"}
TOOLS = [
    {"name": "appliance_overview", "fn": overview, "read_only": True,
     "description": "What this GO-EUC appliance is set up for: the benchmarkle repository and ref, the GitHub account and "
                    "environment, which clouds and on-prem platforms are ready (and what they miss), Claude, the runner.",
     "schema": {"type": "object", "properties": {}}},
    {"name": "list_research", "read_only": True, "fn": lambda a: benchmarkle("research-list"),
     "description": "The research files in the benchmarkle repository, with their cloud.",
     "schema": {"type": "object", "properties": {}}},
    {"name": "get_research", "read_only": True,
     "fn": lambda a: benchmarkle("research-file", {"path": a.get("path", ""), "branch": a.get("branch", "")}),
     "description": "One research file: from the configured ref, or from a research/* branch (an open pull request).",
     "schema": {"type": "object", "required": ["path"], "properties": {
         "path": {"type": "string", "description": "research/<name>.json"},
         "branch": {"type": "string", "description": "Optional research/* branch"}}}},
    {"name": "design_research", "read_only": True, "fn": design,
     "description": "Let the appliance's Claude agent design a research from a description, with benchmarkle's guides for "
                    "the cloud and the person's regions or hosts; it checks its own design with the builder's rules. Takes "
                    "one to five minutes. Returns the research file, an explanation, caveats and problems left. Nothing "
                    "is submitted.",
     "schema": {"type": "object", "required": ["description", "cloud"], "properties": {
         "description": {"type": "string", "description": "What to test, in a sentence or two (10-8000 characters)."},
         "cloud": {"type": "string", "enum": ["azure", "aws", "gcp", "nutanix", "vsphere", "proxmox"]},
         "current": {**OBJ, "description": "Optional: a research file to change as described."}}}},
    {"name": "check_research", "read_only": True, "fn": lambda a: benchmarkle("check-research", {"file": a.get("research")}),
     "description": "Check a research file with the builder's rules (the cloud's schema, scenarios, baseline, sample size, "
                    "disk and shape rules, no secrets). No cloud calls.",
     "schema": {"type": "object", "required": ["research"], "properties": {"research": OBJ}}},
    {"name": "cloud_check", "read_only": True, "fn": lambda a: benchmarkle("cloud-check", {"file": a.get("research")}, timeout=600),
     "description": "Read-only checks of a research in its cloud: images, VM sizes or instance types, quota, regions or "
                    "zones, disks (Azure, AWS, GCP), or the cluster, host or node (on-prem).",
     "schema": {"type": "object", "required": ["research"], "properties": {"research": OBJ}}},
    {"name": "submit_research", "read_only": False,
     "fn": lambda a: benchmarkle("submit-research", {"file": a.get("research"), "mode": a.get("mode") or "new",
                                                     "path": a.get("path", ""), "branch": a.get("branch", ""),
                                                     "pr_title": a.get("pr_title", ""), "pr_body": a.get("pr_body", ""),
                                                     "validate": a.get("validate", True)}, timeout=600),
     "description": "Open a pull request in benchmarkle with a research file (a branch and a commit, as the person's "
                    "GitHub account), then start a validate-only run on that branch. mode new (default), edit (a file "
                    "that exists: give path) or update (a research/* branch with an open pull request: give branch).",
     "schema": {"type": "object", "required": ["research"], "properties": {
         "research": OBJ, "mode": {"type": "string", "enum": ["new", "edit", "update"]},
         "path": {"type": "string"}, "branch": {"type": "string"},
         "pr_title": {"type": "string"}, "pr_body": {"type": "string"}, "validate": {"type": "boolean"}}}},
    {"name": "list_pull_requests", "read_only": True, "fn": lambda a: benchmarkle("research-prs"),
     "description": "The person's research pull requests (open, or closed in the last 30 days).",
     "schema": {"type": "object", "properties": {}}},
    {"name": "pull_request_status", "read_only": True, "fn": lambda a: benchmarkle("pr-status", {"number": a.get("number")}),
     "description": "Review state of a research pull request: waiting, approved, changes requested or merged.",
     "schema": {"type": "object", "required": ["number"], "properties": {"number": {"type": "integer"}}}},
    {"name": "start_run", "read_only": False, "fn": start_run,
     "description": "Start the Research workflow in the person's environment, for a research file in the repository "
                    "(config) or a whole research that is in no commit (research); give one of the two. A full run "
                    "creates VMs in the cloud or on-prem and costs money and hours; validate_only checks the research "
                    "without creating anything. A run of a whole research skips the maintainer's review that a pull "
                    "request gives: tell the person, with its title, cloud, scenarios and VMs, before a full run. "
                    "Everyone who can read the benchmarkle repository can read the research in the run: no secrets.",
     "schema": {"type": "object", "properties": {
         "config": {"type": "string", "description": "research/<name>.json, as list_research shows it"},
         "research": {**OBJ, "description": "Instead of config: the whole research, in the format of a research file"},
         "validate_only": {"type": "boolean"}, "analyse": {"type": "boolean"}}}},
    {"name": "list_runs", "read_only": True, "fn": lambda a: benchmarkle("runs"),
     "description": "Recent Research runs of the person's environment.",
     "schema": {"type": "object", "properties": {}}},
    {"name": "run_progress", "read_only": True, "fn": lambda a: benchmarkle("run-progress", {"id": a.get("id")}),
     "description": "One run, job by job: status and current step.",
     "schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}},
]
BY_NAME = {t["name"]: t for t in TOOLS}


def tool_list():
    out = []
    for t in TOOLS:
        out.append({"name": t["name"], "description": t["description"], "inputSchema": t["schema"],
                    "annotations": {"readOnlyHint": t["read_only"], "destructiveHint": False,
                                    "openWorldHint": t["name"] in ("cloud_check", "start_run", "submit_research")}})
    return out


def rpc(msg):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                "serverInfo": {"name": "go-euc-appliance", "version": "1"},
                "instructions": "Tools of a GO-EUC appliance: design, check and submit benchmarkle research, and start and "
                                "follow runs. design_research runs the appliance's own Claude agent. Show the person the "
                                "research and ask before submit_research or a full start_run."}, None
    if method == "ping":
        return {}, None
    if method == "tools/list":
        return {"tools": tool_list()}, None
    if method == "tools/call":
        tool = BY_NAME.get(params.get("name"))
        if not tool:
            return None, {"code": -32602, "message": f"Unknown tool {params.get('name')}"}
        args = params.get("arguments") or {}
        try:
            out = tool["fn"](args if isinstance(args, dict) else {})
        except Exception as err:
            out = {"ok": False, "message": f"The tool failed: {err}"}
        failed = isinstance(out, dict) and out.get("ok") is False
        return {"content": [{"type": "text", "text": json.dumps(out, indent=1, ensure_ascii=False)}],
                "isError": failed}, None
    return None, {"code": -32601, "message": f"Unknown method {method}"}


def cmd_http(req):
    if req.get("external"):
        return {"status": 403, "body": {"error": "The appliance's MCP server only answers on its own network."}}
    if req.get("method", "POST") != "POST":
        return {"status": 405, "body": {"error": "POST only."}, "headers": {"Allow": "POST"}}
    if not find_token(req.get("authorization")):
        return {"status": 401, "body": {"error": "Send Authorization: Bearer <token from Setup > Claude on the appliance>."},
                "headers": {"WWW-Authenticate": 'Bearer realm="go-euc-appliance"'}}
    msg = req.get("body")
    if isinstance(msg, list):
        return {"status": 400, "body": {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "No batches."}}}
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"status": 400, "body": {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request."}}}
    if "id" not in msg:
        return {"status": 202, "body": None}  # a notification or a response: nothing to answer
    result, error = rpc(msg)
    body = {"jsonrpc": "2.0", "id": msg["id"]}
    body.update({"error": error} if error else {"result": result})
    return {"status": 200, "body": body}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        data = json.load(sys.stdin) if cmd in ("http", "token-create", "token-revoke") else {}
    except ValueError:
        data = {}
    if cmd == "http":
        out = cmd_http(data if isinstance(data, dict) else {})
    elif cmd == "token-create":
        out = cmd_token_create(data)
    elif cmd == "token-list":
        out = cmd_token_list(data)
    elif cmd == "token-revoke":
        out = cmd_token_revoke(data)
    else:
        print(__doc__)
        return 2
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
