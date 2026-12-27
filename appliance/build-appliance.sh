#!/usr/bin/env bash

set -euo pipefail

# Builds an OVA virtual appliance from Ubuntu cloud image and injects:
# - installer script + dashboards bundle
# - first-boot systemd unit to auto-run install on first boot

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUT_DIR="${ROOT_DIR}/dist"
WORK_DIR="$(mktemp -d /tmp/go-euc-appliance-XXXXXX)"
VIRT_CUSTOMIZE_LOG="${OUTPUT_DIR}/virt-customize.log"

UBUNTU_IMAGE_URL="${UBUNTU_IMAGE_URL:-https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img}"
GIT_SHA="${GITHUB_SHA:-local}"
BUILD_TS="$(date -u +%Y%m%d-%H%M%S)"
# Release stamp (/etc/go-euc/release, read by go-euc-release.py): the workflow passes the release tag, else "dev".
APPLIANCE_RELEASE="${APPLIANCE_RELEASE:-dev}"
[[ "${APPLIANCE_RELEASE}" =~ ^(v[0-9]+\.[0-9]+(\.[0-9]+)?|dev)$ ]] || { echo "APPLIANCE_RELEASE must be vX.Y or dev" >&2; exit 1; }
APPLIANCE_COMMIT="${APPLIANCE_COMMIT:-${GIT_SHA}}"
APPLIANCE_BUILT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
DISK_SIZE_GB="${DISK_SIZE_GB:-100}"
VHD_SUBFORMAT="${VHD_SUBFORMAT:-dynamic}"
BREAK_GLASS_USER="${BREAK_GLASS_USER:-recovery}"
# Build-time break-glass password: random per build unless supplied. First boot rotates it
# again per VM, so VMs deployed from the same image never share a recovery password.
BREAK_GLASS_PASSWORD="${BREAK_GLASS_PASSWORD:-$(python3 -c 'import secrets, string; a = string.ascii_letters + string.digits; print("".join(secrets.choice(a) for _ in range(20)))')}"
# Dashboard bundle used by the appliance's "Full Update" (CI points this at the Azure files container).
DASHBOARDS_ZIP_URL="${DASHBOARDS_ZIP_URL:-https://goeucartifacts4hiu9i.blob.core.windows.net/files/Dashboards.zip}"
BUILD_ID="${BUILD_TS}-${GIT_SHA:0:8}"
APPLIANCE_BASENAME="go-euc-appliance-${BUILD_ID}"
QCOW2_PATH="${WORK_DIR}/${APPLIANCE_BASENAME}.qcow2"
VMDK_PATH="${WORK_DIR}/${APPLIANCE_BASENAME}.vmdk"
VHD_PATH="${OUTPUT_DIR}/${APPLIANCE_BASENAME}.vhd"
OVF_PATH="${WORK_DIR}/${APPLIANCE_BASENAME}.ovf"
OVA_PATH="${OUTPUT_DIR}/${APPLIANCE_BASENAME}.ova"

cleanup() {
  rm -rf "${WORK_DIR}"
}
trap cleanup EXIT

mkdir -p "${OUTPUT_DIR}"

echo "Downloading base image..."
curl -fsSL "${UBUNTU_IMAGE_URL}" -o "${WORK_DIR}/base.img"

echo "Preparing appliance disk (${DISK_SIZE_GB}GB)..."
cp "${WORK_DIR}/base.img" "${QCOW2_PATH}"
qemu-img resize "${QCOW2_PATH}" "${DISK_SIZE_GB}G"

echo "Injecting installer and first-boot files..."
VIRT_CUSTOMIZE_ARGS=()
if [[ "${VIRT_CUSTOMIZE_DEBUG:-false}" == "true" ]]; then
  VIRT_CUSTOMIZE_ARGS+=("-v" "-x")
  echo "virt-customize debug enabled."
fi
if [[ "${VIRT_CUSTOMIZE_NO_NETWORK:-true}" == "true" ]]; then
  VIRT_CUSTOMIZE_ARGS+=("--no-network")
fi

mkdir -p "${OUTPUT_DIR}"

set -o pipefail
VIRT_CUSTOMIZE_CMD="virt-customize"
if [[ "${EUID}" -eq 0 ]]; then
  VIRT_CUSTOMIZE_CMD="virt-customize"
elif command -v sudo >/dev/null 2>&1 && [[ "${USE_SUDO_FOR_VIRT_CUSTOMIZE:-false}" == "true" ]]; then
  VIRT_CUSTOMIZE_CMD="sudo virt-customize"
fi

${VIRT_CUSTOMIZE_CMD} "${VIRT_CUSTOMIZE_ARGS[@]}" -a "${QCOW2_PATH}" \
  --run-command "mkdir -p /opt/go-euc-installer/scripts /opt/go-euc-installer/collectors /etc/go-euc /usr/local/bin /var/lib/go-euc /etc/systemd/system /etc/profile.d" \
  --run-command "id -u ${BREAK_GLASS_USER} >/dev/null 2>&1 || useradd -m -s /bin/bash ${BREAK_GLASS_USER}" \
  --run-command "echo '${BREAK_GLASS_USER}:${BREAK_GLASS_PASSWORD}' | chpasswd" \
  --run-command "echo '${DASHBOARDS_ZIP_URL}' > /etc/go-euc/dashboard-url && chmod 644 /etc/go-euc/dashboard-url" \
  --run-command "printf 'APPLIANCE_RELEASE=%s\nAPPLIANCE_COMMIT=%s\nAPPLIANCE_BUILT=%s\n' '${APPLIANCE_RELEASE}' '${APPLIANCE_COMMIT}' '${APPLIANCE_BUILT}' > /etc/go-euc/release && chmod 644 /etc/go-euc/release" \
  --run-command "usermod -aG sudo ${BREAK_GLASS_USER}" \
  --run-command "chage -d -1 ${BREAK_GLASS_USER}" \
  --run-command "cat >/etc/go-euc/break-glass.env <<'EOF'
BREAK_GLASS_USER=${BREAK_GLASS_USER}
BREAK_GLASS_PASSWORD=${BREAK_GLASS_PASSWORD}
BREAK_GLASS_ROTATED=false
EOF" \
  --run-command "chmod 600 /etc/go-euc/break-glass.env" \
  --run-command "cat >/etc/issue <<'EOF'
GO-EUC APPLIANCE - INITIALIZING

The appliance sets itself up on first boot; this screen then shows its address and login.
If setup is still running or failed, log in with break-glass account:
  username: ${BREAK_GLASS_USER}
  password: ${BREAK_GLASS_PASSWORD}

First-boot status:
  sudo systemctl status go-euc-firstboot.service
  sudo journalctl -u go-euc-firstboot.service -n 200 --no-pager
EOF" \
  --run-command "cat >/etc/netplan/01-go-euc-dhcp.yaml <<'EOF'
# GO-EUC appliance: DHCP on the wired interfaces (go-euc-change-ip <ip/prefix> switches to a static address).
network:
  version: 2
  ethernets:
    go-euc-en:
      match: {name: en*}
      dhcp4: true
      dhcp-identifier: mac
      optional: true
    go-euc-eth:
      match: {name: eth*}
      dhcp4: true
      dhcp-identifier: mac
      optional: true
EOF" \
  --run-command "chmod 600 /etc/netplan/01-go-euc-dhcp.yaml" \
  --run-command "cat >/etc/cloud/cloud.cfg.d/99-go-euc-network.cfg <<'EOF'
# GO-EUC appliance: the network is the appliance's own (DHCP from /etc/netplan/01-go-euc-dhcp.yaml, or the static
# address in /etc/go-euc/config.env). Without this, cloud-init writes 50-cloud-init.yaml where it finds a datasource
# (Nutanix, Proxmox, OVF properties), which netplan prefers, and asks DHCP again with a different client id.
network:
  config: disabled
EOF" \
  --copy-in "${ROOT_DIR}/scripts/step1_install_base.sh:/opt/go-euc-installer/scripts" \
  --copy-in "${ROOT_DIR}/Dashboards.zip:/opt/go-euc-installer" \
  --copy-in "${ROOT_DIR}/Telegraf:/opt/go-euc-installer" \
  --copy-in "${ROOT_DIR}/appliance/web:/opt/go-euc-installer" \
  --copy-in "${ROOT_DIR}/appliance/images.json:/opt/go-euc-installer" \
  --copy-in "${ROOT_DIR}/appliance/firstboot/go-euc-firstboot.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/firstboot/go-euc-firstboot.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/firstboot/config.env.example:/etc/go-euc" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-autogrow.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-autogrow.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-upgrade.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-appliance-update.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-upgrade.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-upgrade.timer:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-webfiles.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-webfiles.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-ensure-ssh.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-ensure-ssh.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-postsetup-cleanup.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-postsetup-cleanup.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-publish-telegraf-config.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-letsencrypt-deploy-hook.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-collector.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-local-access.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-grafana-dashboards.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-status.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-backup.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-restore.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-migrate.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-change-ip.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-address-changed.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-set-ports.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-grafana-url.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-public-url.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-set-hostname.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-benchmarkle.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-install-test-tools.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-research-claude.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-runner.sh:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/runner:/opt/go-euc-installer" \
  --copy-in "${ROOT_DIR}/appliance/iso:/opt/go-euc-installer" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-iso.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-iso-server.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-sso.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-tunnel.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-release.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-update-schedule.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-iso-server.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-tunnel-firewall.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-security-scan.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-security-scan.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-security-scan.timer:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-containers.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-backup.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-s3.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-claude-agent.py:/usr/local/bin" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-claude-analysis.socket:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-claude-analysis@.service:/etc/systemd/system" \
  --copy-in "${ROOT_DIR}/appliance/maintenance/go-euc-mcp.py:/usr/local/bin" \
  --run-command "ln -sf /usr/local/bin/go-euc-change-ip.sh /usr/local/bin/go-euc-change-ip" \
  --run-command "ln -sf /usr/local/bin/go-euc-address-changed.sh /etc/networkd-dispatcher/routable.d/50-go-euc-address-changed" \
  --run-command "ln -sf /usr/local/bin/go-euc-set-ports.sh /usr/local/bin/go-euc-set-ports" \
  --run-command "ln -sf /usr/local/bin/go-euc-set-hostname.sh /usr/local/bin/go-euc-set-hostname" \
  --run-command "ln -sf /usr/local/bin/go-euc-benchmarkle.py /usr/local/bin/go-euc-benchmarkle" \
  --run-command "ln -sf /usr/local/bin/go-euc-status.sh /usr/local/bin/go-euc-status" \
  --run-command "ln -sf /usr/local/bin/go-euc-migrate.py /usr/local/bin/go-euc-migrate" \
  --run-command "ln -sf /usr/local/bin/go-euc-iso.py /usr/local/bin/go-euc-iso" \
  --copy-in "${ROOT_DIR}/appliance/collectors:/opt/go-euc-installer" \
  --run-command "chmod 644 /opt/go-euc-installer/collectors/*.conf" \
  --run-command "chmod +x /usr/local/bin/go-euc-firstboot.sh /usr/local/bin/go-euc-autogrow.sh /usr/local/bin/go-euc-upgrade.sh /usr/local/bin/go-euc-appliance-update.sh /usr/local/bin/go-euc-webfiles.py /usr/local/bin/go-euc-ensure-ssh.sh /usr/local/bin/go-euc-postsetup-cleanup.sh /usr/local/bin/go-euc-publish-telegraf-config.sh /usr/local/bin/go-euc-letsencrypt-deploy-hook.sh /usr/local/bin/go-euc-collector.sh /usr/local/bin/go-euc-local-access.sh /usr/local/bin/go-euc-grafana-dashboards.py /usr/local/bin/go-euc-status.sh /usr/local/bin/go-euc-backup.sh /usr/local/bin/go-euc-restore.sh /usr/local/bin/go-euc-migrate.py /usr/local/bin/go-euc-change-ip.sh /usr/local/bin/go-euc-address-changed.sh /usr/local/bin/go-euc-set-ports.sh /usr/local/bin/go-euc-grafana-url.sh /usr/local/bin/go-euc-public-url.sh /usr/local/bin/go-euc-set-hostname.sh /usr/local/bin/go-euc-benchmarkle.py /usr/local/bin/go-euc-install-test-tools.sh /usr/local/bin/go-euc-research-claude.py /usr/local/bin/go-euc-runner.sh /usr/local/bin/go-euc-iso.py /usr/local/bin/go-euc-iso-server.py /usr/local/bin/go-euc-sso.py /usr/local/bin/go-euc-tunnel.py /usr/local/bin/go-euc-release.py /usr/local/bin/go-euc-update-schedule.py /usr/local/bin/go-euc-security-scan.py /usr/local/bin/go-euc-containers.py /usr/local/bin/go-euc-backup.py /usr/local/bin/go-euc-claude-agent.py /usr/local/bin/go-euc-mcp.py /usr/local/bin/go-euc-s3.py /opt/go-euc-installer/scripts/step1_install_base.sh" \
  --run-command "ln -sf /etc/systemd/system/go-euc-firstboot.service /etc/systemd/system/multi-user.target.wants/go-euc-firstboot.service" \
  --run-command "ln -sf /etc/systemd/system/go-euc-autogrow.service /etc/systemd/system/multi-user.target.wants/go-euc-autogrow.service" \
  --run-command "ln -sf /etc/systemd/system/go-euc-ensure-ssh.service /etc/systemd/system/multi-user.target.wants/go-euc-ensure-ssh.service" \
  --run-command "ln -sf /etc/systemd/system/go-euc-postsetup-cleanup.service /etc/systemd/system/multi-user.target.wants/go-euc-postsetup-cleanup.service" \
  --run-command "ln -sf /etc/systemd/system/go-euc-iso-server.service /etc/systemd/system/multi-user.target.wants/go-euc-iso-server.service" \
  --run-command "ln -sf /etc/systemd/system/go-euc-tunnel-firewall.service /etc/systemd/system/multi-user.target.wants/go-euc-tunnel-firewall.service" \
  --run-command "ln -sf /etc/systemd/system/go-euc-claude-analysis.socket /etc/systemd/system/multi-user.target.wants/go-euc-claude-analysis.socket" \
  --run-command "mkdir -p /etc/systemd/system/timers.target.wants" \
  --run-command "ln -sf /etc/systemd/system/go-euc-security-scan.timer /etc/systemd/system/timers.target.wants/go-euc-security-scan.timer" \
  --run-command "cat >/etc/cloud/cloud.cfg.d/99-go-euc-growpart.cfg <<'EOF'
growpart:
  mode: auto
  devices: ['/']
  ignore_growroot_disabled: false
resize_rootfs: true
EOF" \
  --run-command "# The OVA boots from a VMware Paravirtual SCSI controller: its driver must be in the initramfs.
grep -qx vmw_pvscsi /etc/initramfs-tools/modules || echo vmw_pvscsi >> /etc/initramfs-tools/modules" \
  --run-command "update-initramfs -u -k all" \
  --run-command "for i in /boot/initrd.img-*; do v=\"\${i#/boot/initrd.img-}\"; grep -q '/vmw_pvscsi\\.ko' \"/lib/modules/\$v/modules.builtin\" 2>/dev/null || lsinitramfs \"\$i\" | grep -q '/vmw_pvscsi\\.ko' || { echo \"vmw_pvscsi missing from \$i\" >&2; exit 1; }; done" \
  --run-command "truncate -s 0 /etc/machine-id" 2>&1 | tee "${VIRT_CUSTOMIZE_LOG}"

echo "Converting disk to VMDK for OVA..."
# The OVF gives the disk a VMware Paravirtual (pvscsi) controller. qemu-img has no pvscsi adapter type; the VMDK's
# adapter type is only a hint and vSphere attaches the disk to the controller the OVF names.
qemu-img convert -O vmdk -o adapter_type=lsilogic,subformat=streamOptimized "${QCOW2_PATH}" "${VMDK_PATH}"

echo "Converting disk to VHD for Hyper-V..."
case "${VHD_SUBFORMAT}" in
  dynamic|fixed)
    ;;
  *)
    echo "Unsupported VHD_SUBFORMAT='${VHD_SUBFORMAT}'. Use 'dynamic' or 'fixed'." >&2
    exit 1
    ;;
esac
qemu-img convert -O vpc -o "subformat=${VHD_SUBFORMAT}" "${QCOW2_PATH}" "${VHD_PATH}"

echo "Creating OVF descriptor..."
VMDK_SIZE_BYTES="$(wc -c < "${VMDK_PATH}" | tr -d ' ')"
cat > "${OVF_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1" xmlns:rasd="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData" xmlns:vssd="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_VirtualSystemSettingData" xmlns:vmw="http://www.vmware.com/schema/ovf">
  <References>
    <File ovf:id="file1" ovf:href="${APPLIANCE_BASENAME}.vmdk" ovf:size="${VMDK_SIZE_BYTES}"/>
  </References>
  <DiskSection>
    <Info>Virtual disk info</Info>
    <Disk ovf:diskId="vmdisk1" ovf:fileRef="file1" ovf:capacity="${DISK_SIZE_GB}" ovf:capacityAllocationUnits="byte * 2^30" ovf:format="http://www.vmware.com/interfaces/specifications/vmdk.html#streamOptimized"/>
  </DiskSection>
  <NetworkSection>
    <Info>Network info</Info>
    <Network ovf:name="VM Network">
      <Description>VM Network</Description>
    </Network>
  </NetworkSection>
  <VirtualSystem ovf:id="${APPLIANCE_BASENAME}">
    <Info>GO-EUC appliance</Info>
    <Name>${APPLIANCE_BASENAME}</Name>
    <OperatingSystemSection ovf:id="94">
      <Info>Ubuntu Linux (64-bit)</Info>
      <Description>Ubuntu Linux (64-bit)</Description>
    </OperatingSystemSection>
    <VirtualHardwareSection>
      <Info>Virtual hardware requirements</Info>
      <System>
        <vssd:ElementName>Virtual Hardware Family</vssd:ElementName>
        <vssd:InstanceID>0</vssd:InstanceID>
        <vssd:VirtualSystemIdentifier>${APPLIANCE_BASENAME}</vssd:VirtualSystemIdentifier>
        <vssd:VirtualSystemType>vmx-14</vssd:VirtualSystemType>
      </System>
      <Item>
        <rasd:AllocationUnits>hertz * 10^6</rasd:AllocationUnits>
        <rasd:Description>Number of Virtual CPUs</rasd:Description>
        <rasd:ElementName>2 virtual CPU(s)</rasd:ElementName>
        <rasd:InstanceID>1</rasd:InstanceID>
        <rasd:ResourceType>3</rasd:ResourceType>
        <rasd:VirtualQuantity>2</rasd:VirtualQuantity>
      </Item>
      <Item>
        <rasd:AllocationUnits>byte * 2^20</rasd:AllocationUnits>
        <rasd:Description>Memory Size</rasd:Description>
        <rasd:ElementName>4096MB of memory</rasd:ElementName>
        <rasd:InstanceID>2</rasd:InstanceID>
        <rasd:ResourceType>4</rasd:ResourceType>
        <rasd:VirtualQuantity>4096</rasd:VirtualQuantity>
      </Item>
      <Item>
        <rasd:AddressOnParent>0</rasd:AddressOnParent>
        <rasd:ElementName>Hard disk</rasd:ElementName>
        <rasd:HostResource>ovf:/disk/vmdisk1</rasd:HostResource>
        <rasd:InstanceID>3</rasd:InstanceID>
        <rasd:Parent>4</rasd:Parent>
        <rasd:ResourceType>17</rasd:ResourceType>
      </Item>
      <Item>
        <rasd:Description>VMware Paravirtual SCSI Controller</rasd:Description>
        <rasd:ElementName>SCSI Controller 0</rasd:ElementName>
        <rasd:InstanceID>4</rasd:InstanceID>
        <rasd:ResourceSubType>VirtualSCSI</rasd:ResourceSubType>
        <rasd:ResourceType>6</rasd:ResourceType>
      </Item>
      <Item>
        <rasd:AddressOnParent>7</rasd:AddressOnParent>
        <rasd:AutomaticAllocation>true</rasd:AutomaticAllocation>
        <rasd:Connection>VM Network</rasd:Connection>
        <rasd:Description>VMXNET3 Ethernet adapter</rasd:Description>
        <rasd:ElementName>Ethernet 1</rasd:ElementName>
        <rasd:InstanceID>5</rasd:InstanceID>
        <rasd:ResourceSubType>VmxNet3</rasd:ResourceSubType>
        <rasd:ResourceType>10</rasd:ResourceType>
      </Item>
    </VirtualHardwareSection>
  </VirtualSystem>
</Envelope>
EOF

echo "Packaging OVA..."
(
  cd "${WORK_DIR}"
  tar -cf "${OVA_PATH}" "$(basename "${OVF_PATH}")" "$(basename "${VMDK_PATH}")"
)

echo "Generating checksums..."
sha256sum "${OVA_PATH}" | tee "${OVA_PATH}.sha256"
sha256sum "${VHD_PATH}" | tee "${VHD_PATH}.sha256"

echo
echo "Build complete:"
echo "- ${OVA_PATH}"
echo "- ${OVA_PATH}.sha256"
echo "- ${VHD_PATH}"
echo "- ${VHD_PATH}.sha256"
