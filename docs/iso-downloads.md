# Installation ISO downloads

benchmarkle builds its Nutanix CE images from installation ISOs that Prism Central downloads from the appliance. The landing page's **On-Prem Providers → Installation ISOs** card puts them on the appliance. This page explains where the downloads come from, why they need no sign-in, what the appliance does with them, and how to update a link when Microsoft or Nutanix publishes a new release.

For using the card, see [Testing with benchmarkle → Installation ISOs](testing-with-benchmarkle.md#installation-isos).

## Where the ISOs come from

| Slot | Stored as | Button | Source |
|---|---|---|---|
| Windows Server 2022 | `windows_server_2022.iso` | *Download evaluation* | Microsoft Evaluation Center, en-US, 180 days |
| Windows Server 2025 | `windows_server_2025.iso` | *Download evaluation* | Microsoft Evaluation Center, en-US, 180 days |
| Windows 11 | `windows_11.iso` | *Download evaluation* | Microsoft Evaluation Center, Windows 11 Enterprise, en-US, 90 days |
| Nutanix VirtIO drivers | `nutanix_virtio.iso` | *Download from Nutanix* | `download.nutanix.com` |

Every slot also takes **Paste a link** (any http(s) link to an ISO) and **Upload** (from the browser).

### Microsoft's evaluation ISOs: no portal needed

The [Evaluation Center](https://www.microsoft.com/en-us/evalcenter/) pages ask for your name, company and email before they show the download buttons. That form is only a step on the page. The buttons themselves are fixed Microsoft redirect links of the form `https://go.microsoft.com/fwlink/?linkid=<id>&clcid=0x409&culture=en-us&country=us`. They lead to a public file on `software-static.download.prss.microsoft.com`, with no sign-in, cookie or session. The appliance uses these links directly.

The appliance can't find new links by itself: the Evaluation Center pages refuse scripted requests (HTTP 403). So the links are kept in a small catalogue in this repository (below), and a maintainer updates it when Microsoft publishes a new release. Microsoft gives each release a new link ID: Windows 11 24H2 was `2289031`, 25H2 is `2334167`.

Skipping the form doesn't change the terms: the files are Microsoft's evaluation media under its evaluation licence (Windows Server 180 days, Windows 11 Enterprise 90 days), which suits short-lived benchmark VMs.

### The Nutanix VirtIO ISO: a public file behind a login-only page

Nutanix publishes the VirtIO ISO at `https://download.nutanix.com/virtIO/<version>/Nutanix-VirtIO-<version>.iso`, without a login. Only the page that lists the link needs one. To find it, sign in at [my.nutanix.com](https://my.nutanix.com/), select **Community Edition**, and open the Community Edition download thread. It lists the VirtIO ISO next to the x64 and x86 `.msi` installers; only the `.iso` is any use here.

benchmarkle's Packer templates need Nutanix's own layout. Windows setup loads its drivers from `Windows Server 2022\x64`, `Windows Server 2025\x64` or `Windows 11\x64`, and the first logon installs `Nutanix-VirtIO*.msi` from the root of the ISO. VirtIO 1.2.5 has all of these. The public Fedora `virtio-win` ISO uses other folder names (`vioscsi\2k25\amd64`), so Windows setup would find no disk with it.

## The catalogue

[`appliance/iso/catalogue.json`](../appliance/iso/catalogue.json) holds one entry per slot:

```json
"windows_11": {
  "release": "Windows 11 Enterprise 25H2 evaluation (90 days)",
  "url": "https://go.microsoft.com/fwlink/?linkid=2334167&clcid=0x409&culture=en-us&country=us"
}
```

- **Read from `main`:** appliances fetch `https://raw.githubusercontent.com/GO-EUC/go-euc-appliance/main/appliance/iso/catalogue.json`, so a changed link reaches every appliance without a new appliance release.
- **Caching:** the result is cached for 6 hours in `/var/lib/go-euc/iso-work/catalogue.json`. A failed fetch is cached for 6 hours too, so an appliance without internet access doesn't wait on every page load.
- **Fallback:** when `main` can't be read, the appliance uses its last good copy, else the copy built into the image (`/opt/go-euc-installer/iso/catalogue.json`). `sudo go-euc-iso status </dev/null` reports which one is in use (`"catalogue"`).
- **Allowed hosts:** only `https` links are accepted. Windows slots must point at a `microsoft.com` host and the VirtIO slot at `download.nutanix.com`; any other entry is ignored. So a mistake in the file can't send appliances to an arbitrary site.
- **`release`:** shown on the card. A changed `release` also counts as an update for appliances that downloaded the previous one (see [Update checks](#update-checks)).

## Updating a link

Do this when Microsoft releases a new Windows version, or Nutanix a new VirtIO version.

1. **Find the new link.**
   - **Windows:** open the Evaluation Center page ([Windows Server 2022](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2022), [Windows Server 2025](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2025), [Windows 11 Enterprise](https://www.microsoft.com/en-us/evalcenter/download-windows-11-enterprise)) and fill in the form. Under *ISO downloads*, right-click the **64-bit edition, English (United States)** link and copy it. It is a `go.microsoft.com/fwlink/?linkid=…` link.
   - **VirtIO:** my.nutanix.com → Community Edition → the download thread → copy the VirtIO **ISO** link.
2. **Check that it resolves to the right file.** From a terminal:

   ```bash
   curl -sIL '<link>' | grep -i -E '^(HTTP|location|content-length|etag|last-modified)'
   ```

   The last answer must be `200` and the file name must make sense: Windows ends in `_en-us.iso`, with `SERVER_EVAL` or `CLIENTENTERPRISEEVAL` in the name. The size must be about 4 to 8 GB for Windows, or about 170 MB for VirtIO. The appliance rejects a Windows file outside 1 to 16 GB, and a VirtIO file outside 10 MB to 4 GB.
3. **VirtIO only: check the layout.** Download the ISO and list it, for example on macOS with `hdiutil attach -readonly -nobrowse -mountpoint /tmp/virtio Nutanix-VirtIO-<version>.iso`, then `ls /tmp/virtio`. It needs `Windows Server 2022/x64`, `Windows Server 2025/x64`, `Windows 11/x64` and `Nutanix-VirtIO-<version>-x64.msi`. If the folder names changed, benchmarkle's `virtio_driver_paths` must change too.
4. **Edit `catalogue.json`:** the new `url`, and a new `release` name.
5. **Get it onto `main`** through the usual pull request. No appliance release is needed. Within 6 hours (the cache), every appliance offers *Update* for that ISO. *Check for updates* on the card does the check at once, but only after the cache has expired. To pick up the change sooner on one appliance, remove the cache first: `sudo rm /var/lib/go-euc/iso-work/catalogue.json`.

If Microsoft retires a link ID without notice, the card shows *Couldn't check for updates* for that ISO, and new downloads fail with the link's HTTP error. The fix is the same: steps 1 to 5.

## What the appliance does with a download

The backend is `go-euc-iso` (`appliance/maintenance/go-euc-iso.py`), called by the landing page through `/api/iso/...`.

1. **Resolve the link:** a HEAD request that follows the redirects. A server that refuses HEAD gets a 1-byte ranged GET instead. This gives the final file name, size, ETag and Last-Modified.
2. **Check the size** against the slot's range, and the free disk space: the file plus 2 GB must fit.
3. **Download in the background**, as a systemd unit `go-euc-iso-<slot>`. It uses `curl` with retries and resume, into `/var/lib/go-euc/iso-work/<slot>.part` (root-only). If the download is interrupted, pressing the button again resumes it.
4. **Check the file:** its size must match, and it must be an ISO image (the ISO 9660 descriptor `CD001` at byte 32769). Otherwise the job fails and the partial file is removed.
5. **Compute its SHA-256**, shown on the card.
6. **Publish it:** an atomic rename to `/var/lib/go-euc/iso/<slot>.iso`, with `meta/<slot>.json` (source, release, size, SHA-256, version). The previous file stays in use until this moment.
7. **Serve it:** `go-euc-iso-server` serves it on port 8090 at `http://<appliance>:8090/<version>/<slot>.iso`, where `<version>` is the first 12 characters of the SHA-256. The Nutanix Packer plugin reuses an image while its name and URL match, so a new version's new URL makes Prism Central fetch the new file. The old version's URL then answers 404.

Uploads from the browser arrive in 16 MB chunks, each sent with its offset, so a stopped upload resumes when you choose the same file again. They go through the same checks from step 4.

Each slot keeps its job log in `/var/lib/go-euc/iso-work/<slot>.log`, also shown in Activity.

## Update checks

Once a day, when the landing page is opened, and whenever *Check for updates* is pressed, the appliance resolves each downloaded ISO's link again. This uses HEAD requests only; nothing is downloaded. An update is offered when:

- the catalogue's `release` for that slot differs from the downloaded one (a new release), or
- the link now leads to another file name, or
- the file's ETag or size changed (Microsoft or Nutanix refreshed the file behind the same link).

For a pasted link, the same file checks apply to that link. Uploaded ISOs can't be checked: upload the newer file. *Update* downloads the new file through the same steps.

## From the command line

```bash
sudo go-euc-iso status </dev/null
echo '{"slot": "windows_11"}' | sudo go-euc-iso download                   # from the catalogue
echo '{"slot": "nutanix_virtio", "url": "https://..."}' | sudo go-euc-iso download
sudo go-euc-iso check-updates </dev/null
sudo tail -f /var/lib/go-euc/iso-work/windows_11.log
```

## Known files (2026-12-02)

What the catalogue's links led to when they were added, with the SHA-256 the appliance computed after downloading. These hashes come from the appliance, not from Microsoft or Nutanix.

| Slot | Link | File | Size (bytes) | SHA-256 |
|---|---|---|---|---|
| Windows Server 2022 | `fwlink/p/?LinkID=2195280` | `SERVER_EVAL_x64FRE_en-us.iso` | 5044094976 | `3e4fa6d8507b554856fc9ca6079cc402df11a8b79344871669f0251535255325` |
| Windows Server 2025 | `fwlink/?linkid=2293312` | `26100.1742.240906-0331.ge_release_svc_refresh_SERVER_EVAL_x64FRE_en-us.iso` | 6014152704 | `d0ef4502e350e3c6c53c15b1b3020d38a5ded011bf04998e950720ac8579b23d` |
| Windows 11 | `fwlink/?linkid=2334167` | `26200.6584.250915-1905.25h2_ge_release_svc_refresh_CLIENTENTERPRISEEVAL_OEMRET_x64FRE_en-us.iso` | 7092807680 | `a61adeab895ef5a4db436e0a7011c92a2ff17bb0357f58b13bbc4062e535e7b9` |
| Nutanix VirtIO | `download.nutanix.com/virtIO/1.2.5/Nutanix-VirtIO-1.2.5.iso` | `Nutanix-VirtIO-1.2.5.iso` | 171743232 | `a65bd671c5618110d9d3fda31bd207fdff0226343c23b00fa19b57950a9fa6c0` |
