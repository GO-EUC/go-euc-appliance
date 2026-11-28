#!/opt/go-euc/python/bin/python3
"""Research Builder: ask Claude to design (or repair) a GO-EUC/benchmarkle research file.

Called by go-euc-benchmarkle (command "claude-research") with JSON on stdin; the Anthropic API key comes in the
environment (ANTHROPIC_API_KEY), never on the command line. Runs in the appliance's own Python environment
(/opt/go-euc/python, created by go-euc-install-test-tools.sh), which has the Anthropic SDK.

stdin:  {"mode": "design" | "repair", "prompt": str, "docs": {name: text}, "context": {...},
         "current": research-dict-or-null, "problems": [str]}
stdout: {"ok": true, "research": {...}, "explanation": str, "caveats": [str], "usage": {...}}
        or {"ok": false, "message": str}
"""

import json
import sys

import anthropic

MODEL = "claude-opus-5-5"

# The answer: the research file as a JSON string (validated by the caller against benchmarkle's schema and the
# builder's rules), plus what Claude wants the person to know.
OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["research_json", "explanation", "caveats"],
    "properties": {
        "research_json": {"type": "string", "description": "The complete research file as JSON text."},
        "explanation": {"type": "string", "description": "How the design answers the question: baseline, what varies and why, sample size."},
        "caveats": {"type": "array", "items": {"type": "string"},
                    "description": "Limits, risks or things to check (from framework-limits.md and the catalogue)."},
    },
}

INSTRUCTIONS = """You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs in Azure \
with OBUX. A person describes what they want to test; you write one research file for it.

Follow the documents below exactly: "Designing a research" is the method, the "Test scenario catalogue" has a \
worked example for every test type, "Framework limits" says what the framework cannot do, and the schema is \
enforced. In particular:
- One question with one variable where possible; put the question in research.description.
- Pin every setting in "defaults" explicitly (location, vm_count, vm_size, image_publisher, image_offer, image_sku, \
image_version, os_disk_type, os_disk_size_gb, os_disk_caching, os_disk_placement, obux.timeout_minutes). Scenarios \
contain only "name" plus what differs. The first scenario is the baseline.
- Scenario names describe the difference (slug, max 24 characters, unique); research.id is a new slug (max 40) \
that is not one of the existing ids given to you.
- At least 2 scenarios. vm_count 10 unless the person asks otherwise; execution.max_failed_vms well below the \
smallest vm_count; max_attempts x (OBUX timeout + about 50 minutes of setup) under 300 minutes.
- Use only settings the schema allows. If the person asks for something the framework can't do (see Framework \
limits and "Not possible yet"), design the closest valid research and say so in the caveats.
- Use "influx": {"url": "https://influx.example.com", "org": "GO"} (the person's environment replaces it at run \
time) and leave out obux.email.
- Prefer image SKUs, VM sizes and regions that the documents show working; mention any you are unsure exist.

Answer with the research file as JSON text in research_json, a short explanation, and the caveats."""


def system_blocks(docs):
    """The stable part of every request (instructions + documents), cached so follow-up requests reuse it."""
    parts = [INSTRUCTIONS]
    for name in ("designing-a-research.md", "test-scenario-catalogue.md", "framework-limits.md", "config.schema.json"):
        if docs.get(name):
            parts.append(f'<document name="{name}">\n{docs[name]}\n</document>')
    return [{"type": "text", "text": "\n\n".join(parts), "cache_control": {"type": "ephemeral"}}]


def user_message(req):
    ctx = req.get("context") or {}
    lines = []
    if req.get("mode") == "repair":
        lines += ["This research file failed validation. Return a corrected version that keeps the intent.",
                  "", "Problems:", *[f"- {p}" for p in req.get("problems") or []], "",
                  "Research file:", json.dumps(req.get("current"), indent=2), ""]
        if req.get("prompt"):
            lines += ["The person originally asked:", req["prompt"]]
    else:
        lines += ["What the person wants to test:", req.get("prompt", ""), ""]
        if req.get("current"):
            lines += ["Start from their current draft and change it as asked:", json.dumps(req["current"], indent=2), ""]
    lines += ["", f"Existing research ids (don't reuse): {', '.join(ctx.get('existing_ids') or []) or 'none'}"]
    if ctx.get("locations"):
        lines.append(f"Azure regions available to them: {', '.join(ctx['locations'])}")
    if ctx.get("azure_subscription"):
        lines.append(f"Their Azure subscription: {ctx['azure_subscription']}")
    return "\n".join(lines)


def main():
    req = json.load(sys.stdin)
    client = anthropic.Anthropic(timeout=280.0, max_retries=2)  # key from ANTHROPIC_API_KEY
    try:
        with client.beta.messages.stream(
            model=MODEL,
            max_tokens=32000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # a declined request is re-run on Anthropic's recommended fallback model
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
            system=system_blocks(req.get("docs") or {}),
            messages=[{"role": "user", "content": user_message(req)}],
        ) as stream:
            message = stream.get_final_message()
    except anthropic.AuthenticationError:
        return {"ok": False, "message": "Anthropic rejected the API key: check it under Testing > Anthropic API key."}
    except anthropic.PermissionDeniedError:
        return {"ok": False, "message": "The Anthropic API key isn't allowed to use this model."}
    except anthropic.RateLimitError:
        return {"ok": False, "message": "Anthropic's rate limit was reached: try again in a minute."}
    except anthropic.BadRequestError as err:
        return {"ok": False, "message": f"Anthropic refused the request: {err.message}"}
    except anthropic.APIStatusError as err:
        return {"ok": False, "message": f"Anthropic answered {err.status_code}: {err.message}"}
    except anthropic.APIConnectionError:
        return {"ok": False, "message": "Can't reach api.anthropic.com from the appliance."}

    if message.stop_reason == "refusal":
        category = getattr(message.stop_details, "category", None) if message.stop_details else None
        return {"ok": False, "message": f"Claude declined this request{f' ({category})' if category else ''}. Rephrase it as a test scenario."}
    if message.stop_reason == "max_tokens":
        return {"ok": False, "message": "Claude's answer was cut off: ask for a smaller research (fewer scenarios)."}
    text = next((b.text for b in message.content if b.type == "text"), "")
    try:
        answer = json.loads(text)
        research = json.loads(answer["research_json"])
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "message": "Claude's answer wasn't a readable research file: try again."}
    u = message.usage
    usage = {"input": u.input_tokens, "output": u.output_tokens,
             "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
             "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0, "model": message.model}
    return {"ok": True, "research": research, "explanation": answer.get("explanation", ""),
            "caveats": answer.get("caveats") or [], "usage": usage}


if __name__ == "__main__":
    print(json.dumps(main()))
