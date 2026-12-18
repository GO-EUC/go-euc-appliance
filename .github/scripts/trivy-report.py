#!/usr/bin/env python3
"""Reads a Trivy JSON report, writes a Markdown summary (for $GITHUB_STEP_SUMMARY) and decides pass or fail.

    trivy-report.py repo  <report.json>                 the repository (dependencies, Dockerfile/Terraform, secrets)
    trivy-report.py image <report.json> <ref> <source> [<line>]
                                                        one container image the appliance runs; <line>: the line it
                                                        follows (appliance/images.json), when it follows one

Fails on (exit code 1):
  repo:  a HIGH or CRITICAL vulnerability that has a fix, any secret, a HIGH or CRITICAL misconfiguration
         (accepted ones are listed, with the reason, in .trivyignore.yaml)
  image: a CRITICAL vulnerability that has a fix, or a base OS that is end of life; unless the image is in
         .github/trivy-accepted-images.txt and the date there hasn't passed (then: a warning).
         An image that follows a line (influxdb:2-alpine, nginx:alpine, ...) only warns on a critical with a fix: the
         fix comes with upstream's next image, which the appliance's container update picks up; there is no pin here to
         move. An end-of-life base OS still fails: then the line itself has to move.
Findings without a fix are reported, never failed on: there is nothing to update to yet.
"""
import json
import os
import sys
from datetime import date

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ACCEPTED = os.path.join(ROOT, ".github", "trivy-accepted-images.txt")
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
LIST_MAX = 25


def accepted(ref):
    """(until, reason) when the image is accepted for now, else None."""
    try:
        lines = open(ACCEPTED, encoding="utf-8").read().splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split(None, 2)
        if not parts or parts[0].startswith("#") or len(parts) < 2:
            continue
        if parts[0] == ref:
            try:
                until = date.fromisoformat(parts[1])
            except ValueError:
                continue
            return (until, parts[2] if len(parts) > 2 else "") if date.today() <= until else None
    return None


def vulns(report):
    seen, out = set(), []
    for res in report.get("Results") or []:
        for v in res.get("Vulnerabilities") or []:
            key = (v.get("VulnerabilityID"), v.get("PkgName"), v.get("InstalledVersion"))
            if key not in seen:
                seen.add(key)
                out.append((res.get("Target", ""), v))
    return out


def counts(items):
    c = {s: [0, 0] for s in SEVERITIES}
    for _, v in items:
        s = v.get("Severity", "UNKNOWN")
        s = s if s in c else "UNKNOWN"
        c[s][0] += 1
        c[s][1] += 1 if v.get("FixedVersion") else 0
    return c


def fmt(c):
    return f"{c[0]} ({c[1]} with a fix)" if c[0] else "0"


def vuln_lines(items, severities):
    rows = [(t, v) for t, v in items if v.get("Severity") in severities and v.get("FixedVersion")]
    rows.sort(key=lambda tv: (tv[1].get("Severity") != "CRITICAL", tv[1].get("VulnerabilityID", "")))
    out = [f"- **{v.get('Severity')}** [{v.get('VulnerabilityID')}]({v.get('PrimaryURL', '')}) `{v.get('PkgName')}` "
           f"{v.get('InstalledVersion')} → {v.get('FixedVersion')} ({t})" for t, v in rows[:LIST_MAX]]
    if len(rows) > LIST_MAX:
        out.append(f"- and {len(rows) - LIST_MAX} more")
    return out


def annotate(level, text):
    print(f"::{level}::{text}")


def write_summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    print(text)


def repo(report):
    items = vulns(report)
    c = counts(items)
    misconf = [(r.get("Target", ""), m) for r in report.get("Results") or [] for m in r.get("Misconfigurations") or []
               if m.get("Status") == "FAIL" and m.get("Severity") in ("CRITICAL", "HIGH")]
    secrets = [(r.get("Target", ""), s) for r in report.get("Results") or [] for s in r.get("Secrets") or []]
    bad_vulns = c["CRITICAL"][1] + c["HIGH"][1]
    lines = ["## Trivy: repository", "",
             "| | Critical | High | Medium | Low |", "|---|---|---|---|---|",
             f"| Dependencies | {fmt(c['CRITICAL'])} | {fmt(c['HIGH'])} | {fmt(c['MEDIUM'])} | {fmt(c['LOW'])} |", "",
             f"Misconfigurations (high or critical): **{len(misconf)}** · Secrets: **{len(secrets)}**", ""]
    lines += vuln_lines(items, ("CRITICAL", "HIGH"))
    for t, m in misconf:
        lines.append(f"- **{m.get('Severity')}** {m.get('ID')} {m.get('Title')} ({t}): {m.get('Message', '')}")
        annotate("error", f"{t}: {m.get('ID')} {m.get('Title')}")
    for t, s in secrets:
        lines.append(f"- **SECRET** {s.get('RuleID')} in {t}, line {s.get('StartLine')}")
        annotate("error", f"{t}: a secret ({s.get('RuleID')}) on line {s.get('StartLine')}")
    failed = bool(bad_vulns or misconf or secrets)
    lines += ["", "**Result: fails** (fix the findings above, or accept one in `.trivyignore.yaml` with the reason)."
              if failed else "**Result: passes.**"]
    write_summary(lines)
    return 1 if failed else 0


def image(report, ref, source, line=""):
    items = vulns(report)
    c = counts(items)
    meta = report.get("Metadata") or {}
    os_info = meta.get("OS") or {}
    os_name = " ".join(x for x in (os_info.get("Family", ""), os_info.get("Name", "")) if x) or "none"
    eol = bool(os_info.get("EOSL"))
    shown = ref or "benchmarkle runner (built from appliance/runner/Dockerfile)"
    where = f"Follows *{line}* (`{source}`)" if line else f"Pinned in `{source}`"
    lines = [f"## Trivy: `{shown}`", "", f"{where} · base OS: {os_name}{' (**end of life**)' if eol else ''}", "",
             "| Critical | High | Medium | Low |", "|---|---|---|---|",
             f"| {fmt(c['CRITICAL'])} | {fmt(c['HIGH'])} | {fmt(c['MEDIUM'])} | {fmt(c['LOW'])} |", ""]
    lines += vuln_lines(items, ("CRITICAL",))
    problems, upstream = [], []
    if c["CRITICAL"][1]:
        (upstream if line else problems).append(f"{c['CRITICAL'][1]} critical vulnerabilities with a fix")
    if eol:
        problems.append(f"its base OS ({os_name}) is end of life")
    ok_for_now = accepted(ref) if problems else None
    if upstream and not problems:
        lines += ["", f"**Result: passes, with a warning**: {'; '.join(upstream)}. The fixes come with the next image of "
                      f"*{line}*; the appliance's container update picks it up."]
        annotate("warning", f"{shown}: {'; '.join(upstream)}, waiting for upstream's next image")
    elif not problems:
        lines += ["", "**Result: passes.**"]
    elif ok_for_now:
        until, reason = ok_for_now
        lines += ["", f"**Result: accepted until {until}** ({reason}): {'; '.join(problems + upstream)}."]
        annotate("warning", f"{shown}: {'; '.join(problems + upstream)}. Accepted until {until}: {reason}")
    else:
        lines += ["", f"**Result: fails**: {'; '.join(problems + upstream)}. Move the "
                      f"{'line' if line else 'pin'} in `{source}` to a newer version "
                      "(or, for a planned fix, list the image in `.github/trivy-accepted-images.txt` with a date)."]
        annotate("error", f"{shown}: {'; '.join(problems + upstream)}")
    write_summary(lines)
    return 1 if problems and not ok_for_now else 0


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("repo", "image"):
        print(__doc__, file=sys.stderr)
        return 2
    report = json.load(open(sys.argv[2], encoding="utf-8"))
    if sys.argv[1] == "repo":
        return repo(report)
    return image(report, *(sys.argv[3:6] + [""] * (3 - len(sys.argv[3:6]))))


if __name__ == "__main__":
    sys.exit(main())
