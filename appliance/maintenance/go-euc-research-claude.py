#!/opt/go-euc/python/bin/python3
"""Research Builder: ask Claude to design (or repair) a GO-EUC/benchmarkle research file.

Called by go-euc-benchmarkle (command "claude-research") with JSON on stdin; the Anthropic API key comes in the
environment (ANTHROPIC_API_KEY), never on the command line. Runs in the appliance's own Python environment
(/opt/go-euc/python, created by go-euc-install-test-tools.sh), which has the Anthropic SDK.

stdin:  {"mode": "design" | "repair", "cloud": "azure" | "aws" | "gcp" | "nutanix" | "vsphere" | "proxmox", "prompt": str, "docs": {repo path: text}, "context": {...},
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

COMMON = """Follow the documents below exactly: "designing-a-research.md" is the method (shared by every platform), the \
cloud's README.md has the settings reference, its "test-scenario-catalogue.md" has a worked example for every test \
type, the two "framework-limits.md" files say what the framework cannot do, and the schema is enforced. In particular:
- One question with one variable where possible; put the question in research.description.
- Pin every setting in "defaults" explicitly ({pinned}). Scenarios contain only "name" plus what differs. The first \
scenario is the baseline.
- Scenario names describe the difference (slug, max 24 characters, unique); research.id is a new slug (max 40) \
that is not one of the existing ids given to you.
- At least 2 scenarios. vm_count 10 unless the person asks otherwise; execution.max_failed_vms well below the \
smallest vm_count; max_attempts x (OBUX timeout + about 50 minutes of setup) under 300 minutes.
- Use only settings the schema allows. If the person asks for something the framework can't do (see Framework \
limits and "Not possible yet"), design the closest valid research and say so in the caveats.
- Use "influx": {{"url": "https://influx.example.com", "org": "GO"}} (the person's environment replaces it at run \
time) and leave out obux.email.
{specific}
Answer with the research file as JSON text in research_json, a short explanation, and the caveats."""

INSTRUCTIONS = {
    "azure": "You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs with OBUX. "
             "This research runs in Azure (research.cloud azure, or left out).\n\n" + COMMON.format(
                 pinned="location, vm_count, vm_size, image_publisher, image_offer, image_sku, image_version, os_disk_type, "
                        "os_disk_size_gb, os_disk_caching, os_disk_placement, obux.timeout_minutes",
                 specific="- Use the Azure schema (research/config.azure.schema.json) and the Azure documents only.\n"
                          "- Prefer image SKUs, VM sizes and regions that the documents show working; mention any you are "
                          "unsure exist."),
    "aws": "You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs with OBUX. "
           "This research runs on AWS EC2: set \"cloud\": \"aws\" in the research block.\n\n" + COMMON.format(
               pinned="location (an AWS region such as eu-central-1), vm_count, vm_size (an EC2 instance type), "
                      "os_disk_size_gb, aws.ami_owner, aws.ami_name, aws.root_volume_type, obux.timeout_minutes",
               specific="- Use the AWS schema (research/config.aws.schema.json) and the AWS documents only: no Azure settings "
                        "(image_sku, os_disk_type, os_disk_caching, os_disk_placement, ...). Windows Server AMIs only (no "
                        "Windows 11, no Arm64/Graviton, no Core).\n"
                        "- Root volume rules after merging: io1/io2 need aws.root_volume_iops, gp2 takes no "
                        "root_volume_iops, root_volume_throughput only with gp3; a scenario cannot remove IOPS or "
                        "throughput it inherits, so when volume types differ set IOPS and throughput per scenario, not in "
                        "defaults. Mind EBS limits (gp3 at most 500 IOPS per GiB and 0.25 MB/s per IOPS).\n"
                        "- Prefer instance types, AMI name filters and regions that the documents show working; mention any "
                        "you are unsure exist."),
    "gcp": "You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs with OBUX. "
           "This research runs on Google Cloud (Compute Engine): set \"cloud\": \"gcp\" in the research block.\n\n" + COMMON.format(
               pinned="location (a GCP region such as europe-west4), vm_count, vm_size (a Compute Engine machine type), "
                      "os_disk_size_gb (50 or more), gcp.image_project, gcp.image_family, gcp.boot_disk_type, obux.timeout_minutes",
               specific="- Use the GCP schema (research/config.gcp.schema.json) and the GCP documents only: no Azure or AWS "
                        "settings. Windows Server images from windows-cloud only (no Windows 11, no Arm64 machine types such "
                        "as t2a or c4a).\n"
                        "- Boot disk rules after merging: pd-extreme needs gcp.boot_disk_iops; boot_disk_iops is not allowed "
                        "with pd-balanced, pd-ssd or pd-standard; boot_disk_throughput only with hyperdisk-balanced; gcp.zone, "
                        "when set, must be a zone of location. A scenario cannot remove IOPS or throughput it inherits, so when "
                        "disk types differ set them per scenario, not in defaults. The machine series must support the disk "
                        "type (C4/N4 only Hyperdisk, N2/N2D only pd-*).\n"
                        "- Prefer machine types, image families and regions that the documents show working; mention any you "
                        "are unsure exist."),
    "nutanix": "You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs with OBUX. "
               "This research runs on-prem on Nutanix CE (AHV): set \"cloud\": \"nutanix\" in the research block.\n\n" + COMMON.format(
                   pinned="vm_count, vm_size (<vCPUs>vcpu-<memory>gb such as 4vcpu-16gb), image_sku (windows-server-2022, "
                          "windows-server-2025 or windows-desktop-11, optionally with a -suffix for an own build), "
                          "os_disk_size_gb, nutanix.cores_per_socket, obux.timeout_minutes",
                   specific="- Use the Nutanix schema (research/config.nutanix.schema.json) and the Nutanix documents only: no "
                            "Azure, AWS or GCP settings. Leave location out unless the person names clusters: without it the "
                            "environment's NUTANIX_CLUSTER is used. The storage container and the subnet are environment "
                            "settings, never research settings.\n"
                            "- Shape rules after merging: the vCPUs of vm_size must be divisible by nutanix.cores_per_socket; "
                            "windows-desktop-11 needs at least 2 vCPUs, 4 GB memory and a 64 GB OS disk.\n"
                            "- The VMs of a scenario share the person's hardware: keep vm_count the same in every scenario "
                            "(it is the load as well as the sample size), mind that vm_count x memory must fit the "
                            "cluster's free memory, and say in the caveats that results are only comparable within one "
                            "environment. Suggest recording the hardware in research.description."),
    "vsphere": "You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs with OBUX. "
               "This research runs on-prem on VMware vSphere (an ESXi host managed by vCenter): set \"cloud\": \"vsphere\" in "
               "the research block.\n\n" + COMMON.format(
                   pinned="vm_count, vm_size (<vCPUs>vcpu-<memory>gb such as 4vcpu-16gb), image_sku (windows-server-2022, "
                          "windows-server-2025 or windows-desktop-11, optionally with a -suffix for an own build), "
                          "os_disk_size_gb, every key of the vsphere block you rely on, obux.timeout_minutes",
                   specific="- Use the vSphere schema (research/config.vsphere.schema.json) and the vSphere documents only: no "
                            "Azure, AWS, GCP or Nutanix settings. Leave location (the ESXi host) and vsphere.datastore out unless "
                            "the person names them: without them the environment's VSPHERE_HOST and VSPHERE_DATASTORE are used.\n"
                            "- Rules after merging: the vCPUs of vm_size must be divisible by vsphere.cores_per_socket; "
                            "windows-desktop-11 needs at least 2 vCPUs, 4 GB memory and a 64 GB OS disk; "
                            "vsphere.disk_provisioning thick or eager_zeroed needs vsphere.clone full; latency_sensitivity high "
                            "needs memory_reservation true; cpu_reservation_mhz must not be above a cpu_limit_mhz that is set "
                            "(-1 = unlimited, 0 is not allowed). A linked clone (the default) keeps the template's disk: "
                            "os_disk_size_gb must be 128 for Windows Server and 64 for Windows 11, and the template's datastore; "
                            "any other size or datastore needs vsphere.clone full.\n"
                            "- Non-default vsphere settings become part of the recorded labels (sku, disk_sku); make sure no two "
                            "scenarios end up with the same labels. Keep vm_count the same in every scenario (it is the load on "
                            "the host as well as the sample size), mind that vm_count x memory must fit the host, and say in "
                            "the caveats that results are only comparable within one environment."),
    "proxmox": "You design research files for Benchmarkle, the GO-EUC framework that benchmarks Windows VMs with OBUX. "
               "This research runs on-prem on Proxmox VE: set \"cloud\": \"proxmox\" in the research block.\n\n" + COMMON.format(
                   pinned="vm_count, vm_size (<vCPUs>vcpu-<memory>gb such as 4vcpu-16gb), image_sku (windows-server-2022, "
                          "windows-server-2025 or windows-desktop-11, optionally with a -suffix for an own build), "
                          "os_disk_size_gb, every key of the proxmox block you rely on, obux.timeout_minutes",
                   specific="- Use the Proxmox VE schema (research/config.proxmox.schema.json) and the Proxmox VE documents only: "
                            "no Azure, AWS, GCP, Nutanix or vSphere settings. Leave location (the node) and proxmox.storage out "
                            "unless the person names them: without them the environment's PROXMOX_NODE and PROXMOX_STORAGE are used.\n"
                            "- Rules after merging: the vCPUs of vm_size must be divisible by proxmox.cores_per_socket; "
                            "windows-desktop-11 needs at least 2 vCPUs, 4 GB memory and a 64 GB OS disk; proxmox.balloon_min_gb "
                            "must be below the memory of vm_size; proxmox.cpu_limit must not be above its vCPUs. A linked clone "
                            "(the default) stays on the template's storage: another proxmox.storage needs proxmox.clone full; "
                            "Windows 11 linked clones need block storage (LVM-thin, ZFS, Ceph).\n"
                            "- Non-default proxmox settings become part of the recorded labels (sku, disk_sku); make sure no two "
                            "scenarios end up with the same labels. Keep vm_count the same in every scenario (it is the load on "
                            "the node as well as the sample size), mind that vm_count x memory must fit the node, and say in the "
                            "caveats that results are only comparable within one environment."),
}


def system_blocks(cloud, docs):
    """The stable part of every request (instructions + documents), cached so follow-up requests reuse it."""
    parts = [INSTRUCTIONS.get(cloud, INSTRUCTIONS["azure"])]
    for name, text in docs.items():
        if text:
            parts.append(f'<document name="{name}">\n{text}\n</document>')
    return [{"type": "text", "text": "\n\n".join(parts), "cache_control": {"type": "ephemeral"}}]


def user_message(req):
    ctx = req.get("context") or {}
    cloud = req.get("cloud") or "azure"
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
    label = {"aws": "AWS", "gcp": "Google Cloud", "nutanix": "Nutanix CE", "vsphere": "VMware vSphere", "proxmox": "Proxmox VE"}.get(cloud, "Azure")
    lines += ["", f"Cloud: {label}",
              f"Existing research ids (don't reuse): {', '.join(ctx.get('existing_ids') or []) or 'none'}"]
    if ctx.get("locations"):
        lines.append(f"{label} {'clusters' if cloud == 'nutanix' else 'ESXi hosts' if cloud == 'vsphere' else 'nodes' if cloud == 'proxmox' else 'regions'} available to them: {', '.join(ctx['locations'])}")
    if ctx.get("account"):
        where = {"aws": "AWS account", "gcp": "GCP project", "nutanix": "Nutanix environment", "vsphere": "vSphere environment", "proxmox": "Proxmox VE environment"}.get(cloud, "Azure subscription")
        lines.append(f"Their {where}: {ctx['account']}")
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
            system=system_blocks(req.get("cloud") or "azure", req.get("docs") or {}),
            messages=[{"role": "user", "content": user_message(req)}],
        ) as stream:
            message = stream.get_final_message()
    except anthropic.AuthenticationError:
        return {"ok": False, "message": "Anthropic rejected the API key: check it under Setup > Anthropic API key."}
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
