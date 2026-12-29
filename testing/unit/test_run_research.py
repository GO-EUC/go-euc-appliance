#!/usr/bin/env python3
"""Starting a research from the appliance (go-euc-benchmarkle.py run-research, submit-research and the MCP tool), with a
fake GitHub: nothing leaves this computer and nothing is started.

    python3 -m unittest discover -s testing/unit
"""
import copy
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.dont_write_bytecode = True
MAINTENANCE = os.path.join(os.path.dirname(__file__), "..", "..", "appliance", "maintenance")


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(MAINTENANCE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bm = load("bm", "go-euc-benchmarkle.py")
mcp = load("mcp", "go-euc-mcp.py")

SLUG = "jane-doe"
SCHEMA = {"type": "object", "required": ["research", "scenarios"], "properties": {
    "research": {"type": "object", "required": ["id", "title"], "properties": {
        "id": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"}, "cloud": {"type": "string"}}},
    "scenarios": {"type": "array", "minItems": 1, "items": {"type": "object", "required": ["name"]}}}}
OLD_WORKFLOW = """on:
  workflow_dispatch:
    inputs:
      config:
        required: true
jobs:
  plan:
    # self-hosted only for on-prem
    runs-on: ubuntu-latest
  run:
    runs-on: [self-hosted, "benchmarkle"]
"""
NEW_WORKFLOW = """on:
  workflow_dispatch:
    inputs:
      config:
        required: false
      config_json:
        required: false
jobs:
  plan:
    runs-on: [self-hosted, "benchmarkle-${{ inputs.environment }}"]
"""


def research(cloud=None, **extra):
    r = {"id": "disk-test", "title": "Diskvergelijking é", **extra}
    if cloud:
        r["cloud"] = cloud
    return {"research": r, "scenarios": [{"name": "a", "vm_count": 5}, {"name": "b", "vm_count": 5}]}


def stamp(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    """The GitHub calls of go-euc-benchmarkle.py. details: GitHub returns the run's id with the dispatch."""

    def __init__(self):
        self.workflow, self.details, self.refuse = NEW_WORKFLOW, True, None
        self.files = {"research/x.json": research()}
        self.runs, self.dispatched, self.appear, self.list_fails = [], [], [], False

    def run(self, run_id, title, age=0):
        return {"id": run_id, "display_title": title, "status": "queued", "conclusion": None, "created_at": stamp(-age),
                "html_url": f"https://github.example/runs/{run_id}"}

    def __call__(self, method, path, token, body=None, raw=False):
        path = path.split("/repos/GO-EUC/benchmarkle", 1)[1]
        if method == "POST" and path.endswith("/dispatches"):
            self.dispatched.append(body)
            if self.refuse:
                return self.refuse
            title = "pasted JSON" if "config_json" in body["inputs"] else body["inputs"]["config"]
            new = self.run(900, f"Research {title} ({SLUG}) run id 900")
            self.runs[:0] = self.appear + [new]
            return (200, {"workflow_run_id": 900, "html_url": new["html_url"]}) if self.details else (204, b"")
        if "/actions/workflows/" in path:
            return (500, {}) if self.list_fails else (200, {"workflow_runs": list(self.runs)})
        m = re.match(r"/actions/runs/(\d+)$", path)
        if m:
            found = [r for r in self.runs if r["id"] == int(m.group(1))]
            return (200, found[0]) if found else (404, {})
        if path.startswith("/contents/.github/workflows/"):
            return (200, self.workflow.encode()) if self.workflow else (404, {})
        if re.match(r"/contents/research/config\.\w+\.schema\.json", path):
            return 200, SCHEMA
        if path.startswith("/contents/research?"):
            return 200, [{"path": p} for p in self.files]
        m = re.match(r"/contents/(research/[^?]+)", path)
        if m and m.group(1) in self.files:
            return 200, copy.deepcopy(self.files[m.group(1)])
        return 404, {}


class Case(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.missing = bm.all_missing()
        for k in ("environment", *bm.CLOUD_VARS):
            self.missing[k] = []
        self.runner = {"registered": True, "matches_environment": True, "name": "go-euc-jane-doe", "github": {"status": "online"}}
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        for name, value in {
                "github": self.gh, "STATE_DIR": state.name,
                "settings": lambda: {"BENCHMARKLE_REPO": "GO-EUC/benchmarkle", "BENCHMARKLE_REF": "main", "GITHUB_TOKEN": "t",
                                     "BENCHMARKLE_ENV": SLUG},
                "environment_missing": lambda *a: self.missing, "runner_status": lambda s: self.runner,
                "need_available": lambda *a: None}.items():
            p = mock.patch.object(bm, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(bm.time, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def refused(self, data, *words):
        """The run is refused before anything is started, with these words in the message."""
        with self.assertRaises(bm.Fail) as cm:
            bm.cmd_run_research(data)
        for w in words:
            self.assertIn(w, str(cm.exception))
        self.assertEqual(self.gh.dispatched, [])
        return str(cm.exception)

    def inputs(self):
        self.assertEqual(len(self.gh.dispatched), 1)
        return self.gh.dispatched[0]["inputs"]


class WhatToRun(Case):
    def test_file_only(self):
        out = bm.cmd_run_research({"config": "research/x.json", "validate_only": True, "analyse": False})
        self.assertEqual(self.inputs(), {"environment": SLUG, "config": "research/x.json", "validate_only": "true", "analyse": "false"})
        self.assertEqual(out["run"]["id"], 900)

    def test_file_on_an_old_benchmarkle(self):
        self.gh.workflow = OLD_WORKFLOW
        self.runner = {"registered": False, "matches_environment": False, "name": "", "github": None}
        out = bm.cmd_run_research({"config": "research/x.json"})
        self.assertEqual(self.inputs()["validate_only"], "false")
        self.assertEqual(out["run"]["id"], 900)

    def test_json_only(self):
        cfg = research()
        out = bm.cmd_run_research({"file": cfg})
        sent = self.inputs()
        self.assertNotIn("config", sent)
        self.assertEqual(json.loads(sent["config_json"]), cfg)
        self.assertIn('"title":"Diskvergelijking é"', sent["config_json"])  # compact, not escaped
        self.assertEqual((sent["validate_only"], sent["analyse"]), ("false", "true"))
        self.assertIn("pasted JSON", out["run"]["title"])

    def test_both(self):
        self.refused({"config": "research/x.json", "file": research()}, "not both")

    def test_neither(self):
        for data in ({}, {"config": ""}, {"config": "", "file": None}):
            self.refused(data, "Pick a research file")

    def test_unknown_file(self):
        self.refused({"config": "research/nope.json"}, "isn't in the repository")

    def test_json_that_is_no_research(self):
        self.refused({"file": "{not json"}, "must be a JSON object")
        self.refused({"file": [research()]}, "must be a JSON object")
        self.refused({"file": {}}, "isn't ready")
        self.refused({"file": {"research": "x", "scenarios": "y"}}, "isn't ready")
        self.refused({"file": {"research": {"id": "a", "title": "b"}, "scenarios": ["a", 3]}}, "isn't ready")
        one = research()
        del one["scenarios"][1]
        self.refused({"file": one}, "at least 2 scenarios")
        self.refused({"file": research("mars")}, "research.cloud must be")
        self.refused({"file": research(description=float("nan"))}, "isn't")

    def test_json_with_a_secret(self):
        fake = "ghp_" + "a" * 30
        self.assertNotIn(fake, self.refused({"file": research(description=fake)}, "secret"))

    def test_too_large(self):
        self.refused({"file": research(description="x" * 65500)}, "too large", "65,535", "pull request")

    def test_size_counts_all_inputs(self):
        empty = {"environment": SLUG, "validate_only": "true", "analyse": "true",
                 "config_json": json.dumps(research(description=""), separators=(",", ":"), ensure_ascii=False)}
        room = bm.MAX_INPUT_CHARS - sum(len(k) + len(v) for k, v in empty.items())
        self.refused({"file": research(description="x" * (room + 1)), "validate_only": True}, "too large")
        bm.cmd_run_research({"file": research(description="x" * room), "validate_only": True})
        self.assertEqual(sum(len(k) + len(v) for k, v in self.inputs().items()), 65535)


class GitHubRefuses(Case):
    def fails(self, data, *words):
        with self.assertRaises(bm.Fail) as cm:
            bm.cmd_run_research(data)
        for w in words:
            self.assertIn(w, str(cm.exception))

    def test_unexpected_inputs(self):
        self.gh.refuse = (422, {"message": 'Unexpected inputs provided: ["config_json"]'})
        self.fails({"file": research()}, "BENCHMARKLE_REF", "can't run a research without a file", "pull request")

    def test_required_config(self):  # an old ref can also complain about the input that was left out
        self.gh.refuse = (422, {"message": "Required input 'config' not provided"})
        self.fails({"file": research()}, "BENCHMARKLE_REF")

    def test_another_422(self):
        self.gh.refuse = (422, {"message": "No ref found for: main"})
        self.fails({"file": research()}, "(422)", "No ref found")
        self.fails({"config": "research/x.json"}, "(422)", "No ref found")


class WhichRun(Case):
    """Every pasted run has the same title, so only the id tells them apart."""

    def older(self):
        return self.gh.run(800, f"Research pasted JSON ({SLUG}) run id 800", age=2)  # seconds: within the clock tolerance

    def test_id_from_github(self):
        self.gh.runs = [self.older()]
        self.assertEqual(bm.cmd_run_research({"file": research()})["run"]["id"], 900)

    def test_id_from_github_while_the_run_cant_be_read(self):
        self.gh.runs = [self.older()]
        real = self.gh.__call__
        with mock.patch.object(bm, "github", lambda m, p, *a, **k: (404, {}) if "/actions/runs/" in p else real(m, p, *a, **k)):
            run = bm.cmd_run_research({"file": research()})["run"]
        self.assertEqual((run["id"], run["url"]), (900, "https://github.example/runs/900"))

    def test_search_skips_the_older_run(self):
        self.gh.details = False
        self.gh.runs = [self.older()]
        self.gh.appear = [self.gh.run(901, "Research pasted JSON (someone-else) run id 901"),
                          self.gh.run(902, f"Research research/x.json ({SLUG}) run id 902")]
        self.assertEqual(bm.cmd_run_research({"file": research()})["run"]["id"], 900)

    def test_search_finds_nothing(self):
        self.gh.details = False
        self.gh.runs = [self.older()]
        real = self.gh.__call__

        def hidden(method, path, *a, **k):
            code, body = real(method, path, *a, **k)
            if method == "POST":
                self.gh.runs = [self.older()]
            return code, body
        with mock.patch.object(bm, "github", hidden):
            out = bm.cmd_run_research({"file": research()})
        self.assertTrue(out["ok"])
        self.assertNotIn("run", out)

    def test_started_although_the_list_fails(self):  # "failed" would make the person start it again
        self.gh.details, self.gh.list_fails = False, True
        out = bm.cmd_run_research({"file": research()})
        self.assertTrue(out["ok"])
        self.assertNotIn("run", out)

    def test_search_for_a_repository_file(self):
        self.gh.details = False
        self.gh.runs = [self.gh.run(700, f"Research research/x.json ({SLUG}) run id 700", age=2), self.older()]
        self.assertEqual(bm.cmd_run_research({"config": "research/x.json"})["run"]["id"], 900)


class BeforeARun(Case):
    BOTH = ({"config": "research/x.json"}, {"file": research()})

    def test_environment_settings(self):
        self.missing["environment"] = ["INFLUX_URL"]
        for data in self.BOTH:
            self.refused(data, "INFLUX_URL")
        for data in self.BOTH:
            bm.cmd_run_research({**data, "validate_only": True})
        self.assertEqual(len(self.gh.dispatched), 2)

    def test_cloud_comes_from_the_json(self):
        self.missing["aws"] = ["AWS_REGION"]
        self.refused({"file": research("aws")}, "AWS_REGION", "Cloud Providers > AWS")
        bm.cmd_run_research({"file": research()})

    def test_every_job_on_the_runner(self):
        for runner, word in (({"registered": False, "matches_environment": False, "name": "", "github": None}, "start it for"),
                             ({**self.runner, "github": {"status": "offline"}}, "offline")):
            self.runner = runner
            for data in self.BOTH:
                for validate_only in (True, False):
                    text = self.refused({**data, "validate_only": validate_only}, word, "Validate only needs it too")
                    self.assertNotIn("works without it", text)

    def test_only_on_prem_on_the_runner(self):  # benchmarkle before that change
        self.gh.workflow = OLD_WORKFLOW
        self.gh.files["research/n.json"] = research("nutanix")
        self.runner = {**self.runner, "github": {"status": "offline"}}
        self.refused({"config": "research/n.json"}, "offline", "Validate only works without it")
        bm.cmd_run_research({"config": "research/n.json", "validate_only": True})
        bm.cmd_run_research({"config": "research/x.json"})
        self.assertEqual(len(self.gh.dispatched), 2)

    def test_workflow_features(self):
        s = bm.settings()
        self.assertEqual(bm.workflow_features(s, "t", "main"), {"config_json": True, "self_hosted": True})
        self.gh.workflow = NEW_WORKFLOW.replace("\n", "\r\n")
        self.assertEqual(bm.workflow_features(s, "t", "main"), {"config_json": True, "self_hosted": True})
        self.gh.workflow = OLD_WORKFLOW
        self.assertEqual(bm.workflow_features(s, "t", "main"), {"config_json": False, "self_hosted": False})
        self.gh.workflow = None
        self.assertEqual(bm.workflow_features(s, "t", "main"), {"config_json": None, "self_hosted": None})


class CheckAndMcp(Case):
    def test_check_research_summary(self):
        out = bm.cmd_check_research({"file": research("aws")})
        self.assertTrue(out["passes"])
        self.assertEqual({k: out["summary"][k] for k in ("title", "cloud", "scenarios", "vms")},
                         {"title": "Diskvergelijking é", "cloud": "aws", "scenarios": 2, "vms": 10})
        self.assertFalse(bm.cmd_check_research({"file": {"scenarios": [1]}})["passes"])

    def test_mcp_start_run(self):
        sent = []
        with mock.patch.object(mcp, "benchmarkle", lambda c, p=None, **k: sent.append((c, p)) or {"ok": True}):
            for args in ({"config": "research/x.json", "validate_only": True}, {"research": research()}, {}):
                mcp.rpc({"id": 1, "method": "tools/call", "params": {"name": "start_run", "arguments": args}})
        self.assertEqual([c for c, _ in sent], ["run-research"] * 3)
        self.assertEqual(sent[0][1], {"config": "research/x.json", "validate_only": True, "analyse": True})
        self.assertEqual(sent[1][1], {"file": research(), "validate_only": False, "analyse": True})
        self.assertEqual(sent[2][1], {"validate_only": False, "analyse": True})
        tool = next(t for t in mcp.tool_list() if t["name"] == "start_run")
        self.assertFalse(tool["annotations"]["readOnlyHint"])  # so the person's client asks before it starts a run


if __name__ == "__main__":
    unittest.main()
