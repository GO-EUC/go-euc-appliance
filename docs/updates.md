# Updating the appliance

Three things keep an appliance current. All three are under **Maintenance** on the landing page.

| What | Updates | When |
|---|---|---|
| **Full appliance update** | Ubuntu packages, the pinned container images (InfluxDB, Grafana, Portainer, GO-EUC Web, nginx, collectors), the dashboard bundle, the Telegraf package | when you click it, or on a schedule |
| **Appliance release** | the above, **plus** the appliance's own scripts and pages from a newer GitHub release | when you click *Update appliance* |
| **Scheduled updates** | the full appliance update, in a maintenance window you pick, with a restart when an OS update needs one | daily, weekly or monthly |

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
3. **Back up** every file it is about to replace, to `/var/backups/go-euc/release-<from>-<time>/`.
4. **Install** exactly the files the image build installs (the `--copy-in` list of `appliance/build-appliance.sh`), with the build's links. The dashboard bundle and Telegraf come from step 1.
5. **Pages:** the landing page (from the release's `go-euc-firstboot.sh`), its assets and the Research Builder.
6. **Configuration:** the idempotent steps that bring an older appliance's settings in line: the nginx allow-lists (`go-euc-local-access.sh`) and the sign-in page, Google sign-in, nginx and Grafana (`go-euc-sso.py apply`, which also moves a v5.0 Google sign-in to the sign-in relay). Your settings, certificates, passwords and data are kept.
7. **Services:** `systemd` reloads, a service the release adds is enabled, the appliance's services restart, and the runner image is rebuilt when its Dockerfile changed (a registered runner restarts).
8. **Stamp** `/etc/go-euc/release` with the new release.

**If any step from 4 on fails**, every backed-up file is put back and the services restart, so the appliance stays on its previous release. The backup stays for you to inspect.

Avoid updating while a research runs: the full update can restart Docker, and with it the runner. A restart needed by an OS update is reported, not done; restart when convenient.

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
```
