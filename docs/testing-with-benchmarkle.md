# Testing with benchmarkle

The landing page's **Testing** section connects the appliance to [GO-EUC/benchmarkle](https://github.com/GO-EUC/benchmarkle), the GO-EUC research framework. benchmarkle deploys short-lived Windows VMs in Azure, runs the OBUX benchmark on them, writes the results to InfluxDB and destroys the VMs again, all from GitHub Actions. The appliance:

1. creates **your GitHub environment** in the benchmarkle repository, with everything it needs to write to this appliance's InfluxDB,
2. signs you in to **Azure** and runs benchmarkle's `Setup.ps1` for the Azure side,
3. **starts research runs** and lists them.

The results show up in the appliance's Grafana dashboards (Analyzing, Comparing New, Windows Process Test Runs).

## Before you start

| You need | Why |
|---|---|
| Membership of the GO-EUC organisation, with **admin** on the benchmarkle repository | Creating an environment needs admin. |
| The appliance **reachable from the internet** with a **trusted certificate**: a public host name and Let's Encrypt, or a reverse proxy with its own certificate ([External access](external-access.md)) | GitHub's runners and the Azure test VMs write to the appliance's InfluxDB directly, and verify its certificate. |
| *Maintenance → Public host name* set (or an active Let's Encrypt certificate) | That address becomes `INFLUX_URL` in your environment. |
| An Azure subscription where you are **Owner** (or User Access Administrator) | `Setup.ps1` creates a managed identity and gives it Contributor on the subscription. |
| Optional: an **Anthropic API key** | The analysis after each research uses it for a written conclusion and website charts; without it you get the statistics only. |

PowerShell 7, the Azure CLI, the GitHub CLI and the Anthropic Python SDK (in its own environment, `/opt/go-euc/python`) are installed on the appliance during first boot (`go-euc-install-test-tools.sh`) and updated by *Run Full Appliance Update*. The section shows their versions; if one is missing, run the full update.

## Step by step

### Anthropic API key

Paste the key and *Save key*. The appliance checks it with Anthropic, stores it in `credentials.env` (root-only) and lists it in `config.txt` under `Anthropic`. If your environment already exists, the environment's `ANTHROPIC_API_KEY` secret is updated as well.

### GitHub access

Create a [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new):

- Resource owner: **GO-EUC**; repository access: **Only select repositories → benchmarkle**
- Repository permissions: **Actions**, **Administration**, **Environments**, **Secrets** and **Variables**: read and write; **Contents** and **Pull requests**: read and write (the Research Builder commits research files on a branch and opens a pull request; without it, everything else still works)

An existing token can be edited in place on GitHub to add permissions; its value stays the same.

Paste it and *Save token*. The appliance checks that it can see the repository, that your account is admin, and that it can read environments, then stores it root-only in `/etc/go-euc/benchmarkle.env` (not in `config.txt`). If the organisation reviews fine-grained tokens, an owner has to approve it first.

### 1. Your environment

Enter your full name (and optionally the OBUX contact address) and click *Set up environment*. Your name becomes the environment's name exactly as `Setup.ps1` makes it (`Jane Doe` → `jane-doe`). The appliance:

| Step | Result |
|---|---|
| InfluxDB buckets | `Tests`, `Performance` and `OBUX` exist (`OBUX` is created if needed) |
| InfluxDB token | a token for this environment with read and write on those three buckets (reused when you run it again) |
| GitHub environment | `<your-name>` in GO-EUC/benchmarkle |
| Secrets | `INFLUXDB_TOKEN`, `ANTHROPIC_API_KEY` (when saved on the appliance) |
| Variables | `INFLUX_URL` (the appliance's public address), `INFLUX_ORG` (its InfluxDB organisation), `OBUX_EMAIL` (when given) |

Run it again whenever you change the Anthropic key, the public host name or the web ports.

> benchmarkle reads `INFLUX_URL`, `INFLUX_ORG` and `OBUX_EMAIL` from the environment (the *Your own InfluxDB* section of its README). If you point the appliance at an older branch with `BENCHMARKLE_REF`, its runs write to the InfluxDB named in the research file instead.

### 2. Azure

1. Optionally enter your tenant (ID or domain), then *Sign in to Azure*.
2. A code appears: open the link, enter the code and sign in with your Azure account. The page continues by itself.
3. Pick the **subscription** and the region for the Terraform state and the identity (default `westeurope`), and click *Run Setup.ps1*.

`Setup.ps1` runs from a fresh copy of the repository and its output appears in the card. It creates (or reuses) the Terraform state storage, your managed identity with its federated credential for your environment, the role assignments, and your environment's Azure variables (`AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `TF_STATE_RG`, `TF_STATE_STORAGE`, `TF_STATE_CONTAINER`). It's safe to run again.

The Azure sign-in is stored on the appliance (`/var/lib/go-euc/azure`, root-only). It isn't needed for the research runs themselves: those use the managed identity.

### 3. Run a research

The card links to benchmarkle's guides for writing your own research file: [Designing a research](https://github.com/GO-EUC/benchmarkle/blob/main/docs/designing-a-research.md), the [Test scenario catalogue](https://github.com/GO-EUC/benchmarkle/blob/main/docs/test-scenario-catalogue.md) (an example of every test type) and [Framework limits](https://github.com/GO-EUC/benchmarkle/blob/main/docs/framework-limits.md). A new research file goes in the repository's `research/` folder; once it's on the branch the appliance uses (`main` by default) it appears in the list.

Pick a research file (read live from the repository), then:

- **Validate only** (ticked by default): checks the research file in GitHub Actions without creating anything. Use it first.
- **Analyse afterwards**: statistics, plus a conclusion and charts with the Anthropic key.

A real run needs everything from steps 1 and 2 in your environment (`INFLUXDB_TOKEN`, `INFLUX_URL`, `INFLUX_ORG` and the six Azure variables); the appliance checks this on GitHub and refuses a real run until they are there. Untick *Validate only* for a real run. The page asks for confirmation: a real run deploys the research's VMs in your subscription, which costs money until they are destroyed (always, also on failure). *Recent runs* lists your environment's runs with links to GitHub.

## Research Builder

*Design a research…* on the **3. Run a research** card opens the Research Builder in its own window. It turns a question into a research file, guided by benchmarkle's own guides, and submits it as a pull request.

| Step | What it does |
|---|---|
| 1. Start | Blank, a template from the [Test scenario catalogue](https://github.com/GO-EUC/benchmarkle/blob/main/docs/test-scenario-catalogue.md) (read live from the repository, with its status and caveats), an existing research file to change, or one of your open research pull requests to continue. |
| 2. Question | The question (`research.description`), title and id; the id is checked against the research files. |
| 3. Fixed settings | Every setting pinned in `defaults`, with what InfluxDB records for it and the disk tier of the size. Choosing an ephemeral disk sets the type and caching Azure requires. |
| 4. What varies | The setting(s) you compare and their values; the builder writes out every combination, alternating the variants. An A/A noise-floor test is one tick. |
| 5. Scenarios | Order (the first is the baseline), names (suggested from the difference) and per-scenario values. One click adds an A-B-A drift check. |
| 6. Sample & time | `vm_count`, failure tolerance, attempts and the OBUX timeout, with the time budget against the 300-minute job limit. |
| 7. Check | The guide's checklist evaluated for your file, the pitfalls from *Framework limits*, and an **Azure check** with the appliance's Azure sign-in (read-only): image SKUs, VM sizes and restrictions, vCPU quota for the largest scenario, ephemeral disk fit. |
| 8. Submit | Creates a branch (`research/<id>`, or `research/<id>-<date>` for a change), commits `research/<id>.json`, opens a pull request with a generated description (question, scenarios, estimate, checklist), and starts a **validate-only run on the branch** (no cost). |

### Ask Claude

With an Anthropic API key saved (*Testing → Anthropic API key*), the builder's start page has an **Ask Claude** card: describe the test in your own words ("Is AMD or Intel faster for Windows 11 25H2 on 4 vCPUs?") and Claude designs the research. The appliance sends Claude benchmarkle's guides and schema, read live from the repository (*Designing a research*, the *Test scenario catalogue*, *Framework limits*, `research/config.schema.json`), the existing research ids and your Azure regions. The result is checked with the builder's rules; if it fails, Claude gets one chance to repair it. It then opens in the steps with Claude's explanation and caveats, for you to review and adjust before anything is submitted. Tick *Change my current draft* to have Claude adjust the draft you are working on instead.

Each design is one or two requests to Claude Opus 5.5 (a few tens of cents; the guides are cached between requests, and a declined request is retried on Anthropic's recommended fallback model). The builder shows the tokens used and the approximate cost. The key stays on the appliance: the call is made by `go-euc-research-claude.py`, with the key in its environment.

The right-hand panel keeps a live checklist, the estimate (VM deployments, peak vCPUs, duration) and the JSON. The draft is kept in your browser.

**After submitting**, the pull request **needs a maintainer's approval** before it is merged. The builder shows its state (waiting for approval, approved, changes requested, merged) with a link, and the Testing card lists *Your research pull requests* the same way. Once merged, the research appears in the list on the card and can be run. To change it while it is waiting, load it under *Continue my open pull request*: submitting again adds a commit to the same pull request and validates it again.

Generated files carry `https://influx.example.com` as `influx.url`: your environment's `INFLUX_URL` and `INFLUX_ORG` replace it at run time.

## Activity

Everything you start on the landing page shows up in the **Activity** panel: on the right edge of the window on wide screens, below the page on narrow ones. Each entry has a timer and its progress: the full update and the Telegraf refresh show their output as it happens, the Azure sign-in shows its code, `Setup.ps1` its output, and a research run its jobs and their current steps until it ends (also runs started before you opened the page). Click an entry to fold it.

## From the command line

Everything on the page is also available over SSH, with JSON on standard input (secrets never go on the command line):

```bash
sudo go-euc-benchmarkle status
echo '{"name": "Jane Doe"}' | sudo go-euc-benchmarkle setup-environment
echo '{"config": "research/win11-25h2-vs-26h2.json", "validate_only": true}' | sudo go-euc-benchmarkle run-research
```

`sudo go-euc-benchmarkle --help` lists the commands. To use another branch of benchmarkle (for example to try a change before it's merged), add `BENCHMARKLE_REF=<branch>` to `/etc/go-euc/benchmarkle.env`.

## Troubleshooting

| Symptom | Check |
|---|---|
| "The appliance has no public address yet" | Set *Maintenance → Public host name*, or get a Let's Encrypt certificate. |
| Token rejected / "can't read environments" | The token's repository access and permissions (above); organisation approval of the token. |
| A run fails at `azure/login`: "Ensure 'client-id' and 'tenant-id' are supplied" | `Setup.ps1` hasn't run for your environment, so it has no Azure variables. Finish step 2 (*Run Setup.ps1* after signing in). The appliance now refuses a real run until they exist; the Azure badge says *set up* when they do. |
| `Setup.ps1` fails on role assignments | Your Azure account needs Owner or User Access Administrator on the subscription. |
| Research fails writing to InfluxDB | From outside your network, `https://<public-name>/influx/health` must answer with a valid certificate. Check the environment's `INFLUX_URL`. |
| Data lands in another InfluxDB | `BENCHMARKLE_REF` points at a branch that doesn't read `INFLUX_URL` (see the note under step 1). |
