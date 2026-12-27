#!/usr/bin/env python3
"""GO-EUC appliance: Claude Code as the Research Builder's agent, on the person's own Claude (Team) seat. It also
writes the conclusion of benchmarkle's analysis for the self-hosted runner.

    go-euc-claude-agent.py design        stdin {"token", "cloud", "prompt", "docs", "context", "current"}
                                         Claude Code designs a research in a throwaway container; stdout JSON
                                         {"ok", "research", "explanation", "caveats", "usage", "steps"}
    go-euc-claude-agent.py analyse       stdin {"system", "prompt", "schema"}: one answer in that JSON schema, for
                                         benchmarkle's Analysis workflow on this appliance's runner; stdout JSON
                                         {"ok", "output", "usage"}. go-euc-claude-analysis.socket starts it: the
                                         request comes from a job, so the token is read here and never sent back
    go-euc-claude-agent.py check-token   stdin {"token"}: one tiny request, to see that the token works
    go-euc-claude-agent.py progress      JSON: the design that runs now (or ran last), step by step
    go-euc-claude-agent.py version       the Claude Code version on the appliance
    go-euc-claude-agent.py mcp-design    (inside the container) the agent's one tool, check_research, as an MCP
                                         server on stdin/stdout

The token comes from `claude setup-token` on the person's own device (Setup > Claude). It travels on stdin and into
the container through an env file that only root can read and that is removed right after; never on a command line.

The container (the "agent" image of /opt/go-euc-installer/images.json, python 3 slim):
  - runs the unmodified Claude Code (/opt/go-euc/claude/bin/claude, installed by go-euc-install-test-tools.sh with
    Anthropic's installer) as nobody, without capabilities, on a read-only root file system;
  - sees only its work folder (the benchmarkle guides, the context, the research it writes) and, read-only, this file
    and go-euc-benchmarkle.py (for check_research, the builder's own rules). No Docker socket, no credentials.env, no
    GitHub token, no cloud credentials;
  - may only read files and call check_research (--tools Read,Grep,Glob, --permission-mode dontAsk). For an analysis:
    no tools at all, and nothing of the appliance but Claude Code itself.
"""
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

CLAUDE_BIN = "/opt/go-euc/claude/bin/claude"
CONTAINERS_CMD = "/usr/local/bin/go-euc-containers.py"
SELF = "/usr/local/bin/go-euc-claude-agent.py"
BENCHMARKLE = "/usr/local/bin/go-euc-benchmarkle.py"
HELPER = "/usr/local/bin/go-euc-research-claude.py"  # the instructions per cloud, the answer's format
STATE_DIR = "/var/lib/go-euc/claude"
PROGRESS = os.path.join(STATE_DIR, "progress.json")
LOCK = "/run/lock/go-euc-claude.lock"
ANALYSIS_LOCK = "/run/lock/go-euc-claude-analysis.lock"
CREDENTIALS_FILE = "/opt/influx-grafana/credentials.env"
TOKEN_KEY = "SAVED_CLAUDE_CODE_OAUTH_TOKEN"
MAX_REQUEST = 4 * 1024 * 1024  # an analysis: the statistics of one research, normally well below 1 MB
MAX_ARGUMENT = 100_000         # Linux takes at most 128 KB in one argument (the system prompt, the schema)
DEFAULT_IMAGE = "python:3-slim"
MODEL = "claude-opus-5-5"
TIMEOUT = 900
NOBODY = 65534
# Inside the container
WORK = "/work"
MOUNT = "/opt/goeuc"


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


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def load_module(name, path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def image_ref():
    r = subprocess.run([CONTAINERS_CMD, "ref", "agent"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else DEFAULT_IMAGE


def claude_version():
    if not os.access(CLAUDE_BIN, os.X_OK):
        return ""
    r = subprocess.run([CLAUDE_BIN, "--version"], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "DISABLE_AUTOUPDATER": "1"})
    return r.stdout.strip().split(" ")[0] if r.returncode == 0 else ""


def ensure_image(ref):
    if subprocess.run(["docker", "image", "inspect", ref], capture_output=True).returncode == 0:
        return
    r = subprocess.run(["docker", "pull", ref], capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise Fail(f"Could not download the agent's image {ref}: {(r.stderr or r.stdout).strip()[-200:]}")


# ----------------------------------------------------------------------------- the container

def docker_args(name, env_file, work, image):
    mounts = ["-w", "/home/agent"] if work is None else [
        "-v", f"{SELF}:{MOUNT}/agent.py:ro", "-v", f"{BENCHMARKLE}:{MOUNT}/benchmarkle.py:ro", "-v", f"{work}:{WORK}", "-w", WORK]
    return ["docker", "run", "--rm", "-i", "--name", name, "--label", "go-euc.claude-agent=1",
            "--user", f"{NOBODY}:{NOBODY}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,size=256m", "--tmpfs", f"/home/agent:rw,size=256m,uid={NOBODY},gid={NOBODY},mode=0700",
            "--pids-limit", "256", "--memory", "2g", "--cpus", "2",
            "--env-file", env_file, "-e", "HOME=/home/agent", "-e", "DISABLE_AUTOUPDATER=1",
            "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{os.path.dirname(CLAUDE_BIN)}:/opt/claude:ro", *mounts, image]


def token_env(token):
    fd, path = tempfile.mkstemp(prefix="claude-", suffix=".env", dir="/run")
    with os.fdopen(fd, "w") as fh:
        fh.write(f"CLAUDE_CODE_OAUTH_TOKEN={token}\n")
    os.chmod(path, 0o600)
    return path


def explain_failure(text):
    low = text.lower()
    if "401" in low or "invalid" in low and "token" in low or "oauth" in low and ("expired" in low or "revoked" in low):
        return "Claude didn't accept the token: make a new one with `claude setup-token` and save it under Setup > Claude."
    if "rate" in low and "limit" in low or "usage limit" in low or "limit reached" in low:
        return "Your Claude seat's usage limit is reached for now: try again later."
    if "model" in low and ("not available" in low or "not_found" in low or "access" in low):
        return "Your Claude seat can't use this model: ask your Team admin."
    if "enotfound" in low or "econnrefused" in low or "network" in low:
        return "The agent can't reach Claude from the appliance (check the appliance's internet access)."
    return text.strip()[-300:] or "Claude Code stopped without an answer."


def cmd_check_token(data):
    token = str(data.get("token") or "").strip()
    if not token.startswith("sk-ant-oat"):
        raise Fail("That doesn't look like a token from `claude setup-token` (sk-ant-oat...).")
    if not os.access(CLAUDE_BIN, os.X_OK):
        raise Fail("Claude Code isn't installed on the appliance yet: run Maintenance > Run Full Appliance Update.")
    image = image_ref()
    ensure_image(image)
    work = tempfile.mkdtemp(prefix="claude-check-", dir="/tmp")
    os.chown(work, NOBODY, NOBODY)
    env_file = token_env(token)
    try:
        cmd = docker_args(f"goeuc-claude-check-{uuid.uuid4().hex[:8]}", env_file, work, image) + [
            "/opt/claude/claude", "-p", "Reply with the single word OK.", "--output-format", "json",
            "--tools", "", "--model", "haiku", "--no-session-persistence"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Fail("Claude didn't answer within two minutes: try again.")
    finally:
        os.unlink(env_file)
        shutil.rmtree(work, ignore_errors=True)
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Fail(explain_failure(r.stderr or r.stdout))
    if out.get("is_error"):
        raise Fail(explain_failure(str(out.get("result") or r.stderr)))
    return {"ok": True, "version": claude_version()}


# ----------------------------------------------------------------------------- benchmarkle's analysis

def saved_token():
    try:
        with open(CREDENTIALS_FILE, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(TOKEN_KEY + "="):
                    return "".join(shlex.split(line.split("=", 1)[1]))
    except (OSError, ValueError):
        pass
    return ""


def read_analysis_request(stream):
    raw = stream.read(MAX_REQUEST + 1)
    if len(raw) > MAX_REQUEST:
        raise Fail("The analysis request is too large.")
    try:
        req = json.loads(raw)
    except ValueError:
        raise Fail("The analysis request isn't JSON.")
    if not isinstance(req, dict) or not isinstance(req.get("schema"), dict) \
            or not all(isinstance(req.get(k), str) and req[k].strip() for k in ("system", "prompt")):
        raise Fail("An analysis request needs system, prompt and schema.")
    if any(len(t.encode("utf-8")) > MAX_ARGUMENT for t in (req["system"], json.dumps(req["schema"]))):
        raise Fail("The system prompt or the schema of the analysis request is too large.")
    return req


def stopped(*_):
    raise Fail("The analysis was stopped: it took too long (waiting for other analyses included), or the appliance stopped it.")


def cmd_analyse(req):
    token = saved_token()
    if not token:
        raise Fail("The appliance has no Claude token: save one under Setup > Claude.")
    if not os.access(CLAUDE_BIN, os.X_OK):
        raise Fail("Claude Code isn't installed on the appliance yet: run Maintenance > Run Full Appliance Update.")
    image = image_ref()
    ensure_image(image)
    name = f"goeuc-claude-analysis-{uuid.uuid4().hex[:8]}"
    with open(ANALYSIS_LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one at a time; the next one waits (the service's RuntimeMaxSec ends it)
        env_file = token_env(token)
        try:
            cmd = docker_args(name, env_file, None, image) + [
                "/opt/claude/claude", "-p", "--output-format", "json", "--json-schema", json.dumps(req["schema"]),
                "--system-prompt", req["system"], "--model", MODEL, "--fallback-model", "sonnet", "--effort", "high",
                "--tools", "", "--strict-mcp-config", "--permission-mode", "dontAsk", "--no-session-persistence"]
            # The prompt on stdin: the statistics don't fit in an argument
            r = subprocess.run(cmd, input=req["prompt"], capture_output=True, text=True, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Fail("Claude took too long (15 minutes).")
        finally:
            os.unlink(env_file)
            # Still there after a timeout or a stop (--rm removed it otherwise): killing docker run leaves it running
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Fail(explain_failure(r.stderr or r.stdout))
    if out.get("is_error") or out.get("subtype") != "success":
        raise Fail(explain_failure(str(out.get("result") or r.stderr or out.get("subtype"))))
    if not isinstance(out.get("structured_output"), dict):
        raise Fail("Claude's answer wasn't in the requested format.")
    u = out.get("usage") or {}
    return {"ok": True, "output": out["structured_output"],
            "usage": {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0), "model": MODEL, "seat": True,
                      "seconds": round((out.get("duration_ms") or 0) / 1000)}}


# ----------------------------------------------------------------------------- designing a research

def describe(block):
    """A step for the page, from one of the agent's tool calls."""
    name, inp = block.get("name", ""), block.get("input") or {}
    if name == "Read":
        path = str(inp.get("file_path", ""))
        return f"Reading {os.path.relpath(path, WORK) if path.startswith(WORK + '/') else os.path.basename(path)}"
    if name == "Grep":
        return f"Searching the guides for “{str(inp.get('pattern', ''))[:60]}”"
    if name == "Glob":
        return "Looking through the guides"
    if name.endswith("check_research"):
        return "Checking the design with the builder's rules"
    return f"Using {name}"


def progress(state, **kw):
    state.update(kw)
    write_json(PROGRESS, state)


def agent_prompt(req, helper):
    cloud = req.get("cloud") or "azure"
    instructions = helper.INSTRUCTIONS.get(cloud, helper.INSTRUCTIONS["azure"])
    names = "\n".join(f"- {p}" for p in (req.get("docs") or {}))
    system = (instructions + "\n\nYou work in a folder with these files (read them with Read, Grep and Glob):\n" + names +
              "\n- context.json: the cloud, the regions or hosts the person has, their account and the research ids "
              "already used\n\nBefore you answer, call the check_research tool with your research file and fix every "
              "problem it reports, until it says the file passes (or explain in the caveats what you could not fix). "
              "You cannot run commands, change files or use the web: only read the guides and check your design.")
    return system, helper.user_message(req)


def run_design(req, token):
    helper = load_module("goeuc_research_claude", HELPER)
    image = image_ref()
    ensure_image(image)
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    state = {"id": run_id, "running": True, "started": now(), "finished": "", "cloud": req.get("cloud") or "azure",
             "steps": [{"at": now(), "text": "Starting Claude Code"}], "succeeded": None, "message": ""}
    progress(state)
    work = tempfile.mkdtemp(prefix="claude-design-", dir="/tmp")
    env_file = token_env(token)
    try:
        for path, text in (req.get("docs") or {}).items():
            dest = os.path.normpath(os.path.join(work, path))
            if not dest.startswith(work + "/"):
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write(text or "")
        schema_file = next((p for p in (req.get("docs") or {}) if p.endswith(".schema.json")), "")
        with open(os.path.join(work, "context.json"), "w", encoding="utf-8") as fh:
            json.dump({**(req.get("context") or {}), "schema": schema_file}, fh, indent=2)
        with open(os.path.join(work, ".mcp.json"), "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": {"goeuc": {"type": "stdio", "command": "python3",
                                                 "args": ["-I", f"{MOUNT}/agent.py", "mcp-design"]}}}, fh)
        for root, dirs, files in os.walk(work):
            for n in dirs + files:
                os.chown(os.path.join(root, n), NOBODY, NOBODY)
        os.chown(work, NOBODY, NOBODY)
        system, user = agent_prompt(req, helper)
        cmd = docker_args(f"goeuc-claude-{run_id}", env_file, work, image) + [
            "/opt/claude/claude", "-p", user, "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(helper.OUTPUT_SCHEMA), "--append-system-prompt", system,
            "--model", MODEL, "--fallback-model", "sonnet", "--effort", "high",
            "--tools", "Read,Grep,Glob", "--allowedTools", "Read", "Grep", "Glob", "mcp__goeuc__check_research",
            "--permission-mode", "dontAsk", "--mcp-config", f"{WORK}/.mcp.json", "--strict-mcp-config",
            "--no-session-persistence"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            subprocess.run(["docker", "kill", f"goeuc-claude-{run_id}"], capture_output=True)

        timer = threading.Timer(TIMEOUT, stop)
        timer.start()
        result = None
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "assistant":
                for block in (ev.get("message") or {}).get("content") or []:
                    if block.get("type") == "tool_use":
                        state["steps"].append({"at": now(), "text": describe(block)})
                        progress(state)
            elif ev.get("type") == "result":
                result = ev
        proc.wait(timeout=60)
        timer.cancel()
        err = proc.stderr.read()
        if timed_out.is_set():
            raise Fail("Claude took too long (15 minutes): try again, or ask for a smaller research.")
        if not result:
            raise Fail(explain_failure(err))
        if result.get("is_error") or result.get("subtype") != "success":
            raise Fail(explain_failure(str(result.get("result") or err or result.get("subtype"))))
        answer = result.get("structured_output")
        if not isinstance(answer, dict):
            try:
                answer = json.loads(result.get("result") or "")
            except ValueError:
                raise Fail("Claude's answer wasn't a readable research file: try again.")
        try:
            research = json.loads(answer["research_json"])
        except (ValueError, KeyError, TypeError):
            raise Fail("Claude's answer wasn't a readable research file: try again.")
        u = result.get("usage") or {}
        usage = {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                 "cache_read": u.get("cache_read_input_tokens", 0), "cache_write": u.get("cache_creation_input_tokens", 0),
                 "model": MODEL, "seat": True, "turns": result.get("num_turns", 0),
                 "seconds": round((result.get("duration_ms") or 0) / 1000)}
        progress(state, running=False, finished=now(), succeeded=True, message="Claude designed the research.")
        return {"ok": True, "research": research, "explanation": answer.get("explanation", ""),
                "caveats": answer.get("caveats") or [], "usage": usage, "steps": state["steps"]}
    except Fail as err:
        progress(state, running=False, finished=now(), succeeded=False, message=str(err))
        raise
    finally:
        os.unlink(env_file)
        shutil.rmtree(work, ignore_errors=True)


def cmd_design(data):
    token = str(data.pop("token", "") or "").strip()
    if not token:
        raise Fail("Save a Claude token first (Setup > Claude).")
    if not os.access(CLAUDE_BIN, os.X_OK):
        raise Fail("Claude Code isn't installed on the appliance yet: run Maintenance > Run Full Appliance Update.")
    fh = open(LOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Fail("Claude is already designing a research on this appliance: wait for it to finish.")
    try:
        return run_design(data, token)
    finally:
        fh.close()


def cmd_progress():
    state = read_json(PROGRESS, {}) or {}
    if state.get("running"):
        r = subprocess.run(["docker", "ps", "-q", "--filter", f"name=goeuc-claude-{state.get('id')}"], capture_output=True, text=True)
        if not r.stdout.strip() and time.time() - os.path.getmtime(PROGRESS) > 30:
            state["running"] = False  # the runner was stopped (webfiles restarted)
    state.pop("ok", None)  # a progress file of an earlier version
    return {**state, "ok": True}


# ----------------------------------------------------------------------------- the agent's tool (inside the container)

CHECK_TOOL = {
    "name": "check_research",
    "description": "Check a research file with the GO-EUC Research Builder's own rules: the cloud's JSON schema, then the "
                   "rules across merged settings (scenario names, baseline, vm_count and max_failed_vms, disk and shape "
                   "rules, unused research id, no secrets). Returns the problems, or that the file passes.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["research_json"],
                    "properties": {"research_json": {"type": "string", "description": "The complete research file as JSON text."}}},
}


def check_research(text):
    bm = load_module("goeuc_benchmarkle", f"{MOUNT}/benchmarkle.py")
    ctx = read_json(os.path.join(WORK, "context.json"), {}) or {}
    try:
        cfg = json.loads(text)
    except ValueError as err:
        return [f"not valid JSON: {err}"]
    schema = read_json(os.path.join(WORK, ctx.get("schema") or ""), None) if ctx.get("schema") else None
    problems = bm.blocking_problems(cfg, schema)
    cloud = ctx.get("cloud") or "azure"
    if bm.cloud_of(cfg) != cloud:
        problems.append(f"research.cloud must be {cloud if cloud != 'azure' else 'azure (or left out)'}")
    rid = (cfg.get("research") or {}).get("id") if isinstance(cfg, dict) else None
    if rid and rid in (ctx.get("existing_ids") or []):
        problems.append(f"research.id {rid} is already used")
    return problems


def cmd_mcp_design():
    """A minimal MCP server on stdin/stdout (newline-delimited JSON-RPC) with one tool."""
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            continue  # a notification
        if method == "initialize":
            res = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                   "capabilities": {"tools": {}}, "serverInfo": {"name": "goeuc-research-check", "version": "1"}}
        elif method == "tools/list":
            res = {"tools": [CHECK_TOOL]}
        elif method == "tools/call" and (msg.get("params") or {}).get("name") == "check_research":
            try:
                problems = check_research(str(((msg["params"].get("arguments")) or {}).get("research_json", "")))
            except Exception as err:  # the tool must answer, whatever happens
                problems = [f"the check itself failed: {err}"]
            text = ("The research file passes the builder's checks." if not problems else
                    "Problems to fix:\n" + "\n".join(f"- {p}" for p in problems))
            res = {"content": [{"type": "text", "text": text}], "isError": False}
        elif method == "ping":
            res = {}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}), flush=True)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "mcp-design":
        cmd_mcp_design()
        return 0
    try:
        if cmd == "design":
            out = cmd_design(json.load(sys.stdin))
        elif cmd == "analyse":
            # systemd's stop (RuntimeMaxSec) as an exception: the token's file and the container are cleaned up, and
            # the job gets an answer
            signal.signal(signal.SIGTERM, stopped)
            try:
                out = cmd_analyse(read_analysis_request(sys.stdin.buffer))
            except (OSError, subprocess.SubprocessError) as err:
                print(f"analysis failed: {err}", file=sys.stderr)  # the journal; the job needs no details
                raise Fail("The analysis failed on the appliance: see its journal (go-euc-claude-analysis@).")
        elif cmd == "check-token":
            out = cmd_check_token(json.load(sys.stdin))
        elif cmd == "progress":
            out = cmd_progress()
        elif cmd == "version":
            out = {"ok": True, "version": claude_version(), "installed": os.access(CLAUDE_BIN, os.X_OK)}
        else:
            print(__doc__)
            return 2
    except Fail as err:
        out = {"ok": False, "message": str(err)}
    except subprocess.TimeoutExpired:
        out = {"ok": False, "message": "Claude Code didn't answer in time."}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
