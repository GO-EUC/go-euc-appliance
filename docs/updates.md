# Updating the appliance

Three things keep an appliance current, a security scan tells you when it matters, and restore points let you go back. All of them are under **Maintenance** on the landing page.

| What | Updates | When |
|---|---|---|
| **Full appliance update** | Ubuntu packages, the containers (each to the newest image of its line, with a restore point first: see [Containers](#containers)), the dashboard bundle, the Telegraf package | when you click it, or on a schedule |
| **Containers** | only the containers, the same way | when you click *Update containers* |
| **Appliance release** | the above, **plus** the appliance's own scripts and pages from a newer GitHub release | when you click *Update appliance* |
| **Scheduled updates** | the full appliance update, in a maintenance window you pick, with a restart when an OS update needs one | daily, weekly or monthly |
| **Security scan** | nothing: it reports known vulnerabilities in the running containers' images, so you know when an update matters | daily, and when you click *Scan now* |
| **Backups** | nothing: restore points (data and container versions) to go back to, and exports to move to a new appliance | before every container update and release, and when you click |

New appliance releases are never installed by the schedule: that's always your click.

## Knowing when to update

The appliance knows its release (`/etc/go-euc/release`, stamped by the image build) and asks GitHub for the [latest release](https://github.com/GO-EUC/go-euc-appliance/releases) once every 6 hours (*Check now* asks at once). A banner at the top of the landing page appears when:

- **a newer appliance release exists**, or
- **benchmarkle supports a platform this appliance doesn't know** (for example a new on-prem hypervisor): the appliance compares benchmarkle's `research/config.<platform>.schema.json` files with the platforms it supports.

Either way, Testing and the Research Builder may not work as expected until the appliance is updated. When no appliance release supports benchmarkle's new platform yet, the banner says so and offers no update.

A development build (stamped `dev`) is offered a release published after it was built. An appliance without a stamp (hand-patched) is never offered one, so it can't be downgraded by mistake.

## What *Update appliance* does

It runs in the background (systemd unit `go-euc-release-install`); Activity shows its output. In order:

1. **Full appliance update** (as above). If it fails, nothing else changes.
2. **Download** the release's source from GitHub, only for a published release (not a draft or pre-release), and check it is the commit of that release's tag.
3. **Back up:** a restore point (data and container versions, see [Backups](#backups)), and every file it is about to replace, to `/var/backups/go-euc/release-<from>-<time>/`. Without a restore point (no disk space) it stops here.
4. **Install** exactly the files the image build installs (the `--copy-in` list of `appliance/build-appliance.sh`), with the build's links. The dashboard bundle and Telegraf come from step 1.
5. **Pages:** the landing page (from the release's `go-euc-firstboot.sh`), its assets and the Research Builder.
6. **Configuration:** the idempotent steps that bring an older appliance's settings in line: the nginx allow-lists (`go-euc-local-access.sh`) and the sign-in page, Google sign-in, nginx and Grafana (`go-euc-sso.py apply`, which also moves a v5.0 Google sign-in to the sign-in relay). Your settings, certificates, passwords and data are kept.
7. **Services:** `systemd` reloads, a service or timer the release adds is enabled (a timer starts at once), the appliance's services restart, and the runner image is rebuilt when its Dockerfile changed (a registered runner restarts).
8. **Stamp** `/etc/go-euc/release` with the new release.
9. **Containers** onto the release's image lines (a release can move a line, for example to a new Grafana major), with the restore point of step 3.

**If any step from 4 to 8 fails**, every backed-up file is put back and the services restart, so the appliance stays on its previous release. The backup stays for you to inspect. To go back later, restore the release's restore point in *Backups*: it puts back the data, the container versions and the appliance files of before the release.

Avoid updating while a research runs: the full update can restart Docker, and with it the runner. A restart needed by an OS update is reported, not done; restart when convenient.

## Containers

*Maintenance → Containers* lists each container, the line it follows, the image it runs (with its exact version where the image says) and whether its line has a newer image. *Check for updates* asks Docker Hub (nothing is downloaded); *Update containers* updates them. The full appliance update, and so the schedule, does the same.

Each image follows a **line**: the newest release within a version the appliance is made for. Inside a major version these projects stay compatible, so the appliance takes their security fixes as they come; a new major can break things without the container failing (InfluxDB 3 has no Flux, a Grafana major can break dashboards), so a new appliance release moves those lines.

| Container | Follows | Image |
|---|---|---|
| InfluxDB | newest 2.x, Alpine (the appliance relies on InfluxDB 2) | `influxdb:2-alpine` |
| Grafana | newest 13.x | `grafana/grafana:13.<newest>` |
| GO-EUC Web | latest | `goeuc/webserver:latest` |
| S3 storage (Garage) | newest 2.x | `dxflrs/garage:v2.<newest>` |
| S3 file browser (s3manager) | newest 0.x | `cloudlena/s3manager:v0.<newest>` |
| Portainer | LTS | `portainer/portainer-ce:lts` |
| nginx | newest, Alpine | `nginx:alpine` |
| Cloudflare tunnel | latest | `cloudflare/cloudflared:latest` |
| Telegraf (collectors) | newest 1.x, Alpine | `telegraf:1.<newest>-alpine` |

The lines are in `appliance/images.json` (installed as `/opt/go-euc-installer/images.json`). Trivy, the scanner, isn't a line: it stays pinned by digest and moves with releases.

**An update**, in order:

1. Asks Docker Hub what each line points to now and compares it with the image each container runs. Nothing changed: done.
2. Makes a **restore point** (see [Backups](#backups)). When it can't (no disk space), nothing is changed.
3. Per container, one at a time (nginx after the containers it proxies to): keeps the current image (tagged `goeuc-rollback/<container>:previous`), downloads the new one, starts the container on it and waits until it is **healthy**: running, not restarting, and its health check answering (InfluxDB `/health`, Grafana `/api/health`, Portainer, `nginx -t`), three times in a row.
4. A container that isn't healthy within 4 minutes is **rolled back**: its previous image, and for InfluxDB, Grafana and Portainer their data from the restore point (a new version may have converted it). That version is then skipped until its line has a newer one.
5. Runs the security scan for the new images, when the daily scan is on.

Activity shows the update and its result (also one the schedule ran), and the system log has a line per update (`journalctl -t go-euc-containers`). The tunnel and the collectors start on the image the update chose; when they aren't set up, the update only notes it.

## Backups

*Maintenance → Backups* lists every backup on the appliance with when and why it was made, what it holds and its size, and the disk space left. Three kinds:

| Kind | Holds | Made | Restoring it |
|---|---|---|---|
| **Restore point** | InfluxDB's data (with its users and tokens), Grafana's database and plugins, Portainer's data, and the container versions that ran | before every container update and appliance release (the newest 5 of those are kept), and with *Make a restore point* (kept until you delete it) | on this appliance only: the data back exactly as it was, and optionally the container versions (and, for one made before a release, the appliance files) |
| **Export** | every InfluxDB bucket as line protocol, collector settings, Grafana's database (`go-euc-backup.sh`) | with *Export for a new appliance* | *Import* adds the points to this appliance's buckets of the same name and restores the collector settings, optionally Grafana: made for moving to a new appliance |
| **Appliance files** | the scripts and pages an appliance release replaced | by *Update appliance* | *Put back*: the appliance's scripts and pages of before that release; data and containers stay |

- **S3 storage isn't in any of them:** its objects can be far larger than the rest. Copy what you want to keep with an S3 client ([S3 storage](s3-storage.md#good-to-know)).
- **Making a restore point** pauses InfluxDB, Grafana and Portainer for the copy (a few seconds; nothing restarts), so each copy is consistent.
- **Restoring a restore point** first makes a restore point of how things are now, so a restore can be undone. You choose: *data and versions* (exactly as it was; the versions you leave are skipped by updates until newer ones come out) or *only the data* (the containers stay on their current versions). Data written since is lost.
- **Download** any backup: a restore point comes as one `.tar`, an export as its `.tar.gz`. A backup holds the appliance's data and secrets (InfluxDB's tokens, collector passwords): each download is logged with who asked (`journalctl -t go-euc-backup`), and the file is yours to keep private.
- **Upload a backup**: an export from another appliance (then *Import* it), or a restore point that was downloaded from this appliance. A restore point from another appliance is refused: its InfluxDB tokens belong to that appliance; use an export.
- One step at a time: an update, restore point, export or restore waits for the one running (Activity shows it).

Files: `/var/backups/go-euc/restore-points/<id>/` (`manifest.json` and a `.tar.gz` per container), `/var/backups/go-euc/go-euc-backup-*.tar.gz` (exports) and `release-*/` (appliance files), all root-only. Backend `go-euc-backup.py` (`/api/backups`) and `go-euc-containers.py` (`/api/containers`); the background step runs as `go-euc-maintenance-job`, its log in `/var/lib/go-euc/backups/job.log`.

## Scheduled updates

*Maintenance → Scheduled updates*: daily, weekly (pick the day) or monthly (day 1-28), and a window of at least an hour, in the appliance's local time.

- The update starts at a random moment in the first half of the window, so the second half is left to finish.
- With *Restart when an OS update needs it*, the appliance restarts only while the window is still open.
- A window is skipped while this appliance's self-hosted runner is running a job, and a missed window (appliance off) isn't caught up later.
- The schedule replaces the older daily container-only timer (`go-euc-upgrade.timer`, switched off while a schedule is on).

Settings: `UPDATE_SCHEDULE_*` in `/etc/go-euc/config.env`; units `go-euc-scheduled-update.timer` and `.service`; log `/var/log/go-euc-scheduled-update.log`.

## New appliance instead of an update

Moving to a fresh appliance is still possible, and the way to go after a long gap or between major releases: [Switching appliances](switching-appliances.md).

## From the command line

```bash
sudo go-euc-release.py status            # this release, the latest, whether an update is offered
sudo go-euc-release.py check             # ask GitHub again now
sudo go-euc-release.py install           # update to the latest release (follow: status, or Activity)
sudo go-euc-update-schedule.py status    # the schedule, next window, last run
sudo go-euc-appliance-update.sh          # the full appliance update only
sudo go-euc-containers.py check          # what each container's line has now (asks Docker Hub, downloads nothing)
sudo go-euc-containers.py update         # update the containers (restore point first, rollback when unhealthy)
sudo go-euc-backup.py list               # every backup, as JSON
sudo go-euc-backup.py create             # make a restore point
sudo go-euc-backup.py restore <id> [--data-only]   # put a restore point back (or --with-grafana for an export)
```

## Security scan

*Maintenance → Security scan* checks the images of the running containers (InfluxDB, Grafana, nginx, Portainer, GO-EUC Web, the Telegraf collectors, the tunnel's cloudflared, the runner) for known vulnerabilities with [Trivy](https://trivy.dev). It runs every day at a random moment between 03:00 and 06:00 (a missed day is caught up after the next boot), and when you click *Scan now*. You can switch the daily scan off on the card.

The card shows, per image, the critical, high, and medium and low findings, how many of them have a fix, and whether the image's base OS is end of life; a fold-out per image lists the critical and high findings with the version that fixes them. The badge turns red for a critical finding with a fix or an end-of-life OS. Activity shows the scan's result (also for a daily scan that ran while the page was closed), and the system log has a line per scan (`journalctl -t go-euc-security-scan`).

**What to do with a finding.** The scan only reports; it never changes a container.

- **With a fix:** it goes away with the container update once upstream publishes an image with the fix; each container follows the newest image of its line (see [Containers](#containers)), so most fixes arrive within days without an appliance release.
- **With a fix only in a newer major version** (or an end-of-life OS): that version comes with a new appliance release, which moves the line. Until then the finding stays.
- **Without a fix:** nothing to update to yet; most of these are in libraries the application doesn't use that way.

How it works: each image is copied with `docker save` to a temporary file under `/var/tmp`, and Trivy's own container (pinned by digest) scans that file read-only. It gets no Docker socket, so the scanner can't reach the containers. Trivy's vulnerability database (about 2 GB) is kept in the Docker volume `goeuc-trivy-cache` and refreshed by each scan; a scan needs about 5 GB free and takes about a minute. Backend `go-euc-security-scan.py` (`/api/security-scan`), units `go-euc-security-scan.service` and `.timer`, setting `SECURITY_SCAN_ENABLED` in `/etc/go-euc/config.env`, last result in `/var/lib/go-euc/security-scan/result.json`.

The repository runs the same scanner in CI on the images of the appliance's lines: see [Development → Security scan](development.md#security-scan).
