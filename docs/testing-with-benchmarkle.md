# Testing with benchmarkle

The landing page connects the appliance to [GO-EUC/benchmarkle](https://github.com/GO-EUC/benchmarkle), the GO-EUC research framework. benchmarkle deploys short-lived Windows VMs in **Azure**, on **AWS EC2** or on **Google Cloud** (Compute Engine), runs the OBUX benchmark on them, writes the results to InfluxDB and destroys the VMs again, all from GitHub Actions. One research runs in one cloud (`research.cloud` in the research file: `"aws"`, `"gcp"`, or left out for Azure).

Four sections of the landing page do this:

- **Setup** (the numbered steps, in order): the public address and certificate (steps 1-3), the Anthropic key (4), **your GitHub environment** in the benchmarkle repository (5).
- **Cloud Providers**: Azure, AWS and Google Cloud, side by side. Sign in and run benchmarkle's `scripts/<cloud>/Setup.ps1` for you.
- **On-Prem Providers**: research on your own hypervisor: the installation ISOs (Windows and the Nutanix VirtIO drivers) that benchmarkle builds its images from, and the hypervisor connection (Nutanix CE now, vSphere later). On-prem jobs run on this appliance's self-hosted runner, started in Setup step 5.
- **Testing**: *Run a research* starts research runs, lists them and opens the Research Builder.

The results show up in the appliance's Grafana dashboards (Analyzing, Comparing New, Windows Process Test Runs).

Every section of the page, and every Setup step, folds away by clicking its heading (the step's status badge stays visible); the page remembers what you folded, per browser.

## Before you start

| You need | Why |
|---|---|
| Membership of the GO-EUC organisation, with **admin** on the benchmarkle repository | Creating an environment needs admin. |
| The appliance **reachable from the internet** with a **trusted certificate**: a public host name and Let's Encrypt, or a reverse proxy with its own certificate ([External access](external-access.md)) | GitHub's runners and the test VMs write to the appliance's InfluxDB directly, and verify its certificate. |
| *Setup → 1 Public host name* set (or an active Let's Encrypt certificate, *Setup → 3 Certificates*) | That address becomes `INFLUX_URL` in your environment. |
| **Azure:** a subscription where you are **Owner** (or User Access Administrator) | `scripts/azure/Setup.ps1` creates a managed identity and gives it Contributor on the subscription. |
| **Google Cloud:** the right to create a project (or Owner on the research project) and a billing account you may link | `scripts/gcp/Setup.ps1` creates (or reuses) a dedicated project, its state bucket, a workload identity pool for GitHub and a service account for your environment. |
| **AWS:** an account where you may create IAM roles, an S3 bucket and an OIDC identity provider | `scripts/aws/Setup.ps1` creates the state bucket, GitHub's OIDC provider and an IAM role for your environment. |
| Optional: an **Anthropic API key** | The analysis after each research uses it for a written conclusion and website charts; without it you get the statistics only. The Research Builder's *Ask Claude* needs it too. |

You only need the cloud(s) you test in. PowerShell 7, the Azure CLI, the AWS CLI v2, the Google Cloud CLI (`gcloud`, from Google's signed apt repository), the GitHub CLI and the Anthropic Python SDK (in its own environment, `/opt/go-euc/python`) are installed on the appliance during first boot (`go-euc-install-test-tools.sh`) and updated by *Run Full Appliance Update* (the AWS CLI from AWS's official installer, every time). The Testing section shows their versions; if one is missing, run the full update.

## Setup, step by step

Steps 1 to 3 (public host name, web ports, certificates) are described in [External access](external-access.md). Do them first: the environment in step 5 takes its `INFLUX_URL` from the public address.

### 4 Anthropic API key

Paste the key and *Save key*. The appliance checks it with Anthropic, stores it in `credentials.env` (root-only) and lists it in `config.txt` under `Anthropic`. If your environment already exists, the environment's `ANTHROPIC_API_KEY` secret is updated as well; otherwise step 5 copies it in.

### 5 GitHub access (and your environment)

Create a [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new):

- Resource owner: **GO-EUC**; repository access: **Only select repositories → benchmarkle**
- Repository permissions: **Actions**, **Administration**, **Environments**, **Secrets** and **Variables**: read and write; **Contents** and **Pull requests**: read and write (the Research Builder commits research files on a branch and opens a pull request; without it, everything else still works)

An existing token can be edited in place on GitHub to add permissions; its value stays the same.

Paste it and *Save token*. The appliance checks that it can see the repository, that your account is admin, and that it can read environments, then stores it root-only in `/etc/go-euc/benchmarkle.env` (not in `config.txt`). If the organisation reviews fine-grained tokens, an owner has to approve it first.

Then, under **Your environment** in the same card, enter your full name (and optionally the OBUX contact address) and click *Set up environment*. Your name becomes the environment's name exactly as `Setup.ps1` makes it (`Jane Doe` → `jane-doe`). The appliance:

| Step | Result |
|---|---|
| InfluxDB buckets | `Tests`, `Performance` and `OBUX` exist (`OBUX` is created if needed) |
| InfluxDB token | a token for this environment with read and write on those three buckets (reused when you run it again) |
| GitHub environment | `<your-name>` in GO-EUC/benchmarkle |
| Secrets | `INFLUXDB_TOKEN`, `ANTHROPIC_API_KEY` (when saved on the appliance) |
| Variables | `INFLUX_URL` (the appliance's public address), `INFLUX_ORG` (its InfluxDB organisation), `OBUX_EMAIL` (when given) |

These are shared by every cloud and Nutanix CE. Run it again whenever you change the Anthropic key, the public host name or the web ports.

> benchmarkle reads `INFLUX_URL`, `INFLUX_ORG` and `OBUX_EMAIL` from the environment (the *Your own InfluxDB* section of its README). If you point the appliance at an older branch with `BENCHMARKLE_REF`, its runs write to the InfluxDB named in the research file instead.

#### Self-hosted runner

The last section of the step 5 card starts this appliance's **self-hosted GitHub Actions runner**. benchmarkle runs every on-prem job on it: Nutanix CE image builds, researches, cleanup and the janitor's sweep. Cloud research runs on GitHub's own runners, so you only need it for on-prem work.

*Start runner* builds the runner image the first time (a few minutes; PowerShell, Terraform, Packer, Ansible with WinRM, FreeRDP, Xvfb, xorriso and gh, with no sudo), then registers the runner with GO-EUC/benchmarkle as **`go-euc-<environment>`**, with the labels `self-hosted`, `benchmarkle` and **`benchmarkle-<environment>`**: the label benchmarkle routes your on-prem jobs to. It runs as the container `go-euc-runner`, starts with the appliance, and updates its agent by itself (`/var/lib/go-euc/runner`). Each Nutanix scenario keeps its Terraform state in `/var/lib/go-euc/tfstate`.

The section shows whether GitHub sees it online, idle or busy. *Register again* moves it to a renamed environment; *Remove runner* stops and unregisters it (its state folder is kept). Registering uses the token's **Administration** permission; GitHub's short-lived registration token is piped to the runner and never stored, and your own token never enters the runner container. One runner runs one job at a time, so image builds never overlap and scenarios queue.

## Cloud Providers

A section of its own, after Setup. Azure, AWS and Google Cloud sit side by side as cards (each folds by its heading); set up the ones you test in. Each writes its own variables into your environment from Setup step 5, and each has a badge (*not signed in*, *signed in: Run Setup.ps1 next*, *set up*). The sign-ins and the `Setup.ps1` output appear in Activity.

### Azure

1. Optionally enter your tenant (ID or domain), then *Sign in to Azure*.
2. A code appears: open the link, enter the code and sign in with your Azure account. The page continues by itself.
3. Pick the **subscription** and the region for the Terraform state and the identity (default `westeurope`), and click *Run Setup.ps1*.

`scripts/azure/Setup.ps1` runs from a fresh copy of the repository. It creates (or reuses) the Terraform state storage, your managed identity with its federated credential for your environment, the role assignments, and your environment's Azure variables (`AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `TF_STATE_RG`, `TF_STATE_STORAGE`, `TF_STATE_CONTAINER`). It's safe to run again.

The Azure sign-in is stored on the appliance (`/var/lib/go-euc/azure`, root-only). It isn't needed for the research runs themselves: those use the managed identity.

### AWS

1. Pick the **region** for the sign-in (default `eu-central-1`), then *Sign in to AWS*. The appliance runs `aws login --remote`.
2. A link to the AWS sign-in page appears (in the card and in Activity). Open it on any device, sign in with your AWS console account, and the browser shows an **authorization code**. Paste it into *Authorization code from the browser* and click *Send code*; the appliance passes it to the waiting `aws login`. The link and the code work for this one sign-in only; *Cancel* stops a pending sign-in.
3. Pick the region for the state bucket (stored as `AWS_REGION`, default the sign-in region), optionally the other regions you run research in (stored as `AWS_RESEARCH_REGIONS`, for the Janitor), and click *Run Setup.ps1*.

`scripts/aws/Setup.ps1` runs from a fresh copy of the repository. It creates (or reuses) the S3 bucket for the Terraform state, GitHub's OIDC identity provider (once per account), the IAM role `go-<your-name>-benchmarkle` that only your environment can assume, and your environment's AWS variables (`AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, and `AWS_RESEARCH_REGIONS` when given). It's safe to run again. See benchmarkle's [AWS guide](https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/README.md) for the details.

The AWS sign-in (config, credentials and the `aws login` session cache) is stored on the appliance in `/var/lib/go-euc/aws`, root-only. It refreshes itself while the console session allows; when it has expired, the badge says *not signed in* again. It isn't needed for the research runs themselves: those assume the IAM role.

### Google Cloud

The Google Cloud card is active once benchmarkle's configured branch (`main` by default) has Google Cloud support (`research/config.gcp.schema.json`). Until then it says *not in benchmarkle yet* and its buttons are off; it switches on by itself when the support is merged, without an appliance update.

1. Click *Sign in to Google Cloud*. The appliance runs `gcloud auth login --no-launch-browser`.
2. A link to the Google sign-in page appears (in the card and in Activity). Open it on any device, sign in with your Google account and allow the access; Google shows a **verification code**. Paste it into *Verification code from the browser* and click *Send code*. The link and the code work for this one sign-in only; *Cancel* stops a pending sign-in.
3. Optionally change the location of the state bucket (default `europe-west4`; `eu`, `us` and `asia` work too), the **project id** (default: one project per repository, `go-benchmarkle-<hash>`, created when it doesn't exist) and the **billing account**, then click *Run Setup.ps1*. The billing list shows the open billing accounts your Google account can see. *Automatic* keeps an existing project's billing and links your only open account to a new project; with several, pick one.

   **No billing account?** Open *Need a billing account?* under the list (it also opens by itself when `Setup.ps1` stops on billing). It links to [Google Cloud Console > Billing > Create account](https://console.cloud.google.com/billing/create). Create the account with the Google account you signed in with here, or ask the owner of an existing one for the *Billing Account User* role. Then press *Refresh*, choose the account and run `Setup.ps1` again: it reuses what it already created.

`scripts/gcp/Setup.ps1` runs from a fresh copy of the repository. It creates (or reuses) the project (and links billing to a new one), enables the APIs it needs, the bucket for the Terraform state, the workload identity pool `go-github` that only trusts this repository, the service account `go-<your-name>` that only your environment can use, and your environment's GCP variables (`GCP_PROJECT_ID`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_STATE_BUCKET`). It's safe to run again. See benchmarkle's GCP guide (`docs/gcp/README.md`) for the details.

The Google sign-in (gcloud's configuration and credentials) is stored on the appliance in `/var/lib/go-euc/gcloud` (`CLOUDSDK_CONFIG`), root-only. It isn't needed for the research runs themselves: those use the workload identity and the service account, with no keys.

## On-Prem Providers

benchmarkle can also run a research on your own Nutanix CE cluster (with Prism Central). There it builds the Windows images itself with Packer, from installation ISOs that **Prism Central downloads from this appliance**. Prepare the ISOs first, then connect Nutanix CE (below).

### Installation ISOs

How the downloads work, why they need no sign-in, and how to update a link for a new release: [ISO downloads](iso-downloads.md).

Four ISOs, each stored under a fixed name:

| ISO | File | benchmarkle setting |
|---|---|---|
| Windows Server 2022 | `windows_server_2022.iso` | `NUTANIX_ISO_WS2022` |
| Windows Server 2025 | `windows_server_2025.iso` | `NUTANIX_ISO_WS2025` |
| Windows 11 | `windows_11.iso` | `NUTANIX_ISO_WIN11` |
| Nutanix VirtIO drivers | `nutanix_virtio.iso` | `NUTANIX_VIRTIO_ISO` |

For each one, choose how it gets onto the appliance:

- **Download evaluation** (Windows) / **Download from Nutanix** (VirtIO): the appliance downloads Microsoft's English (en-US) evaluation ISO itself (Windows Server 180 days, Windows 11 Enterprise 90 days; no product key needed). The links come from [`appliance/iso/catalogue.json`](../appliance/iso/catalogue.json) on this repository's `main` branch (cached for 6 hours, with a built-in copy as fallback), so a new Windows or VirtIO release only needs that file changed, not a new appliance.
- **Paste a link**: any http(s) link to an ISO; the appliance downloads it.
- **Upload**: an ISO from your computer. It is sent in 16 MB pieces; if the upload stops (connection lost, page closed), choose the same file again and it carries on where it stopped.

**The Nutanix VirtIO ISO** (Windows setup loads its storage and network drivers from it) has its own button, **Download from Nutanix**: Nutanix publishes the ISO on `download.nutanix.com` without a login (currently VirtIO 1.2.5, from the same catalogue). It has the folder layout benchmarkle needs (`Windows Server 2022\x64`, `Windows Server 2025\x64`, `Windows 11\x64`) and `Nutanix-VirtIO-1.2.5-x64.msi`; the public Fedora `virtio-win` ISO is no substitute. For a newer version than the catalogue has, the card's *Newer VirtIO version? Where to find its link* fold-out has the steps: sign in to [My Nutanix](https://my.nutanix.com/), select *Community Edition*, copy the VirtIO **ISO** link from the Community Edition download thread (not the x64/x86 `.msi` installers) and use *Paste a link*, or download it and use *Upload*.

A download or upload runs in the background and shows in Activity. The appliance checks that the file is an ISO image, computes its SHA-256 (shown under the ISO, to compare with the publisher's), and only then replaces the previous file: the old one stays in use until the new one is complete. An interrupted download resumes when you press the button again. Each ISO is 5 to 8 GB; the page shows the free disk space, and the appliance's disk grows by itself when you enlarge the virtual disk.

**Updates.** Once a day, when the page is opened, the appliance asks the source of every downloaded Windows ISO whether a newer file exists (a HEAD request; nothing is downloaded). *Check for updates* does the same on demand. An ISO from Microsoft gets an update when Microsoft refreshes the file behind its link or when `catalogue.json` points at a newer release; one from a pasted link when the file at that link changes. *Update* (or *Update all*) downloads the new file. Uploaded ISOs can't be checked: upload the newer one.

**The ISO server.** Prism Central can't log in to the appliance, so the ISOs are served by a separate, read-only web server (`go-euc-iso-server`), **not through nginx and its login**: plain HTTP on **port 8090**, and only to private (local-network) addresses; anything else gets *403*. Each ISO has two URLs:

- `http://<appliance>:8090/<version>/windows_11.iso`: the one to give benchmarkle and Prism Central. `<version>` is the start of the file's SHA-256. Prism Central names a downloaded image after the file (`windows_11.iso`) and reuses it as long as the URL is the same, so the new URL after an update makes it fetch the new file. The old version's URL stops working.
- `http://<appliance>:8090/windows_11.iso`: always the current file, for people and other tools.

`http://<appliance>:8090/` lists them. The ISOs are kept in `/var/lib/go-euc/iso` and aren't part of appliance backups (download them again after a restore).

### Hypervisor connections: Nutanix CE

Under the ISOs, **Nutanix CE** connects your Prism Central to your benchmarkle environment. It needs Prism Central (benchmarkle is proven on pc.2024.3) with the Community Edition cluster registered, *Setup step 5* (token and environment), and the card is active once benchmarkle's configured branch has Nutanix support (`research/config.nutanix.schema.json`; until then it says *not in benchmarkle yet*). VMware vSphere follows later, the same way.

*Set up Nutanix CE* opens a wizard:

1. **Connect:** Prism Central's address (host name or IP, or `https://host:9440`), a user name and password, and *Self-signed certificate* (ticked: the Community Edition default). The appliance logs in, read-only, with the same Prism Central v3 calls benchmarkle uses. A Prism Element address, a wrong password or an untrusted certificate each get their own message. The password isn't stored on the appliance.
2. **Cluster:** pick the cluster (with its free memory and CPU threads), the subnet (external DHCP, or Prism IPAM, whose pool needs a free address per VM; a name that isn't unique on the cluster can't be picked) and the storage container (or the cluster default), all read from Prism Central.
3. **ISOs:** for Windows Server 2022, Windows Server 2025, Windows 11 and the Nutanix VirtIO drivers, pick *This appliance* (the versioned URL of the ISO under *Installation ISOs*) or an ISO image already in Prism Central; *None* for Windows versions you don't need. At least one Windows version and the VirtIO drivers are required. Every image gets a failsafe local administrator: the appliance's login (`goeucadmin`) with the appliance's login password.
4. **Check & save:** runs benchmarkle's own `scripts/nutanix/Setup.ps1 -NonInteractive -Json` in the runner image on this appliance (it checks the runner's tools and state folder, so it can't run elsewhere). It checks Prism Central, the cluster, subnet, storage container, every ISO, the image admin name and password, the state folder and the tools, and writes your environment **only when every check passes**. The checks are listed in the wizard; a failed one links back to the step that fixes it.

What it writes (benchmarkle's code isn't changed; only variables and secrets are added):

| Kind | Names |
|---|---|
| Environment variables | `NUTANIX_ENDPOINT`, `NUTANIX_PORT`, `NUTANIX_INSECURE`, `NUTANIX_USERNAME`, `NUTANIX_CLUSTER`, `NUTANIX_SUBNET`, `NUTANIX_STORAGE_CONTAINER` and its `_UUID`, `NUTANIX_ISO_WS2022`, `NUTANIX_ISO_WS2025`, `NUTANIX_ISO_WIN11`, `NUTANIX_VIRTIO_ISO`, `TF_STATE_DIR` |
| Environment secrets | `NUTANIX_PASSWORD`, `IMAGE_ADMIN_USERNAME`, `IMAGE_ADMIN_PASSWORD` |
| Repository variable | `ONPREM_ENVIRONMENTS` (your environment is added; the janitor sweeps those) |

The card then shows the settings and whether the runner is online. *Change settings* opens the wizard again with the last values filled in (enter the password again). *Remove* runs `Setup.ps1 -Teardown`, which removes those variables and secrets and takes your environment out of `ONPREM_ENVIRONMENTS`; the runner, images, VMs and Terraform state are left alone.

**Network.** The appliance must reach Prism Central on 9440; Prism Central downloads the ISOs from the appliance on 8090; the runner reaches the research VMs on WinRM (5985) and RDP (3389); the VMs need DHCP, internet access, and the appliance's `INFLUX_URL` (the public host name: from your LAN that needs your router to send traffic for the public address back inside, or a local DNS entry).

## Testing: run a research

The *Run a research* card links to benchmarkle's guides for writing your own research file: the [documentation index](https://github.com/GO-EUC/benchmarkle/blob/main/docs/README.md), [Designing a research](https://github.com/GO-EUC/benchmarkle/blob/main/docs/designing-a-research.md), the test scenario catalogues for [Azure](https://github.com/GO-EUC/benchmarkle/blob/main/docs/azure/test-scenario-catalogue.md), [AWS](https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/test-scenario-catalogue.md) and Google Cloud (`docs/gcp/test-scenario-catalogue.md`, once merged) (an example of every test type) and [Framework limits](https://github.com/GO-EUC/benchmarkle/blob/main/docs/framework-limits.md). A new research file goes in the repository's `research/` folder; once it's on the branch the appliance uses (`main` by default) it appears in the list, with its cloud.

Pick a research file (read live from the repository), then:

- **Validate only** (ticked by default): checks the research file in GitHub Actions without creating anything. Use it first.
- **Analyse afterwards**: statistics, plus a conclusion and charts with the Anthropic key.

A real run needs the shared settings from step 5 (`INFLUXDB_TOKEN`, `INFLUX_URL`, `INFLUX_ORG`) **and the variables of the research's cloud** from Cloud Providers (the six Azure variables; `AWS_ROLE_ARN`, `AWS_REGION` and `TF_STATE_BUCKET`; or the four `GCP_*` variables). A **Nutanix CE** research (`"cloud": "nutanix"`) needs the Nutanix settings from *On-Prem Providers → Nutanix CE* instead, and this appliance's self-hosted runner registered for your environment and online (*Setup step 5*): its jobs run there, and an offline runner would leave them waiting in GitHub's queue. Its first run of an image builds that image first (1 to 3 hours); `research/nutanix-environment-test.json` (one Windows Server 2025 VM) proves the whole path end to end. Under the list, the card says what the selected research's cloud still needs; the appliance checks this on GitHub and refuses a real run until it's there. Untick *Validate only* for a real run. The page asks for confirmation: a real run deploys the research's VMs in your subscription or account, which costs money until they are destroyed (always, also on failure). *Recent runs* lists your environment's runs with links to GitHub.

## Research Builder

*Design a research…* on the **Testing → Run a research** card opens the Research Builder in its own window. It turns a question into a research file, guided by benchmarkle's own guides, and submits it as a pull request.

| Step | What it does |
|---|---|
| 1. Start | The cloud (Azure, AWS, or Google Cloud when benchmarkle has it), then blank, a template from that cloud's test scenario catalogue (read live from the repository, with its status and caveats), an existing research file to change, or one of your open research pull requests to continue. |
| 2. Question | The question (`research.description`), title and id; the id is checked against the research files. |
| 3. Fixed settings | Every setting pinned in `defaults`, with what InfluxDB records for it and the disk tier of the size. Choosing an ephemeral disk sets the type and caching Azure requires; on AWS the root volume rules (io1/io2 need IOPS, gp2 takes none, throughput only on gp3) are checked after merging. |
| 4. What varies | The setting(s) you compare and their values; the builder writes out every combination, alternating the variants. An A/A noise-floor test is one tick. |
| 5. Scenarios | Order (the first is the baseline), names (suggested from the difference) and per-scenario values. One click adds an A-B-A drift check. |
| 6. Sample & time | `vm_count`, failure tolerance, attempts and the OBUX timeout, with the time budget against the 300-minute job limit. |
| 7. Check | The guide's checklist evaluated for your file, the pitfalls from *Framework limits*, and a **cloud check** with the appliance's sign-in for the research's cloud (read-only). Azure: image SKUs, VM sizes and restrictions, vCPU quota for the largest scenario, ephemeral disk fit. AWS: the AMI filter resolves in the region (newest match, architecture), the instance types are offered (vCPUs, memory), the On-Demand Standard vCPU quota fits the largest scenario (other families: not checked), and the root volume is within EBS's limits (IOPS and throughput ranges, IOPS per GiB, gp3 MB/s per IOPS, the instance's EBS baseline). Google Cloud: the image (family or pinned name) resolves and fits the boot disk, the machine types are offered in an UP zone of the region (and in `gcp.zone`), Arm64 types are refused, the regional quotas (CPUs, the series' CPUs, external IPs, disk space) fit the largest scenario, and the boot disk type suits the machine series (C4/N4 Hyperdisk only, N2/N2D pd-* only). |
| 8. Submit | Creates a branch (`research/<id>`, or `research/<id>-<date>` for a change), commits `research/<id>.json`, opens a pull request with a generated description (question, scenarios, estimate, checklist), and starts a **validate-only run on the branch** (no cost). |

### Ask Claude

With an Anthropic API key saved (*Setup → 4 Anthropic API key*), the builder's start page has an **Ask Claude** card: describe the test in your own words ("Is AMD or Intel faster for Windows 11 25H2 on 4 vCPUs?") and Claude designs the research for the cloud you picked. The appliance sends Claude benchmarkle's documents, read live from the repository: the shared *Designing a research* and *Framework limits*, plus that cloud's `docs/<cloud>/README.md` (settings reference), test scenario catalogue and framework limits, and its schema (`research/config.<cloud>.schema.json`), with the existing research ids and the cloud's regions. For AWS and Google Cloud, Claude sets `"cloud": "aws"` or `"cloud": "gcp"`. The result is checked with the builder's rules for that cloud; if it fails, Claude gets one chance to repair it. It then opens in the steps with Claude's explanation and caveats, for you to review and adjust before anything is submitted. Tick *Change my current draft* to have Claude adjust the draft you are working on instead.

Each design is one or two requests to Claude Opus 5.5 (a few tens of cents; the guides are cached between requests, and a declined request is retried on Anthropic's recommended fallback model). The builder shows the tokens used and the approximate cost. The key stays on the appliance: the call is made by `go-euc-research-claude.py`, with the key in its environment.

The right-hand panel keeps a live checklist, the estimate (VM deployments, peak vCPUs, duration) and the JSON. The draft is kept in your browser.

**After submitting**, the pull request **needs a maintainer's approval** before it is merged. The builder shows its state (waiting for approval, approved, changes requested, merged) with a link, and the *Run a research* card lists *Your research pull requests* the same way. Once merged, the research appears in the list on the card and can be run. To change it while it is waiting, load it under *Continue my open pull request*: submitting again adds a commit to the same pull request and validates it again.

Generated files carry `https://influx.example.com` as `influx.url`: your environment's `INFLUX_URL` and `INFLUX_ORG` replace it at run time.

## Activity

Everything you start on the landing page shows up in the **Activity** panel: on the right edge of the window on wide screens, below the page on narrow ones. Each entry has a timer and its progress: the full update and the Telegraf refresh show their output as it happens, the Azure sign-in shows its code, the AWS and Google sign-ins their links, each `Setup.ps1` its output, and a research run its jobs and their current steps until it ends (also runs started before you opened the page). Click an entry to fold it. The tabs under the heading show **All**, only what's **Running**, or only what's **Complete**, each with its count (the choice is remembered per browser). *Clear* removes the finished entries; it's remembered in this browser, so they don't come back when you reload the page (a job that finishes later still shows). The button next to *Activity* folds the whole panel to a slim strip on the right edge (on narrow screens: to its heading); the strip still shows how many actions are running, and pulses when a new one starts. Click it to open the panel again.

## From the command line

Everything on the page is also available over SSH, with JSON on standard input (secrets never go on the command line):

```bash
sudo go-euc-benchmarkle status
echo '{"name": "Jane Doe"}' | sudo go-euc-benchmarkle setup-environment
echo '{"config": "research/win11-25h2-vs-26h2.json", "validate_only": true}' | sudo go-euc-benchmarkle run-research
echo '{"region": "eu-central-1"}' | sudo go-euc-benchmarkle aws-login      # then: sudo go-euc-benchmarkle status (aws.sign_in.url)
echo '{"code": "<code from the browser>"}' | sudo go-euc-benchmarkle aws-login-code
sudo go-euc-benchmarkle gcp-login </dev/null                                 # then: status (gcp.sign_in.url)
echo '{"code": "<code from the browser>"}' | sudo go-euc-benchmarkle gcp-login-code
```

Commands that take no input still read standard input: over a non-interactive SSH session, give them `</dev/null`.

The ISOs of step 7 work the same way with `go-euc-iso`:

```bash
sudo go-euc-iso status </dev/null
echo '{"slot": "windows_server_2025"}' | sudo go-euc-iso download          # Microsoft's evaluation ISO
echo '{"slot": "windows_11", "url": "https://.../file.iso"}' | sudo go-euc-iso download
sudo go-euc-iso check-updates </dev/null
```

`sudo go-euc-benchmarkle --help` lists the commands. To use another branch of benchmarkle (for example to try a change before it's merged), add `BENCHMARKLE_REF=<branch>` to `/etc/go-euc/benchmarkle.env`.

## Troubleshooting

| Symptom | Check |
|---|---|
| "The appliance has no public address yet" | Do *Setup → 1 Public host name*, or get a Let's Encrypt certificate (*Setup → 3 Certificates*). |
| Token rejected / "can't read environments" | The token's repository access and permissions (above); organisation approval of the token. |
| A run fails at `azure/login`: "Ensure 'client-id' and 'tenant-id' are supplied" | `scripts/azure/Setup.ps1` hasn't run for your environment, so it has no Azure variables. Finish *Cloud Providers → Azure* (*Run Setup.ps1* after signing in). The appliance refuses a real Azure run until they exist; the Azure badge says *set up* when they do. |
| A run fails at `configure-aws-credentials` ("Could not assume role with OIDC") | `scripts/aws/Setup.ps1` hasn't run for your environment (no `AWS_ROLE_ARN`), or the role belongs to another environment. Finish *Cloud Providers → AWS*. |
| `Setup.ps1` fails on role assignments (Azure) | Your Azure account needs Owner or User Access Administrator on the subscription. |
| `Setup.ps1` fails with AccessDenied (AWS) | Your AWS account needs rights to create IAM roles and policies, an S3 bucket and an OIDC identity provider. |
| AWS sign-in: "Failed to decode the verification code" | The code was pasted incompletely or belongs to another sign-in. Start the sign-in again and paste the code of the new link. |
| A run fails at `google-github-actions/auth` | `scripts/gcp/Setup.ps1` hasn't run for your environment (no `GCP_WORKLOAD_IDENTITY_PROVIDER`), or the provider is brand new: a new workload identity provider can take a few minutes. |
| Google sign-in: `invalid_grant` | The code was pasted incompletely, was used already, or belongs to another sign-in. Start the sign-in again. |
| The Google Cloud card says *not in benchmarkle yet* | benchmarkle's configured branch has no `research/config.gcp.schema.json` yet. Nothing to do on the appliance: the card turns on once it's merged. |
| AWS badge falls back to *not signed in* | The `aws login` session has expired: sign in again. The research runs don't depend on it. |
| Research fails writing to InfluxDB | From outside your network, `https://<public-name>/influx/health` must answer with a valid certificate. Check the environment's `INFLUX_URL`. |
| An ISO download stops with "curl exit code" | The connection dropped or the source stalled. Press the button again: it resumes where it stopped. |
| "Not enough free disk space" for an ISO | Delete an ISO you don't use, or enlarge the appliance's virtual disk (the file system grows by itself at the next boot). |
| Prism Central can't download an ISO | It must reach `http://<appliance>:8090/` from a private address (firewall, routing). Use the versioned URL from the page: an old version's URL answers 404 after an update. |
| Data lands in another InfluxDB | `BENCHMARKLE_REF` points at a branch that doesn't read `INFLUX_URL` (see the note under step 5). |
