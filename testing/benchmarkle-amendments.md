# benchmarkle amendments found while testing the appliance

Changes that GO-EUC/benchmarkle needs, found by the appliance's tests. The appliance never changes benchmarkle's code
(it only adds variables and secrets to the repository), so each item is written up here for benchmarkle's maintainers.

## 1. Windows Server 2025 image build: Windows setup fails with 0x80070103 - 0x40031 (open)

**Found:** 2026-12-02, the first Nutanix CE run from the appliance: Research workflow run
[46862269447](https://github.com/GO-EUC/benchmarkle/actions/runs/46862269447),
`research/nutanix-environment-test.json`, benchmarkle `main` at `09ee85d` (PR #6). Nutanix CE 2.1 (AOS 6.8.1) with
Prism Central, the Windows Server 2025 evaluation ISO (`26100.1742…SERVER_EVAL_x64FRE_en-us.iso`) and Nutanix VirtIO
1.2.5 (`Nutanix-VirtIO-1.2.5.iso` from `download.nutanix.com`), both served by the appliance.

**Symptom:** the `image` job builds `windows-server-2025`. Prism Central creates both ISO images and Packer boots the
build VM `go-packer-windows-server-2025`, but Windows Setup stops with *"Windows installation encountered an unexpected
error. Error code: 0x80070103 - 0x40031"*. The dialog waits for a click, so Packer waits for WinRM until its
`winrm_timeout` (2 h) and the job then fails.

**Likely cause: the Server 2025 template hands Windows setup the same drivers twice.**
`packer/nutanix/windows-server-2025/variables.pkr.hcl` sets `virtio_driver_paths` to both
`Windows Server 2025\x64` and `Windows Server 2022\x64` (on D:, E: and F:). The answer file puts every path in
`Microsoft-Windows-PnpCustomizationsWinPE` / `DriverPaths`, which loads **every path that exists**, not the first one;
the 2022 folder was meant as a fallback for older VirtIO ISOs without a 2025 folder. VirtIO 1.2.5 has both folders,
with driver packages of the same names and the same version but different binaries:

| Folder on Nutanix-VirtIO-1.2.5.iso | INF files | DriverVer | `vioscsi.sys` (SHA-1, first 12) | `netkvm.sys` |
|---|---|---|---|---|
| `Windows Server 2025\x64` | balloon, fwcfg, netkvm, vioscsi | 05/29/2025, 1.2.5.2 | `b2bd3b31565d` | `bfecdbc2fa7e` |
| `Windows Server 2022\x64` | balloon, fwcfg, netkvm, vioscsi | 05/29/2025, 1.2.5.2 | `ed687e19f33a` | `7c2a125b3404` |

Setup stages both into the offline image; `0x80070103` is the error Windows gives when a driver package is not
applicable because the same or a better one is already there. The other templates load exactly one folder each
(`windows-server-2022`: `Windows Server 2022\x64`; `windows-desktop-11`: `Windows 11\x64`), which is why only Server
2025 is affected. Not yet proven: the build VM's `X:\Windows\Panther\setuperr.log` would confirm it (below).

**Proposed change in benchmarkle (Packer template only):** let the Server 2025 build load one folder.
`packer/nutanix/windows-server-2025/variables.pkr.hcl`, `virtio_driver_paths` default:

```hcl
default = [
  "D:\\Windows Server 2025\\x64",
  "E:\\Windows Server 2025\\x64",
  "F:\\Windows Server 2025\\x64",
]
```

Every Nutanix VirtIO 1.2.x ISO checked so far has the 2025 folder (1.2.5 verified). If older ISOs must keep working,
the fallback can't be a second `DriverPaths` entry; it has to be chosen before setup (for example a variable set by
`scripts/nutanix/Initialize-Image.ps1` after reading the ISO, or a documented minimum VirtIO version). Update the
comment in the variable and the *Setup: no disk found* row of `packer/README.md` to match.

**How to confirm before changing it:** while the failed build VM is still on screen in Prism Central (Packer deletes
it when the job ends or is cancelled), press **Shift+F10** in its console and run
`type X:\Windows\Panther\setuperr.log` (or `notepad` it). Lines about `vioscsi`, `netkvm`, `balloon` or `fwcfg`
being added twice, or *DriverPackage* / *PnP* errors, confirm the cause.

**Interim option without a code change (untested):** point `NUTANIX_VIRTIO_ISO` at a Nutanix VirtIO ISO that has no
`Windows Server 2025` folder, so only the 2022 path exists and Server 2025 is installed with the 2022 drivers (the
fallback the template intends). That is a variable change only, but whether such a 1.2.x ISO still exists for
download, and whether Server 2025 runs well on the 2022 drivers, is not checked.

**Outcome of that run:** cancelled at 11:12 UTC while the image job waited for WinRM (cleanup job: success; no
research VM was deployed). The cancel left the powered-off build VM `go-packer-windows-server-2025` and its
answer-file image `packer2014363936.iso` in Prism Central: benchmarkle's own open point (*a build VM left by an
aborted image build is not swept by the janitor*). Delete both in Prism Central before the next build. The ISO images
Prism Central created from the appliance (`windows_server_2025.iso`, `nutanix_virtio.iso`) can stay: the Packer plugin
reuses them while name and URL match. The build VM's disk may still hold Windows setup's logs
(`$WINDOWS.~BT\Sources\Panther` on its system disk), which would also confirm the cause.

**Appliance side:** nothing to change. The ISOs were served and downloaded by Prism Central as designed (versioned
URLs on port 8090), the runner picked up the job, and `Setup.ps1`'s checks passed.
