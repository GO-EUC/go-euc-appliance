// GO-EUC appliance: Research Builder.
// A guided editor for GO-EUC/benchmarkle research files, based on its guides (docs/designing-a-research.md and, per
// cloud, docs/<cloud>/README.md, test-scenario-catalogue.md and framework-limits.md). A research runs on one cloud:
// Azure (research.cloud missing or "azure"), AWS EC2 (research.cloud "aws"), Google Compute Engine (research.cloud
// "gcp") or on-prem Nutanix CE ("nutanix"), VMware vSphere ("vsphere") or Proxmox VE ("proxmox"). A platform is offered when the appliance says benchmarkle
// has it (builder-context clouds.<cloud>.available).
// It talks to /api/benchmarkle/* on the appliance, which holds the GitHub token and the cloud sign-ins. The draft
// lives in this browser (localStorage).
'use strict';

const API = '/api/benchmarkle/';
const STORE = 'goeuc-research-builder-draft';
const SETUP_MIN = 50; // estimate per attempt besides OBUX: provision, configure (Windows Update, reboots), destroy
const JOB_LIMIT_MIN = 300; // research.yml: timeout of one scenario job, all attempts included
const STEPS = ['Start', 'Question', 'Fixed settings', 'What varies', 'Scenarios', 'Sample & time', 'Check', 'Submit'];

// Scenario settings per cloud: label, kind, what InfluxDB records (null = not recorded), notes from the guides.
// Keys with a dot are nested blocks in the file (obux.email = defaults.obux.email); the draft keeps them flat.
const OBUX_SETTINGS = {
  'obux.timeout_minutes': { label: 'OBUX timeout (min)', kind: 'int', min: 10, max: 240, rec: null, note: 'Not recorded.' },
  'obux.email': { label: 'OBUX contact email', kind: 'text', rec: null, note: '' },
};
const AZURE = {
  label: 'Azure',
  settings: Object.assign({
    location: { label: 'Location', kind: 'location', rec: null, note: 'Not recorded in InfluxDB: put it in the scenario name. When only the region differs, the summary has no focus.' },
    vm_size: { label: 'VM size', kind: 'text', rec: 'tag sku', note: 'The analysis adds CPU and memory metrics when the size differs. Sizes have different disk caps, which changes storage results too.' },
    image_publisher: { label: 'Image publisher', kind: 'text', rec: null, note: 'Not recorded: only image_sku is. Server images (MicrosoftWindowsServer) are untested as a desktop.' },
    image_offer: { label: 'Image offer', kind: 'text', rec: null, note: 'Not recorded, but a different image_sku is enough for the analysis.' },
    image_sku: { label: 'Image SKU', kind: 'text', rec: 'tag image_sku', note: 'Updates are installed during configure: you compare release plus today\'s updates. Run it in one go.' },
    image_version: { label: 'Image version', kind: 'text', rec: null, note: 'Not recorded, and every scenario installs the current updates, so patch-level differences mostly disappear (catalogue 1.6).' },
    os_disk_type: { label: 'OS disk type', kind: 'enum', rec: 'tag disk_sku', note: '' },
    os_disk_size_gb: { label: 'OS disk size (GB)', kind: 'int', min: 128, max: 4095, rec: 'tag disk_size', note: 'Disks come in size tiers (P10 128, P15 256, P20 512, P30 1024, P40 2048, P50 4096 GiB). Test on tier boundaries.' },
    os_disk_caching: { label: 'Disk caching', kind: 'enum', rec: null, note: 'Not recorded: the analysis compares every metric, but the summary has no focus and the scenario name is the only label.' },
    os_disk_placement: { label: 'Ephemeral placement', kind: 'enum', rec: 'disk_sku = Ephemeral_<placement>', note: 'Ephemeral needs Standard_LRS, ReadOnly caching, a VM size with a local disk and a size that fits it.' },
    vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: 'number of VMs', note: 'Varying vm_count is a sample-size pilot (catalogue 6.4); the summary then has no focus.' },
  }, OBUX_SETTINGS),
  fixed: ['location', 'vm_size', 'image_publisher', 'image_offer', 'image_sku', 'image_version', 'os_disk_type',
    'os_disk_size_gb', 'os_disk_caching', 'os_disk_placement', 'vm_count', 'obux.timeout_minutes', 'obux.email'],
  vary: ['image_sku', 'image_offer', 'image_publisher', 'image_version', 'vm_size', 'os_disk_type', 'os_disk_size_gb',
    'os_disk_caching', 'os_disk_placement', 'location', 'vm_count'],
  unrecorded: new Set(['location', 'image_publisher', 'image_offer', 'image_version', 'os_disk_caching', 'obux.timeout_minutes']),
  // Recorded settings that give the analysis summary a focus (framework-limits.md, Analysis): every research compares
  // disk, CPU and memory, but when only other settings differ the summary has no focus.
  focus: new Set(['os_disk_type', 'os_disk_size_gb', 'vm_size', 'image_sku', 'os_disk_placement']),
  noFocus: 'caching, location or vm_count',
  enums: {
    os_disk_type: ['Standard_LRS', 'StandardSSD_LRS', 'Premium_LRS', 'PremiumV2_LRS', 'StandardSSD_ZRS', 'Premium_ZRS'],
    os_disk_caching: ['None', 'ReadOnly', 'ReadWrite'],
    os_disk_placement: ['None', 'CacheDisk', 'ResourceDisk', 'NvmeDisk'],
  },
  // Used when the appliance isn't signed in to Azure (the list then comes from the Azure sign-in): [geo, [[value, label]]]
  regions: [
    ['Europe', ['West Europe', 'North Europe', 'France Central', 'Germany West Central', 'Italy North', 'Norway East', 'Poland Central', 'Spain Central', 'Sweden Central', 'Switzerland North']],
    ['UK', ['UK South', 'UK West']],
    ['US', ['East US', 'East US 2', 'Central US', 'South Central US', 'West US 2', 'West US 3']],
    ['Asia Pacific', ['Australia East', 'Southeast Asia', 'East Asia', 'Japan East', 'Central India', 'Korea Central']],
    ['Other', ['Canada Central', 'Brazil South', 'South Africa North', 'UAE North']],
  ].map(([geo, list]) => [geo, list.map((name) => [name, name])]),
  check: 'image, VM size and quota',
};
const AWS = {
  label: 'AWS',
  settings: Object.assign({
    location: { label: 'Region', kind: 'location', rec: null, note: 'Not recorded in InfluxDB: put it in the scenario name. When only the region differs, the summary has no focus. vCPU and VPC quotas are per region.' },
    vm_size: { label: 'Instance type', kind: 'text', rec: 'tag sku', note: 'The analysis adds CPU and memory metrics when the type differs. The size also sets the EBS and network bandwidth, so storage results change too. Windows needs x86_64: no Graviton (m7g, c8g).' },
    'aws.ami_owner': { label: 'AMI owner', kind: 'text', rec: null, note: 'Not recorded. amazon, self or an account id; a custom AMI must run EC2Launch and generate the Administrator password (catalogue 1.3).' },
    'aws.ami_name': { label: 'AMI name filter', kind: 'text', rec: 'tag image_sku (the resolved AMI name)', note: 'The newest match is used, so two scenarios can get different monthly AMIs; the resolved name is recorded. Pin a full, dated name to fix one AMI. Windows Server Full only: Core has no desktop for OBUX.' },
    os_disk_size_gb: { label: 'Root volume size (GB)', kind: 'int', min: 30, max: 16384, rec: 'tag disk_size', note: 'gp3 performance does not depend on size; gp2 gives 3 IOPS per GiB (bursting to 3,000 below 1,000 GiB).' },
    'aws.root_volume_type': { label: 'Root volume type', kind: 'enum', rec: 'tag disk_sku', note: 'gp3 vs gp2 vs io1/io2. io1/io2 need IOPS; gp2 takes no IOPS; throughput is gp3 only.' },
    'aws.root_volume_iops': { label: 'Volume IOPS', kind: 'int', min: 100, max: 256000, optional: 'AWS default (gp3: 3000)', rec: 'part of disk_sku', note: 'Required for io1/io2, not allowed with gp2. EBS allows at most 500 (gp3), 50 (io1) or 1000 (io2) IOPS per GiB. A small instance can cap a fast volume.' },
    'aws.root_volume_throughput': { label: 'Volume throughput (MB/s)', kind: 'int', min: 125, max: 2000, optional: 'AWS default (gp3: 125)', rec: 'part of disk_sku', note: 'gp3 only, at most 0.25 MB/s per IOPS.' },
    vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: 'number of VMs', note: 'Varying vm_count is a sample-size pilot (catalogue 6.4); the summary then has no focus.' },
  }, OBUX_SETTINGS),
  fixed: ['location', 'vm_size', 'aws.ami_owner', 'aws.ami_name', 'os_disk_size_gb', 'aws.root_volume_type', 'aws.root_volume_iops',
    'aws.root_volume_throughput', 'vm_count', 'obux.timeout_minutes', 'obux.email'],
  vary: ['vm_size', 'aws.ami_name', 'aws.ami_owner', 'aws.root_volume_type', 'aws.root_volume_iops', 'aws.root_volume_throughput',
    'os_disk_size_gb', 'location', 'vm_count'],
  unrecorded: new Set(['location', 'aws.ami_owner', 'obux.timeout_minutes']),
  focus: new Set(['vm_size', 'aws.ami_name', 'aws.root_volume_type', 'aws.root_volume_iops', 'aws.root_volume_throughput', 'os_disk_size_gb']),
  noFocus: 'the region, the AMI owner or vm_count',
  enums: { 'aws.root_volume_type': ['gp3', 'gp2', 'io1', 'io2'] },
  // Used when the appliance doesn't know the regions (the list then comes from the AWS sign-in).
  regions: [
    ['Europe', [['eu-central-1', 'Frankfurt'], ['eu-west-1', 'Ireland'], ['eu-west-2', 'London'], ['eu-west-3', 'Paris'], ['eu-north-1', 'Stockholm'], ['eu-south-1', 'Milan'], ['eu-central-2', 'Zurich'], ['eu-south-2', 'Spain']]],
    ['US', [['us-east-1', 'N. Virginia'], ['us-east-2', 'Ohio'], ['us-west-1', 'N. California'], ['us-west-2', 'Oregon']]],
    ['Asia Pacific', [['ap-southeast-1', 'Singapore'], ['ap-southeast-2', 'Sydney'], ['ap-northeast-1', 'Tokyo'], ['ap-northeast-2', 'Seoul'], ['ap-south-1', 'Mumbai']]],
    ['Other', [['ca-central-1', 'Canada Central'], ['sa-east-1', 'São Paulo'], ['me-central-1', 'UAE'], ['af-south-1', 'Cape Town']]],
  ].map(([geo, list]) => [geo, list.map(([name, city]) => [name, `${name} · ${city}`])]),
  check: 'instance types, AMI and vCPU quota',
};
const GCP = {
  label: 'GCP',
  settings: Object.assign({
    location: { label: 'Region', kind: 'location', rec: null, note: 'Not recorded in InfluxDB: put it in the scenario name. When only the region differs, the summary has no focus. The CPU, external IP and disk quotas are per region.' },
    'gcp.zone': { label: 'Zone', kind: 'text', optional: 'first zone that offers the type', rec: null, note: 'Not recorded. A zone of the region (europe-west4-a). Without it each machine type gets the first UP zone of the region that offers it, which can differ between types. A scenario in another region needs its own zone.' },
    vm_size: { label: 'Machine type', kind: 'text', rec: 'tag sku', note: 'The analysis adds CPU and memory metrics when the type differs. The vCPU count also sets the network bandwidth and the disk caps. Windows needs x86_64: no Arm (t2a, c4a). Custom types read n2-custom-4-16384.' },
    'gcp.image_project': { label: 'Image project', kind: 'text', rec: null, note: 'Not recorded. windows-cloud has the license-included Windows Server images; your own project for a golden image (catalogue 1.3).' },
    'gcp.image_family': { label: 'Image family', kind: 'text', rec: 'tag image_sku (the resolved image name)', note: 'The newest non-deprecated image of the family is used, so two scenarios can get different monthly images; the resolved name is recorded. Desktop Experience families only (windows-2025, windows-2022): -core has no desktop for OBUX.' },
    'gcp.image': { label: 'Exact image (pinned)', kind: 'text', optional: 'newest image of the family', rec: 'tag image_sku', note: 'Pins one image and wins over the family (windows-server-2025-dc-v20251111). Google deprecates and later deletes old images.' },
    os_disk_size_gb: { label: 'Boot disk size (GB)', kind: 'int', min: 50, max: 65536, rec: 'tag disk_size', note: 'The Windows images are 50 GB. Persistent Disk performance grows with the size (capped by the vCPU count); Hyperdisk Balanced performance is set, not sized.' },
    'gcp.boot_disk_type': { label: 'Boot disk type', kind: 'enum', rec: 'tag disk_sku', note: 'The machine series must support the type: C4 and N4 only Hyperdisk, N2, N2D, E2 and T2D only pd-*, C3 both. pd-extreme needs IOPS and a large machine type.' },
    'gcp.boot_disk_iops': { label: 'Boot disk IOPS', kind: 'int', min: 100, max: 160000, optional: 'GCE default', rec: 'part of disk_sku', note: 'Required for pd-extreme, optional for hyperdisk-balanced, not allowed with pd-balanced, pd-ssd and pd-standard.' },
    'gcp.boot_disk_throughput': { label: 'Boot disk throughput (MB/s)', kind: 'int', min: 140, max: 2400, optional: 'GCE default', rec: 'part of disk_sku', note: 'hyperdisk-balanced only. Set IOPS and throughput explicitly: GCE\'s defaults depend on the disk size.' },
    vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: 'number of VMs', note: 'Varying vm_count is a sample-size pilot (catalogue 6.4); the summary then has no focus. Every VM needs an external IP (IN_USE_ADDRESSES quota).' },
  }, OBUX_SETTINGS),
  fixed: ['location', 'gcp.zone', 'vm_size', 'gcp.image_project', 'gcp.image_family', 'gcp.image', 'os_disk_size_gb', 'gcp.boot_disk_type',
    'gcp.boot_disk_iops', 'gcp.boot_disk_throughput', 'vm_count', 'obux.timeout_minutes', 'obux.email'],
  vary: ['vm_size', 'gcp.image_family', 'gcp.image', 'gcp.image_project', 'gcp.boot_disk_type', 'gcp.boot_disk_iops', 'gcp.boot_disk_throughput',
    'os_disk_size_gb', 'location', 'gcp.zone', 'vm_count'],
  unrecorded: new Set(['location', 'gcp.zone', 'gcp.image_project', 'obux.timeout_minutes']),
  focus: new Set(['vm_size', 'gcp.image_family', 'gcp.image', 'gcp.boot_disk_type', 'gcp.boot_disk_iops', 'gcp.boot_disk_throughput', 'os_disk_size_gb']),
  noFocus: 'the region, the zone, the image project or vm_count',
  enums: { 'gcp.boot_disk_type': ['pd-balanced', 'pd-ssd', 'pd-standard', 'pd-extreme', 'hyperdisk-balanced'] },
  // Used when the appliance doesn't know the regions (the list then comes from the Google Cloud sign-in).
  regions: [
    ['Europe', [['europe-west4', 'Netherlands'], ['europe-west1', 'Belgium'], ['europe-west3', 'Frankfurt'], ['europe-west2', 'London'], ['europe-west9', 'Paris'], ['europe-north1', 'Finland'], ['europe-west6', 'Zurich'], ['europe-southwest1', 'Madrid'], ['europe-west8', 'Milan'], ['europe-central2', 'Warsaw']]],
    ['US', [['us-central1', 'Iowa'], ['us-east1', 'South Carolina'], ['us-east4', 'N. Virginia'], ['us-west1', 'Oregon'], ['us-west2', 'Los Angeles'], ['us-south1', 'Dallas']]],
    ['Asia Pacific', [['asia-southeast1', 'Singapore'], ['asia-northeast1', 'Tokyo'], ['asia-east1', 'Taiwan'], ['asia-south1', 'Mumbai'], ['australia-southeast1', 'Sydney']]],
    ['Other', [['northamerica-northeast1', 'Montréal'], ['southamerica-east1', 'São Paulo'], ['me-west1', 'Tel Aviv'], ['africa-south1', 'Johannesburg']]],
  ].map(([geo, list]) => [geo, list.map(([name, city]) => [name, `${name} · ${city}`])]),
  check: 'machine types, image and CPU quota',
};
// Nutanix CE (on-prem, docs/nutanix/): the VMs are clones of a Packer-built Prism image on your own cluster. The subnet
// and the storage container are environment settings, not research settings; a research without location runs on the
// environment's cluster (NUTANIX_CLUSTER).
const NTX_SIZE = /^([1-9][0-9]?)vcpu-([1-9][0-9]{0,2})gb$/;
const NTX_OS = ['windows-server-2025', 'windows-server-2022', 'windows-desktop-11'];
const NUTANIX = {
  label: 'Nutanix',
  onprem: true, // runs on this appliance's self-hosted runner, on your own hardware
  coresKey: 'nutanix.cores_per_socket',
  checkAccount: 'user name (a Prism Viewer account is enough)',
  settings: Object.assign({
    location: { label: 'Cluster', kind: 'text', optional: "the environment's NUTANIX_CLUSTER", rec: null, note: 'Not recorded. A Prism Element cluster registered to your Prism Central. Leave it empty to use your environment\'s cluster: the file then runs in anyone\'s lab. Every cluster used needs the environment\'s subnet.' },
    vm_size: { label: 'VM shape', kind: 'text', rec: 'tag sku', note: '<vCPUs>vcpu-<memory>gb, for example 4vcpu-16gb or 8vcpu-32gb. All VMs of a scenario run at once on your hosts: vm_count × memory must fit the free memory of the cluster, and more vCPUs than host threads measures contention.' },
    image_sku: { label: 'Image', kind: 'text', rec: 'tag image_sku', note: 'The Prism image the VMs are cloned from. The prefix is the OS (windows-server-2025, windows-server-2022 or windows-desktop-11); a suffix names your own build (windows-server-2025-2026-01). A missing image is built by Packer before the first scenario (1-3 hours).' },
    os_disk_size_gb: { label: 'OS disk size (GB)', kind: 'int', min: 40, max: 4096, rec: 'tag disk_size', note: 'At least the disk of the image: 40 GB for Windows Server, 64 GB for Windows 11. The storage container is your environment\'s, the same for every scenario.' },
    'nutanix.cores_per_socket': { label: 'Cores per socket', kind: 'int', min: 1, max: 16, rec: null, note: 'Not recorded. Sockets = vCPUs ÷ cores per socket, so the vCPUs must be divisible by it (catalogue 2.3).' },
    vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: null, note: 'Not recorded. On Nutanix vm_count is the load as well as the sample size: keep it the same in every scenario (catalogue 6.4 varies it on purpose).' },
  }, OBUX_SETTINGS),
  fixed: ['location', 'vm_size', 'image_sku', 'os_disk_size_gb', 'nutanix.cores_per_socket', 'vm_count', 'obux.timeout_minutes', 'obux.email'],
  vary: ['vm_size', 'image_sku', 'os_disk_size_gb', 'nutanix.cores_per_socket', 'location', 'vm_count'],
  unrecorded: new Set(['location', 'nutanix.cores_per_socket', 'vm_count', 'obux.timeout_minutes']),
  focus: new Set(['vm_size', 'image_sku', 'os_disk_size_gb']),
  noFocus: 'the cluster, the cores per socket or vm_count',
  enums: {},
  regions: [],
  check: 'cluster, subnet, memory and images',
  account: 'Prism Central', // what the Check step signs in to
};
// VMware vSphere (on-prem, docs/vsphere/): the VMs are linked or full clones of a Packer-built template on one ESXi host
// (location, default VSPHERE_HOST). Every non-default vsphere setting becomes part of the sku or disk_sku label.
const VS_TEMPLATE_GB = (image) => (/^windows-desktop-11/.test(image || '') ? 64 : 128); // the templates' disks (thin)
const VSPHERE = {
  label: 'vSphere',
  onprem: true,
  coresKey: 'vsphere.cores_per_socket',
  checkAccount: 'user name (a read-only vCenter account is enough)',
  settings: Object.assign({
    location: { label: 'ESXi host', kind: 'text', optional: "the environment's VSPHERE_HOST", rec: null, note: 'Not recorded. The host, by its name in vCenter, that runs every VM of the scenario (no DRS). Leave it empty to use your environment\'s host: the file then runs in anyone\'s lab. A host that doesn\'t mount the template\'s datastore needs a full clone.' },
    vm_size: { label: 'VM shape', kind: 'text', rec: 'tag sku', note: '<vCPUs>vcpu-<memory>gb, for example 4vcpu-16gb. All VMs of a scenario run at once on one host: vm_count × memory must fit it, and more vCPUs than its logical CPUs measures contention.' },
    image_sku: { label: 'Template', kind: 'text', rec: 'tag image_sku', note: 'The vSphere template the VMs are cloned from (in VSPHERE_FOLDER). The prefix is the OS (windows-server-2025, windows-server-2022 or windows-desktop-11); a suffix names your own build. A missing template is built by Packer first (1-3 hours).' },
    os_disk_size_gb: { label: 'OS disk size (GB)', kind: 'int', min: 40, max: 4096, rec: 'tag disk_size', note: 'A linked clone keeps the template\'s disk: 128 GB for Windows Server, 64 GB for Windows 11 (vSphere can\'t grow a delta disk). Other sizes need a full clone.' },
    'vsphere.datastore': { label: 'Datastore', kind: 'text', optional: "the environment's VSPHERE_DATASTORE", rec: 'disk_sku', note: 'Of the OS disk. A linked clone stays on the template\'s datastore, so another datastore needs a full clone.' },
    'vsphere.clone': { label: 'Clone', kind: 'enum', rec: 'disk_sku (_full)', note: 'linked: a delta disk on the template\'s snapshot (fast, little space, the template\'s disk size and datastore). full: a copy of the template disk.' },
    'vsphere.disk_provisioning': { label: 'Disk provisioning', kind: 'enum', rec: 'disk_sku', note: 'thin, thick (lazy zeroed) or eager_zeroed. Not thin needs a full clone.' },
    'vsphere.disk_iops_limit': { label: 'Disk IOPS limit', kind: 'int', min: 0, max: 1000000, rec: 'disk_sku (_iops<n>)', note: '0 = unlimited.' },
    'vsphere.cores_per_socket': { label: 'Cores per socket', kind: 'int', min: 1, max: 64, optional: 'one socket with all vCPUs', rec: 'sku (_<sockets>x<cores>)', note: 'Must divide the vCPUs (catalogue 2.3).' },
    'vsphere.cpu_reservation_mhz': { label: 'CPU reservation (MHz)', kind: 'int', min: 0, max: 1000000, rec: 'sku (_cpures<mhz>)', note: '0 = none. A VM the host can\'t admit with its reservation doesn\'t power on.' },
    'vsphere.cpu_limit_mhz': { label: 'CPU limit (MHz)', kind: 'int', min: -1, max: 1000000, rec: 'sku (_cpulimit<mhz>)', note: '-1 = unlimited (0 isn\'t allowed); not below the reservation.' },
    'vsphere.cpu_shares': { label: 'CPU shares', kind: 'enum', rec: 'sku (_shares<level>)', note: 'Matters only when VMs compete for the host\'s CPU.' },
    'vsphere.memory_reservation': { label: 'Reserve all memory', kind: 'enum', rec: 'sku (_memres)', note: 'No swap or ballooning by the host. Needed for high latency sensitivity.' },
    'vsphere.latency_sensitivity': { label: 'Latency sensitivity', kind: 'enum', rec: 'sku (_lathigh)', note: 'high needs the memory reservation.' },
    vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: null, note: 'Not recorded. On your own host vm_count is the load as well as the sample size: keep it the same in every scenario.' },
  }, OBUX_SETTINGS),
  fixed: ['location', 'vm_size', 'image_sku', 'os_disk_size_gb', 'vsphere.datastore', 'vsphere.clone', 'vsphere.disk_provisioning',
    'vsphere.disk_iops_limit', 'vsphere.cores_per_socket', 'vsphere.cpu_reservation_mhz', 'vsphere.cpu_limit_mhz', 'vsphere.cpu_shares',
    'vsphere.memory_reservation', 'vsphere.latency_sensitivity', 'vm_count', 'obux.timeout_minutes', 'obux.email'],
  vary: ['vm_size', 'image_sku', 'vsphere.clone', 'vsphere.disk_provisioning', 'vsphere.disk_iops_limit', 'vsphere.datastore',
    'vsphere.cores_per_socket', 'vsphere.cpu_reservation_mhz', 'vsphere.cpu_limit_mhz', 'vsphere.cpu_shares', 'vsphere.memory_reservation',
    'vsphere.latency_sensitivity', 'os_disk_size_gb', 'location', 'vm_count'],
  unrecorded: new Set(['location', 'vm_count', 'obux.timeout_minutes']),
  focus: new Set(['vm_size', 'image_sku', 'os_disk_size_gb', 'vsphere.datastore', 'vsphere.clone', 'vsphere.disk_provisioning', 'vsphere.disk_iops_limit',
    'vsphere.cores_per_socket', 'vsphere.cpu_reservation_mhz', 'vsphere.cpu_limit_mhz', 'vsphere.cpu_shares', 'vsphere.memory_reservation', 'vsphere.latency_sensitivity']),
  noFocus: 'the host or vm_count',
  enums: { 'vsphere.clone': ['linked', 'full'], 'vsphere.disk_provisioning': ['thin', 'thick', 'eager_zeroed'], 'vsphere.cpu_shares': ['low', 'normal', 'high'],
    'vsphere.memory_reservation': [false, true], 'vsphere.latency_sensitivity': ['normal', 'high'] },
  regions: [],
  check: 'hosts, datastores, templates and capacity',
  account: 'vCenter',
};
// benchmarkle's Get-VsphereLabel: the sku and disk_sku InfluxDB records for a merged vSphere scenario
function vsphereLabels(sc) {
  const m = NTX_SIZE.exec(String(sc.vm_size || ''));
  const vcpus = m ? Number(m[1]) : 0;
  const sku = [String(sc.vm_size || '')];
  const cores = Number(sc['vsphere.cores_per_socket']);
  if (cores && vcpus && cores < vcpus) sku.push(`${vcpus / cores}x${cores}`);
  if (Number(sc['vsphere.cpu_reservation_mhz']) > 0) sku.push(`cpures${Number(sc['vsphere.cpu_reservation_mhz'])}`);
  if (isSet(sc['vsphere.cpu_limit_mhz']) && Number(sc['vsphere.cpu_limit_mhz']) >= 0) sku.push(`cpulimit${Number(sc['vsphere.cpu_limit_mhz'])}`);
  if ((sc['vsphere.cpu_shares'] || 'normal') !== 'normal') sku.push(`shares${sc['vsphere.cpu_shares']}`);
  if (sc['vsphere.memory_reservation'] === true) sku.push('memres');
  if (sc['vsphere.latency_sensitivity'] === 'high') sku.push('lathigh');
  const acc = (ctx && ctx.clouds && ctx.clouds.vsphere && ctx.clouds.vsphere.account) || {};
  const ds = sc['vsphere.datastore'] || acc.datastore || 'datastore';
  const disk = [`vsphere-${String(ds).replace(/[^A-Za-z0-9._-]/g, '-')}`];
  if (sc['vsphere.clone'] === 'full') disk.push('full');
  if (sc['vsphere.disk_provisioning'] === 'thick') disk.push('thick');
  if (sc['vsphere.disk_provisioning'] === 'eager_zeroed') disk.push('eagerzeroed');
  if (Number(sc['vsphere.disk_iops_limit']) > 0) disk.push(`iops${Number(sc['vsphere.disk_iops_limit'])}`);
  return { sku: sku.join('_'), disk: disk.join('_') };
}
// Proxmox VE (on-prem, docs/proxmox/): the VMs are linked or full clones of a Packer-built template on one node (location,
// default PROXMOX_NODE). Every non-default proxmox setting becomes part of the sku or disk_sku label (Get-ProxmoxLabel).
const PVE_DEFAULTS = { 'proxmox.clone': 'linked', 'proxmox.disk_cache': 'none', 'proxmox.disk_aio': 'io_uring', 'proxmox.disk_iothread': true,
  'proxmox.disk_discard': true, 'proxmox.disk_ssd': true, 'proxmox.cpu_type': 'x86-64-v2-AES', 'proxmox.numa': false, 'proxmox.cpu_limit': 0, 'proxmox.cpu_units': 100 };
const PVE_BLOCK_STORAGE = ['lvmthin', 'zfspool', 'rbd']; // storage types that make a linked clone of a raw template disk
const PROXMOX = {
  label: 'Proxmox VE',
  onprem: true,
  coresKey: 'proxmox.cores_per_socket',
  settings: Object.assign({
    location: { label: 'Node', kind: 'text', optional: "the environment's PROXMOX_NODE", rec: null, note: 'Not recorded. The node that runs every VM of the scenario. Leave it empty to use your environment\'s node: the file then runs in anyone\'s lab. The template is copied to every node a research uses.' },
    vm_size: { label: 'VM shape', kind: 'text', rec: 'tag sku', note: '<vCPUs>vcpu-<memory>gb, for example 4vcpu-16gb. All VMs of a scenario run at once on one node: vm_count × memory must fit it (no overcommit without ballooning), and more vCPUs than its threads measures contention.' },
    image_sku: { label: 'Template', kind: 'text', rec: 'tag image_sku', note: 'The Proxmox VE template the VMs are cloned from. The prefix is the OS (windows-server-2025, windows-server-2022 or windows-desktop-11); a suffix names your own build. A missing template is built by Packer first (1-3 hours).' },
    os_disk_size_gb: { label: 'OS disk size (GB)', kind: 'int', min: 40, max: 4096, rec: 'tag disk_size', note: 'At least the template\'s disk: 40 GB for Windows Server, 64 GB for Windows 11. Proxmox VE grows a clone\'s disk, linked or full.' },
    'proxmox.storage': { label: 'Storage', kind: 'text', optional: "the environment's PROXMOX_STORAGE", rec: 'disk_sku', note: 'Of the OS disk (a storage ID). A linked clone stays on the template\'s storage (PROXMOX_STORAGE), so another storage needs a full clone.' },
    'proxmox.clone': { label: 'Clone', kind: 'enum', rec: 'disk_sku (_full)', note: 'linked: shares the template\'s blocks (seconds, little space; block storage only: LVM-thin, ZFS, Ceph RBD). full: a copy of the template disk per VM (minutes each).' },
    'proxmox.disk_cache': { label: 'Disk cache', kind: 'enum', rec: 'disk_sku (_<mode>)', note: 'none is the Proxmox default. writeback uses node memory: watch it with many VMs.' },
    'proxmox.disk_aio': { label: 'Disk async IO', kind: 'enum', rec: 'disk_sku (_<mode>)', note: 'io_uring is the Proxmox default.' },
    'proxmox.disk_iothread': { label: 'IO thread', kind: 'enum', rec: 'disk_sku (_noiothread)', note: 'A dedicated IO thread for the OS disk (virtio-scsi-single).' },
    'proxmox.disk_discard': { label: 'Discard (TRIM)', kind: 'enum', rec: 'disk_sku (_nodiscard)', note: '' },
    'proxmox.disk_ssd': { label: 'Shown as SSD', kind: 'enum', rec: 'disk_sku (_nossd)', note: 'Windows treats the disk as an SSD (no defragmentation, TRIM).' },
    'proxmox.cpu_type': { label: 'CPU type', kind: 'text', rec: 'sku (_<type>)', note: 'x86-64-v2-AES is the Proxmox default; host passes every feature of the node\'s CPU (no live migration, results tied to that CPU).' },
    'proxmox.cores_per_socket': { label: 'Cores per socket', kind: 'int', min: 1, max: 64, optional: 'one socket with all vCPUs', rec: 'sku (_<sockets>x<cores>)', note: 'Must divide the vCPUs (catalogue 2.3).' },
    'proxmox.numa': { label: 'NUMA', kind: 'enum', rec: 'sku (_numa)', note: 'Expose a NUMA topology to the guest.' },
    'proxmox.balloon_min_gb': { label: 'Ballooning minimum (GB)', kind: 'int', min: 1, max: 998, optional: 'ballooning off', rec: 'sku (_balloon<n>gb)', note: 'Below the memory of the shape. With ballooning the node can take memory back when it runs short.' },
    'proxmox.cpu_limit': { label: 'CPU limit (CPUs)', kind: 'num', min: 0, max: 128, step: 0.5, rec: 'sku (_limit<n>)', note: '0 = unlimited; at most the vCPUs. 1.5 = one and a half CPUs of time.' },
    'proxmox.cpu_units': { label: 'CPU units (weight)', kind: 'int', min: 1, max: 10000, rec: 'sku (_units<n>)', note: '100 is the Proxmox default. Matters only when VMs compete for the node\'s CPU.' },
    vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: null, note: 'Not recorded. On your own node vm_count is the load as well as the sample size: keep it the same in every scenario.' },
  }, OBUX_SETTINGS),
  fixed: ['location', 'vm_size', 'image_sku', 'os_disk_size_gb', 'proxmox.storage', 'proxmox.clone', 'proxmox.disk_cache', 'proxmox.disk_aio',
    'proxmox.disk_iothread', 'proxmox.disk_discard', 'proxmox.disk_ssd', 'proxmox.cpu_type', 'proxmox.cores_per_socket', 'proxmox.numa',
    'proxmox.balloon_min_gb', 'proxmox.cpu_limit', 'proxmox.cpu_units', 'vm_count', 'obux.timeout_minutes', 'obux.email'],
  vary: ['vm_size', 'image_sku', 'proxmox.cpu_type', 'proxmox.clone', 'proxmox.disk_cache', 'proxmox.disk_aio', 'proxmox.disk_iothread',
    'proxmox.disk_discard', 'proxmox.disk_ssd', 'proxmox.storage', 'proxmox.cores_per_socket', 'proxmox.numa', 'proxmox.balloon_min_gb',
    'proxmox.cpu_limit', 'proxmox.cpu_units', 'os_disk_size_gb', 'location', 'vm_count'],
  unrecorded: new Set(['location', 'vm_count', 'obux.timeout_minutes']),
  focus: new Set(['vm_size', 'image_sku', 'os_disk_size_gb', 'proxmox.storage', 'proxmox.clone', 'proxmox.disk_cache', 'proxmox.disk_aio',
    'proxmox.disk_iothread', 'proxmox.disk_discard', 'proxmox.disk_ssd', 'proxmox.cpu_type', 'proxmox.cores_per_socket', 'proxmox.numa',
    'proxmox.balloon_min_gb', 'proxmox.cpu_limit', 'proxmox.cpu_units']),
  noFocus: 'the node or vm_count',
  enums: { 'proxmox.disk_iothread': [true, false], 'proxmox.disk_discard': [true, false], 'proxmox.disk_ssd': [true, false], 'proxmox.numa': [false, true] },
  regions: [],
  check: 'node, storages, templates and capacity',
  account: 'Proxmox VE',
};
// benchmarkle's Get-ProxmoxLabel: the sku and disk_sku InfluxDB records for a merged Proxmox VE scenario
function proxmoxLabels(sc) {
  const v = (k) => (isSet(sc[k]) ? sc[k] : PVE_DEFAULTS[k]);
  const m = NTX_SIZE.exec(String(sc.vm_size || ''));
  const vcpus = m ? Number(m[1]) : 0;
  const sku = [String(sc.vm_size || '')];
  if (String(v('proxmox.cpu_type')) !== PVE_DEFAULTS['proxmox.cpu_type']) sku.push(String(v('proxmox.cpu_type')));
  const cores = Number(sc['proxmox.cores_per_socket']);
  if (cores && vcpus && cores < vcpus) sku.push(`${Math.round(vcpus / cores)}x${cores}`);
  if (v('proxmox.numa') === true) sku.push('numa');
  if (isSet(sc['proxmox.balloon_min_gb'])) sku.push(`balloon${Number(sc['proxmox.balloon_min_gb'])}gb`);
  if (Number(v('proxmox.cpu_limit')) > 0) sku.push(`limit${Number(v('proxmox.cpu_limit'))}`);
  if (Number(v('proxmox.cpu_units')) !== 100) sku.push(`units${Number(v('proxmox.cpu_units'))}`);
  const acc = (ctx && ctx.clouds && ctx.clouds.proxmox && ctx.clouds.proxmox.account) || {};
  const disk = [`proxmox-${sc['proxmox.storage'] || acc.storage || 'storage'}`];
  if (v('proxmox.clone') === 'full') disk.push('full');
  if (v('proxmox.disk_cache') !== 'none') disk.push(String(v('proxmox.disk_cache')));
  if (v('proxmox.disk_aio') !== 'io_uring') disk.push(String(v('proxmox.disk_aio')));
  if (v('proxmox.disk_iothread') === false) disk.push('noiothread');
  if (v('proxmox.disk_discard') === false) disk.push('nodiscard');
  if (v('proxmox.disk_ssd') === false) disk.push('nossd');
  return { sku: sku.join('_'), disk: disk.join('_') };
}
const recordedLabels = (c, sc) => (c === 'vsphere' ? vsphereLabels(sc) : c === 'proxmox' ? proxmoxLabels(sc) : null);
const CLOUDS = { azure: AZURE, aws: AWS, gcp: GCP, nutanix: NUTANIX, vsphere: VSPHERE, proxmox: PROXMOX };
const CLOUD_IDS = Object.keys(CLOUDS);
// The platforms as the appliance page groups them: Cloud Providers and On-Prem Providers
const PLATFORM_GROUPS = [['Cloud', CLOUD_IDS.filter((c) => !CLOUDS[c].onprem)], ['On-prem', CLOUD_IDS.filter((c) => CLOUDS[c].onprem)]];
const kindOf = (c) => (CLOUDS[c].onprem ? 'On-prem' : 'Cloud');
const CLOUD_BLURB = { azure: 'Windows 11 and marketplace images', aws: 'EC2, Windows Server AMIs', gcp: 'Compute Engine, Windows Server images', nutanix: 'On-prem AHV, Packer-built images', vsphere: 'On-prem ESXi with vCenter, Packer-built templates', proxmox: 'On-prem KVM nodes, Packer-built templates' };
// Where each platform is set up on the appliance page
const SETUP_PATH = { azure: 'Cloud Providers > Azure', aws: 'Cloud Providers > AWS', gcp: 'Cloud Providers > Google Cloud', nutanix: 'On-Prem Providers > Nutanix CE', vsphere: 'On-Prem Providers > VMware vSphere', proxmox: 'On-Prem Providers > Proxmox VE' };
const an = (label) => (/^[AEIOU]/.test(label) ? 'an' : 'a'); // an Azure / an AWS / a GCP research
// GCP machine series (the part before the first dash) and the boot disk types they take (docs/gcp/framework-limits.md).
const GCP_HYPERDISK_ONLY = ['c4', 'n4'];
const GCP_PD_ONLY = ['n2', 'n2d', 'e2', 't2d'];
const BAD_DISK_TYPES = { PremiumV2_LRS: 'fail', StandardSSD_ZRS: 'warn', Premium_ZRS: 'warn' };
const EBS_IOPS_PER_GIB = { gp3: 500, io1: 50, io2: 1000 };

let ctx = null; // builder-context from the appliance
let draft = null;
let saveTimer = null;
let startCloud = 'azure'; // the cloud the Start step creates a research for
const tracking = { run: null, pr: null, timers: [] };

// The cloud of a draft (old drafts without one are Azure), its settings and its part of builder-context.
const cloudOf = (d) => (d && ['aws', 'gcp', 'nutanix', 'vsphere', 'proxmox'].includes(d.cloud) ? d.cloud : 'azure');
const cloud = () => CLOUDS[cloudOf(draft)];
const cloudCtx = (c) => (ctx.clouds && ctx.clouds[c || cloudOf(draft)]) || {};
// A cloud is offered when the appliance has it and benchmarkle's ref supports it (a missing "available" is an older
// appliance: Azure and AWS were always available there).
const offered = (c) => !!(ctx.clouds && ctx.clouds[c]) && ctx.clouds[c].available !== false;
const unavailableReason = (c) => (!(ctx.clouds && ctx.clouds[c]) ? 'not supported by this appliance version yet' : ctx.clouds[c].unavailable_reason || `benchmarkle has no ${CLOUDS[c].label} support yet`);
function setting(key) {
  return cloud().settings[key] || { label: key, kind: 'text', rec: null, note: `Not a setting of ${an(cloud().label)} ${cloud().label} research: remove it.` };
}

function locationGroups() {
  const regions = cloudCtx().regions;
  if (regions && regions.length) {
    const byName = cloudOf(draft) !== 'azure'; // AWS, GCP and Nutanix files hold the name, Azure files its display name
    const groups = {};
    for (const l of regions) (groups[l.geo || 'Other'] = groups[l.geo || 'Other'] || []).push(byName ? [l.name, l.display && l.display !== l.name ? `${l.name} · ${l.display}` : l.name] : [l.display, l.display]);
    const order = ['Europe', 'UK', 'US', 'Canada', 'Mexico', 'South America', 'Asia Pacific', 'Middle East', 'Africa'];
    return Object.entries(groups).sort((a, b) => ((order.indexOf(a[0]) + 1) || 99) - ((order.indexOf(b[0]) + 1) || 99));
  }
  return cloud().regions;
}
function locationSelect(value, onchange, placeholder) {
  const groups = locationGroups();
  const known = groups.some(([, list]) => list.some(([v]) => v === value));
  return h('select', { onchange: (e) => onchange(e.target.value) },
    placeholder ? h('option', { value: '' }, placeholder) : null,
    !known && value ? h('option', { value, selected: true }, `${value} (not in the list)`) : null,
    groups.map(([geo, list]) => h('optgroup', { label: geo }, list.map(([v, label]) => h('option', { value: v, selected: v === value }, label)))));
}

// ----------------------------------------------------------------------------- helpers

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'value') el.value = v;
    else if (k === 'checked') el.checked = !!v;
    else if (k === 'style') el.style.cssText = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(3)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid.nodeType ? kid : String(kid));
  }
  return el;
}
const clone = (x) => JSON.parse(JSON.stringify(x));
function put(el, ...kids) { el.replaceChildren(...kids.flat(4).filter((x) => x !== null && x !== undefined && x !== false)); return el; }
const slugify = (text, max) => String(text || '').normalize('NFKD').replace(/[̀-ͯ]/g, '').toLowerCase()
  .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, max).replace(/-+$/, '');
const SLUG40 = /^[a-z0-9][a-z0-9-]{0,39}$/;
const SLUG24 = /^[a-z0-9][a-z0-9-]{0,23}$/;
function fmtMin(min) { const hh = Math.floor(min / 60), mm = Math.round(min % 60); return hh ? `${hh} h ${String(mm).padStart(2, '0')} m` : `${mm} m`; }
function enumOf(key) {
  const schema = cloudCtx().schema;
  let p = schema && schema.definitions && schema.definitions.scenarioSettings;
  for (const part of key.split('.')) p = p && p.properties && p.properties[part];
  return (p && p.enum) || cloud().enums[key] || [];
}
function vcpusOf(size, location) {
  const sizes = draft && draft.check && draft.check.sizes;
  const s = String(size || '').toLowerCase();
  const loc = String(location || '').toLowerCase();
  const hit = sizes && (sizes[`${loc}|${s}`] || sizes[`${loc.replace(/[^a-z0-9]/g, '')}|${s}`]);
  if (hit && hit.vcpus) return hit.vcpus;
  if (cloudOf(draft) === 'aws') {
    // EC2 sizes: medium 1, large 2, xlarge 4, Nxlarge 4N (a guess until the AWS check knows the type)
    const m = /\.(?:(medium)|(large)|(\d*)xlarge)$/.exec(s);
    return !m ? 0 : m[1] ? 1 : m[2] ? 2 : 4 * (Number(m[3]) || 1);
  }
  if (cloud().onprem) { const m = NTX_SIZE.exec(s); return m ? Number(m[1]) : 0; }
  if (cloudOf(draft) === 'gcp') {
    // <series>-<type>-<vCPUs>, custom <series>-custom-<vCPUs>-<MB>; the shared-core E2 types have 2 vCPUs
    if (/^e2-(micro|small|medium)$/.test(s)) return 2;
    const m = /^[a-z0-9]+-(?:custom-(\d+)-\d+|[a-z]+-(\d+))/.exec(s);
    return m ? Number(m[1] || m[2]) : 0;
  }
  const m = /^Standard_[A-Za-z]+?(\d+)/.exec(size || '');
  return m ? Number(m[1]) : 0;
}
function memoryOf(size) { const m = NTX_SIZE.exec(String(size || '')); return m ? Number(m[2]) : 0; }
async function api(path, body) {
  const opts = body === undefined ? { cache: 'no-store' } :
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  const res = await fetch(API + path, opts);
  if (res.status === 401) {  // the appliance session ended: sign in again, then come back here
    location.href = '/login?next=' + encodeURIComponent(location.pathname);
    return { ok: false, message: 'Signed out.' };
  }
  let data;
  try { data = await res.json(); } catch (err) { data = { ok: false, message: `The appliance answered ${res.status}.` }; }
  return data;
}

// ----------------------------------------------------------------------------- draft model

const NESTED = ['aws', 'gcp', 'nutanix', 'vsphere', 'proxmox', 'obux']; // blocks merged per key; the draft keeps their keys flat as "block.key"
const isSet = (v) => v !== undefined && v !== null && v !== '';
function flatten(obj) {
  const out = {};
  for (const [k, v] of Object.entries(obj || {})) {
    if (NESTED.includes(k) && v && typeof v === 'object' && !Array.isArray(v)) for (const [sk, sv] of Object.entries(v)) out[`${k}.${sk}`] = sv;
    else out[k] = v;
  }
  return out;
}
function nest(flat) {
  const out = {};
  for (const [k, v] of Object.entries(flat)) {
    if (!isSet(v)) continue;
    const dot = k.indexOf('.');
    if (dot > 0) (out[k.slice(0, dot)] = out[k.slice(0, dot)] || {})[k.slice(dot + 1)] = v;
    else out[k] = v;
  }
  // top-level settings first, then the nested blocks (as the benchmarkle examples are written)
  return Object.fromEntries(Object.entries(out).sort((a, b) => (typeof a[1] === 'object') - (typeof b[1] === 'object')));
}
// Every setting of the cloud pinned: the file's value, else the built-in default. Optional settings without a
// built-in default (AWS IOPS and throughput) stay unset. Keys that aren't settings of the cloud are kept, so the
// schema check reports them.
function flatDefaults(defaults, c) {
  const flat = flatten(defaults);
  const builtin = flatten((ctx.clouds && ctx.clouds[c] && ctx.clouds[c].builtin_defaults) || {});
  const out = {};
  for (const key of CLOUDS[c].fixed) out[key] = key in flat ? flat[key] : builtin[key];
  for (const [key, v] of Object.entries(flat)) if (!(key in out) && key !== 'name') out[key] = v;
  return out;
}
function flatScenario(sc) {
  const s = flatten(sc);
  delete s.name;
  return { name: sc.name || '', s };
}
function blankDraft(c) {
  c = cloudOf({ cloud: c });
  return {
    v: 1, cloud: c, mode: 'new', path: '', branch: '', prNumber: null, prUrl: '', template: '', origId: '',
    question: '', title: '', id: '', idTouched: false,
    defaults: flatDefaults({ vm_count: 10, obux: { timeout_minutes: 60 } }, c),
    vary: [], values: {}, aa: false,
    scenarios: [],
    execution: clone(ctx.default_execution),
    influx: clone(ctx.influx_placeholder),
    step: 0, validate: true, prTitle: '', prBody: '', prBodyTouched: false, check: null, checkKey: '', submitted: null,
  };
}
function draftFromFile(cfg, meta) {
  const r = cfg.research || {};
  const d = blankDraft(r.cloud);
  Object.assign(d, meta || {});
  d.question = r.description || ''; d.title = r.title || ''; d.id = r.id || ''; d.idTouched = true;
  d.defaults = flatDefaults(cfg.defaults || {}, d.cloud);
  d.scenarios = (cfg.scenarios || []).map(flatScenario);
  d.vary = [...new Set(d.scenarios.flatMap((sc) => Object.keys(sc.s)))];
  d.values = {};
  for (const key of d.vary) d.values[key] = [...new Set(d.scenarios.map((sc) => (key in sc.s ? sc.s[key] : d.defaults[key])))].filter(isSet);
  d.execution = Object.assign(clone(ctx.default_execution), cfg.execution || {});
  if (meta && meta.keepInflux && cfg.influx) d.influx = clone(cfg.influx);
  return d;
}
function effective(sc) { return Object.assign({}, draft.defaults, sc.s, { name: sc.name }); }
function toFile(d) {
  const research = { id: d.id, title: d.title };
  if (d.question.trim()) research.description = d.question.trim();
  if (cloudOf(d) !== 'azure') research.cloud = cloudOf(d); // Azure is the default: no cloud key
  const flat = Object.assign({}, d.defaults);
  if (!flat['obux.email']) delete flat['obux.email'];
  const defaults = nest(flat);
  defaults.obux = defaults.obux || {};
  const scenarios = d.scenarios.map((sc) => Object.assign({ name: sc.name }, nest(sc.s)));
  return { research, influx: d.influx, defaults, scenarios, execution: d.execution };
}
// AWS and GCP: a volume type that takes no IOPS or throughput drops them (as the cloud requires), like ephemeral does
// on Azure. GCP: a zone that isn't in the region is dropped too (the default zone of the region is then used).
function fixVolume(obj) {
  const type = obj['aws.root_volume_type'];
  if (type === 'gp2') delete obj['aws.root_volume_iops'];
  if (type && type !== 'gp3') delete obj['aws.root_volume_throughput'];
  const disk = obj['gcp.boot_disk_type'];
  if (/^pd-(balanced|ssd|standard)$/.test(disk || '')) delete obj['gcp.boot_disk_iops'];
  if (disk && disk !== 'hyperdisk-balanced') delete obj['gcp.boot_disk_throughput'];
  if (isSet(obj['gcp.zone']) && isSet(obj.location) && !String(obj['gcp.zone']).startsWith(`${obj.location}-`)) delete obj['gcp.zone'];
}
// Settings whose change runs fixVolume (and redraws the step).
const fixes = (key) => key === 'aws.root_volume_type' || key === 'gcp.boot_disk_type' || (key === 'location' && cloudOf(draft) === 'gcp');
function saveNow() {
  clearTimeout(saveTimer);
  try {
    localStorage.setItem(STORE, JSON.stringify(draft));
    document.getElementById('saved').textContent = `draft saved ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
    return true;
  } catch (err) { return false; /* storage full or disabled: the draft lives only in this window */ }
}
function save() { clearTimeout(saveTimer); saveTimer = setTimeout(saveNow, 300); }
function changed(full) { save(); if (full) render(); else { renderNav(); renderSummary(); } }

// ----------------------------------------------------------------------------- rules (the guides as checks)

function schemaErrors(schema, value, node, path, root) {
  root = root || schema; node = node || schema; path = path || '';
  if (node.$ref) {
    let target = root;
    for (const part of node.$ref.replace(/^#\//, '').split('/')) target = target[part];
    return schemaErrors(schema, value, target, path, root);
  }
  let errors = [];
  for (const sub of node.allOf || []) errors = errors.concat(schemaErrors(schema, value, sub, path, root));
  const where = path || '/';
  const t = node.type;
  if (t === 'object' || node.properties || node.required) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return errors.concat(`${where}: must be an object`);
    for (const key of node.required || []) if (!(key in value)) errors.push(`${where}: ${key} is required`);
    const props = node.properties || {};
    for (const [key, sub] of Object.entries(value)) {
      if (props[key]) errors = errors.concat(schemaErrors(schema, sub, props[key], `${path}/${key}`, root));
      else if (node.additionalProperties === false && !(node.allOf || []).some((b) => (b.properties && key in b.properties) || b.$ref)) errors.push(`${where}: unknown key ${key}`);
    }
  } else if (t === 'array') {
    if (!Array.isArray(value)) return errors.concat(`${where}: must be a list`);
    if (value.length < (node.minItems || 0)) errors.push(`${where}: needs at least ${node.minItems} item(s)`);
    value.forEach((item, i) => { errors = errors.concat(schemaErrors(schema, item, node.items || {}, `${path}/${i}`, root)); });
  } else if (t === 'integer') {
    if (!Number.isInteger(value)) return errors.concat(`${where}: must be a whole number`);
  } else if (t === 'string') {
    if (typeof value !== 'string') return errors.concat(`${where}: must be text`);
    if (value.length < (node.minLength || 0) || value.length > (node.maxLength || 1e6)) errors.push(`${where}: length must be ${node.minLength || 0}-${node.maxLength || '...'}`);
    if (node.pattern && !new RegExp(node.pattern).test(value)) errors.push(`${where}: doesn't match ${node.pattern}`);
  }
  if (node.enum && !node.enum.includes(value)) errors.push(`${where}: must be one of ${node.enum.join(', ')}`);
  if (typeof value === 'number') {
    if (node.minimum !== undefined && value < node.minimum) errors.push(`${where}: at least ${node.minimum}`);
    if (node.maximum !== undefined && value > node.maximum) errors.push(`${where}: at most ${node.maximum}`);
  }
  return errors;
}

function estimate() {
  const scs = draft.scenarios.map(effective);
  const attempts = draft.execution.max_attempts || 1;
  let deployments = 0, peak = 0, peakMem = 0, worstScenario = 0, total = 0, totalRetries = 0;
  for (const sc of scs) {
    const n = Number(sc.vm_count) || 1;
    const t = Number(sc['obux.timeout_minutes']) || 60;
    deployments += n;
    peak = Math.max(peak, n * vcpusOf(sc.vm_size, sc.location));
    peakMem = Math.max(peakMem, n * memoryOf(sc.vm_size));
    worstScenario = Math.max(worstScenario, attempts * (SETUP_MIN + t));
    total += SETUP_MIN + t;
    totalRetries += attempts * (SETUP_MIN + t);
  }
  return { scenarios: scs.length, deployments, peak, peakMem, worstScenario, total, totalRetries, maxVms: Math.max(0, ...scs.map((s) => Number(s.vm_count) || 1)) };
}

function checks() {
  const out = [];
  const add = (level, step, text, checklist) => out.push({ level, step, text, checklist });
  const d = draft;
  const file = toFile(d);
  const scs = d.scenarios.map(effective);
  const ids = new Set((ctx.research || []).map((r) => r.id).filter(Boolean));
  const c = cloud();
  const aws = cloudOf(d) === 'aws', gcp = cloudOf(d) === 'gcp', azure = cloudOf(d) === 'azure', ntx = cloudOf(d) === 'nutanix', vsp = cloudOf(d) === 'vsphere', pve = cloudOf(d) === 'proxmox';
  // 0 the cloud itself (a draft from before benchmarkle's ref lost the cloud, or an older appliance)
  if (!offered(cloudOf(d))) add('fail', 1, `${c.label} research can't run: ${unavailableReason(cloudOf(d))}. Switch the cloud, or wait until benchmarkle has it.`);
  // 1 question
  if (d.question.trim()) add('ok', 1, 'One question, written in the description', true);
  else add('warn', 1, 'Write the question down (research.description): it is shown in the plan summary and helps whoever reads the data later', true);
  if (/\b(best|which .* and)\b/i.test(d.question) && d.vary.length > 1) add('warn', 1, 'The question sounds broad: one question with one variable gives the cleanest result');
  if (d.title.length >= 3 && d.title.length <= 120) add('ok', 1, 'Clear title (3-120 characters)', true);
  else add('fail', 1, 'Title: 3-120 characters', true);
  if (!SLUG40.test(d.id)) add('fail', 1, 'Id: lowercase a-z, 0-9 and -, max 40 characters', true);
  else if (d.mode === 'new' && ids.has(d.id)) add('fail', 1, `Id ${d.id} is already used by a research file: use a new id for a new question`, true);
  else if (d.mode !== 'new' && d.id !== d.origId && ids.has(d.id)) add('fail', 1, `Id ${d.id} is already used by another research file`, true);
  else add('ok', 1, 'New, valid research id', true);
  if (d.mode === 'edit' && d.id === d.origId) add('warn', 1, 'Editing an existing research: past runs of this id get mixed with new ones in the analysis. Change the id if the question changed');
  // 2 fixed settings
  const unset = c.fixed.filter((k) => !setting(k).optional && k !== 'obux.email' && !isSet(d.defaults[k]));
  if (unset.length) add('fail', 2, `Fixed settings without a value: ${unset.map((k) => setting(k).label).join(', ')}`, true);
  else add('ok', 2, 'Every setting pinned in defaults (the builder writes all of them)', true);
  if (azure) for (const sc of scs) {
    const lvl = BAD_DISK_TYPES[sc.os_disk_type];
    if (lvl === 'fail') add('fail', sc === scs[0] ? 2 : 4, `${sc.name || 'defaults'}: PremiumV2_LRS can't be an OS disk (fails at deploy time)`);
    if (lvl === 'warn') add('warn', 2, `${sc.name}: ${sc.os_disk_type}: the Terraform sets no zones; zonal setups are untested`);
    if (sc.os_disk_placement && sc.os_disk_placement !== 'None') {
      if (sc.os_disk_type !== 'Standard_LRS' || sc.os_disk_caching !== 'ReadOnly') add('fail', 4, `${sc.name}: an ephemeral OS disk needs os_disk_type Standard_LRS and caching ReadOnly`, true);
      if (!/^Standard_[A-Za-z]+\d+[a-z]*d[a-z]*(_|$)/.test(sc.vm_size)) add('warn', 4, `${sc.name}: ${sc.vm_size} may have no local disk for an ephemeral OS disk (look for the "d" as in D4ads_v6); the Azure check confirms`);
    }
    if (/^win10-/.test(sc.image_sku) && !/-g2$/.test(sc.image_sku) && /_v[5-7]$/.test(sc.vm_size)) add('warn', 2, `${sc.name}: v5-v7 sizes need a Generation 2 image: use the -g2 Windows 10 SKU`);
    if (/^Standard_B/i.test(sc.vm_size)) add('warn', 2, `${sc.name}: burstable B-series sizes depend on CPU credits; results vary with credit balance (catalogue 2.6)`);
    if (/Server/i.test(sc.image_publisher)) add('warn', 2, `${sc.name}: Windows Server images are untested as a desktop OS (catalogue 1.5)`);
  }
  if (aws) scs.forEach((sc, i) => {
    // The volume rules of Benchmarkle.psm1 (Test-ScenarioSetting), after merging defaults and the scenario.
    const own = d.scenarios[i].s;
    const type = sc['aws.root_volume_type'];
    const iops = sc['aws.root_volume_iops'], tput = sc['aws.root_volume_throughput'];
    const inherited = (k) => (k in own ? '' : ', inherited from the fixed settings: a scenario can\'t remove it, so leave it out of the fixed settings and set it per scenario');
    if ((type === 'io1' || type === 'io2') && !isSet(iops)) add('fail', 4, `${sc.name}: ${type} needs Volume IOPS (aws.root_volume_iops)`, true);
    if (type === 'gp2' && isSet(iops)) add('fail', i || 'aws.root_volume_iops' in own ? 4 : 2, `${sc.name}: gp2 takes no IOPS (${iops}${inherited('aws.root_volume_iops')})`, true);
    if (type !== 'gp3' && isSet(tput)) add('fail', i || 'aws.root_volume_throughput' in own ? 4 : 2, `${sc.name}: throughput is gp3 only, not ${type} (${tput} MB/s${inherited('aws.root_volume_throughput')})`, true);
    const perGib = EBS_IOPS_PER_GIB[type];
    if (perGib && isSet(iops) && iops > perGib * sc.os_disk_size_gb) add('fail', 4, `${sc.name}: ${iops} IOPS on ${sc.os_disk_size_gb} GiB is over ${type}'s ${perGib} IOPS per GiB (fails at deploy time): raise the volume size`);
    if (type === 'gp3' && isSet(tput) && tput > 0.25 * (isSet(iops) ? iops : 3000)) add('fail', 4, `${sc.name}: gp3 allows at most 0.25 MB/s per IOPS: ${tput} MB/s needs ${Math.ceil(tput * 4)} IOPS (fails at deploy time)`);
    const family = String(sc.vm_size || '').split('.')[0];
    if (/^[a-z]+\d+g[a-z]*$/.test(family)) add('fail', 4, `${sc.name}: ${sc.vm_size} is Graviton (Arm64): there are no Windows AMIs for it`);
    if (/^g\d/.test(family)) add('warn', 4, `${sc.name}: GPU instance types get no driver and no GPU counters (catalogue 7.x)`);
    if (/^t\d/.test(family)) add('warn', 2, `${sc.name}: T-family instances run in unlimited mode: results show full speed, not the baseline, and CPU above it is billed extra (catalogue 2.6)`);
    if (/-flex$/.test(family)) add('warn', 2, `${sc.name}: flex instances reach full CPU speed most of the time, not all of it: compare the spread too (catalogue 2.7)`);
    if (/\.metal/.test(sc.vm_size)) add('warn', 2, `${sc.name}: bare metal types are untested`);
    if (/-Core-/i.test(sc['aws.ami_name'])) add('fail', 2, `${sc.name}: a Windows Server Core AMI has no desktop: every VM fails the benchmark`);
    else if (sc['aws.ami_owner'] === 'amazon' && !/^Windows_Server-2025-English-Full-/.test(sc['aws.ami_name'] || '')) add('warn', 2, `${sc.name}: only Windows Server 2025 Full has run end to end: start another AMI with a small pilot`);
  });
  if (gcp) {
    add('warn', 2, 'Nothing has run on GCP yet (benchmarkle docs/gcp/README.md): start with a small pilot (vm_count 2, max_attempts 1) and read the logs');
    scs.forEach((sc, i) => {
      // The boot disk and zone rules of Benchmarkle.psm1 (Test-ScenarioSetting), after merging defaults and the scenario.
      const own = d.scenarios[i].s;
      const type = sc['gcp.boot_disk_type'];
      const iops = sc['gcp.boot_disk_iops'], tput = sc['gcp.boot_disk_throughput'], zone = sc['gcp.zone'];
      const inherited = (k, what) => (k in own ? '' : `, inherited from the fixed settings: a scenario can't remove it, so ${what}`);
      const step = (k) => (i || k in own ? 4 : 2);
      if (type === 'pd-extreme' && !isSet(iops)) add('fail', 4, `${sc.name}: pd-extreme needs Boot disk IOPS (gcp.boot_disk_iops)`, true);
      if (/^pd-(balanced|ssd|standard)$/.test(type || '') && isSet(iops)) add('fail', step('gcp.boot_disk_iops'), `${sc.name}: ${type} takes no IOPS (${iops}${inherited('gcp.boot_disk_iops', 'leave it out of the fixed settings and set it per scenario')})`, true);
      if (type !== 'hyperdisk-balanced' && isSet(tput)) add('fail', step('gcp.boot_disk_throughput'), `${sc.name}: throughput is hyperdisk-balanced only, not ${type} (${tput} MB/s${inherited('gcp.boot_disk_throughput', 'leave it out of the fixed settings and set it per scenario')})`, true);
      if (isSet(zone) && !String(zone).startsWith(`${sc.location}-`)) add('fail', step('gcp.zone'), `${sc.name}: zone ${zone} is not in region ${sc.location}${inherited('gcp.zone', 'a scenario in another region must set its own zone')}`, true);
      const size = String(sc.vm_size || '');
      const series = size.split('-')[0];
      if (/^[a-z]\d+a$/.test(series)) add('fail', 4, `${sc.name}: ${size} is Arm64: there are no Windows images for it`);
      if (GCP_HYPERDISK_ONLY.includes(series) && /^pd-/.test(type || '')) add('warn', 4, `${sc.name}: ${series.toUpperCase()} machine types take only Hyperdisk, not ${type} (fails at deploy time): use hyperdisk-balanced`);
      if (GCP_PD_ONLY.includes(series) && type === 'hyperdisk-balanced') add('warn', 4, `${sc.name}: ${series.toUpperCase()} machine types take only Persistent Disk (pd-*), not Hyperdisk (fails at deploy time)`);
      if (type === 'pd-extreme' && !/^m\d/.test(series) && vcpusOf(size, sc.location) < 64) add('warn', 4, `${sc.name}: pd-extreme only works on large machine types (N2 with 64+ vCPUs, M-series): ${size} fails at deploy time`);
      if (type === 'hyperdisk-balanced' && (!isSet(iops) || !isSet(tput))) add('warn', 2, `${sc.name}: set Boot disk IOPS and throughput for hyperdisk-balanced: GCE's defaults depend on the disk size and reading them back into disk_sku is untested`);
      if (type === 'pd-standard') add('warn', 2, `${sc.name}: pd-standard is a hard disk: configure (Windows Update) can take much longer, so check the time budget (catalogue 3.1)`);
      if (/^(e2-(micro|small|medium)|f1-micro|g1-small)$/.test(size)) add('warn', 2, `${sc.name}: ${size} is a shared-core type, too small for Windows with OBUX (catalogue 2.6)`);
      else if (series === 'e2') add('warn', 2, `${sc.name}: E2 runs on whatever Intel or AMD platform GCE has, on a shared host: compare the spread too, and use more VMs (catalogue 2.6)`);
      if (/^[ag]\d+$/.test(series)) add('warn', 4, `${sc.name}: accelerator (GPU) machine types get no driver and no GPU counters (catalogue 7.x)`);
      const image = String(sc['gcp.image'] || sc['gcp.image_family'] || '');
      if (/(^|-)core(-|$)/.test(image)) add('fail', 2, `${sc.name}: a Windows Server Core image has no desktop: every VM fails the benchmark`);
      if (sc['gcp.image_project'] && sc['gcp.image_project'] !== 'windows-cloud') add('warn', 2, `${sc.name}: a custom image must keep the windows-server license, be x86_64 and run the GCE Windows guest environment; start with a small pilot (catalogue 1.3)`);
    });
  }
  if (pve) add('warn', 2, 'Proxmox VE support in benchmarkle is new (docs/proxmox/README.md): run proxmox-environment-test first, then a small pilot (vm_count 2, max_attempts 1)');
  if (ntx) add('warn', 2, 'Nutanix support in benchmarkle is new (docs/nutanix/README.md): run nutanix-environment-test first, then a small pilot (vm_count 2, max_attempts 1)');
  if (c.coresKey) {
    scs.forEach((sc, i) => {
      // The VM shape rules of Benchmarkle.psm1 (Test-ScenarioSetting), after merging defaults and the scenario; the
      // schema reports a shape or image that doesn't match its pattern.
      const own = d.scenarios[i].s;
      const step = (k) => (i || k in own ? 4 : 2);
      const m = NTX_SIZE.exec(String(sc.vm_size || ''));
      if (!m) return;
      const vcpus = Number(m[1]), mem = Number(m[2]), cps = Number(sc[c.coresKey]) || 1;
      if (vcpus % cps) add('fail', step(c.coresKey), `${sc.name}: ${vcpus} vCPUs aren't divisible by ${cps} cores per socket`, true);
      if (/^windows-desktop-11/.test(sc.image_sku || '') && (vcpus < 2 || mem < 4 || Number(sc.os_disk_size_gb) < 64)) {
        add('fail', step('image_sku'), `${sc.name}: Windows 11 needs at least 2 vCPUs, 4 GB memory and a 64 GB OS disk`, true);
      }
    });
    if (scs.some((s) => /^windows-desktop-11/.test(s.image_sku || ''))) add('info', 2, 'Windows 11 clones have no vTPM: TPM-based features are missing, so it isn\'t like-for-like with a Windows 11 VM that has one');
  }
  if (vsp) {
    const acc = cloudCtx().account || {};
    const hostsKnown = cloudCtx().regions || [];
    scs.forEach((sc, i) => {
      // benchmarkle's vSphere rules (Test-ScenarioSetting, New-ScenarioInput) after merging defaults and the scenario
      const own = d.scenarios[i].s;
      const step = (k) => (i || k in own ? 4 : 2);
      const full = sc['vsphere.clone'] === 'full';
      if ((sc['vsphere.disk_provisioning'] || 'thin') !== 'thin' && !full) add('fail', step('vsphere.disk_provisioning'), `${sc.name}: ${sc['vsphere.disk_provisioning']} provisioning needs a full clone (a linked clone is a thin delta disk)`, true);
      if (sc['vsphere.latency_sensitivity'] === 'high' && sc['vsphere.memory_reservation'] !== true) add('fail', step('vsphere.latency_sensitivity'), `${sc.name}: high latency sensitivity needs the memory reservation`, true);
      const lim = Number(sc['vsphere.cpu_limit_mhz']), res = Number(sc['vsphere.cpu_reservation_mhz']) || 0;
      if (isSet(sc['vsphere.cpu_limit_mhz']) && lim >= 0 && res > lim) add('fail', step('vsphere.cpu_limit_mhz'), `${sc.name}: the CPU reservation (${res} MHz) is above the CPU limit (${lim} MHz)`, true);
      if (!full) {
        const want = VS_TEMPLATE_GB(sc.image_sku);
        if (Number(sc.os_disk_size_gb) !== want) add('fail', step('os_disk_size_gb'), `${sc.name}: a linked clone keeps the template's ${want} GB disk (vSphere can't grow a delta disk): set os_disk_size_gb ${want}, or a full clone`, true);
        const ds = sc['vsphere.datastore'];
        if (isSet(ds) && acc.datastore && ds !== acc.datastore) add('fail', step('vsphere.datastore'), `${sc.name}: a linked clone stays on the template's datastore ${acc.datastore}: ${ds} needs a full clone`, true);
        const host = hostsKnown.find((x) => x.name === sc.location);
        if (host && acc.datastore && host.datastores && !host.datastores.includes(acc.datastore)) add('fail', step('location'), `${sc.name}: host ${sc.location} doesn't mount the template's datastore ${acc.datastore}: a linked clone needs it, so use a full clone`, true);
      }
    });
  }
  if (pve) {
    const acc = cloudCtx().account || {};
    const nodesKnown = cloudCtx().regions || [];
    scs.forEach((sc, i) => {
      // benchmarkle's Proxmox VE rules (Test-ScenarioSetting, New-ScenarioInput, framework-limits.md) after merging
      const own = d.scenarios[i].s;
      const step = (k) => (i || k in own ? 4 : 2);
      const m = NTX_SIZE.exec(String(sc.vm_size || ''));
      const vcpus = m ? Number(m[1]) : 0, mem = m ? Number(m[2]) : 0;
      const balloon = sc['proxmox.balloon_min_gb'];
      if (m && isSet(balloon) && Number(balloon) >= mem) add('fail', step('proxmox.balloon_min_gb'), `${sc.name}: the ballooning minimum (${balloon} GB) must be below the ${mem} GB of ${sc.vm_size}`, true);
      if (m && Number(sc['proxmox.cpu_limit']) > vcpus) add('fail', step('proxmox.cpu_limit'), `${sc.name}: the CPU limit (${sc['proxmox.cpu_limit']}) is above the ${vcpus} vCPUs of ${sc.vm_size}`, true);
      const full = sc['proxmox.clone'] === 'full';
      const storage = sc['proxmox.storage'] || acc.storage;
      const moved = !full && isSet(sc['proxmox.storage']) && acc.storage && sc['proxmox.storage'] !== acc.storage;
      if (moved) add('fail', step('proxmox.storage'), `${sc.name}: a linked clone stays on the template's storage ${acc.storage} (PROXMOX_STORAGE): ${sc['proxmox.storage']} needs a full clone`, true);
      const node = nodesKnown.find((x) => x.name === (sc.location || acc.node));
      const st = node && storage && (node.storages || []).map((x) => (typeof x === 'string' ? { name: x } : x)).find((x) => x.name === storage);
      if (node && storage && node.storages && node.storages.length && !st) add('warn', step(isSet(sc['proxmox.storage']) ? 'proxmox.storage' : 'location'), `${sc.name}: node ${node.name} has no storage ${storage} for VM disks (as the appliance last saw it)`);
      if (!full && !moved && st && st.type && !PVE_BLOCK_STORAGE.includes(st.type)) add('fail', step('proxmox.clone'), `${sc.name}: ${storage} is ${st.type} storage, which can't make a linked clone of the raw template disk (fails at terraform apply): use a full clone, or LVM-thin, ZFS or Ceph RBD`, true);
      const cpus = (nodesKnown[0] && nodesKnown[0].cpu_types) || [];
      if (cpus.length && isSet(sc['proxmox.cpu_type']) && !cpus.includes(sc['proxmox.cpu_type'])) add('warn', step('proxmox.cpu_type'), `${sc.name}: CPU type ${sc['proxmox.cpu_type']} isn't one the node offers`);
      if (String(sc['proxmox.cpu_type']) === 'host') add('info', step('proxmox.cpu_type'), `${sc.name}: CPU type host ties the results to that node's CPU model: note it in the description`);
      if (sc['proxmox.disk_cache'] === 'unsafe') add('warn', step('proxmox.disk_cache'), `${sc.name}: unsafe caching ignores flushes: fast, but not how anyone runs production`);
    });
  }
  if (vsp || pve) {
    const labels = scs.map((sc) => recordedLabels(cloudOf(d), sc));
    const seen = {};
    labels.forEach((l, i) => {
      const key = `${l.sku}|${l.disk}|${scs[i].image_sku}|${scs[i].os_disk_size_gb}`;
      if (seen[key] !== undefined && !d.aa) add('warn', 4, `${scs[seen[key]].name} and ${scs[i].name} get the same labels (${l.sku}, ${l.disk}): the analysis can't tell them apart, only their names`);
      else seen[key] = i;
    });
  }
  if (c.onprem) {
    add('info', 1, 'Results depend on your hardware and compare only within one environment: write the CPU, memory, disks and hypervisor version into the description, as nothing records them');
    if (new Set(scs.map((s) => Number(s.vm_count) || 1)).size > 1) add('warn', 4, 'vm_count differs between scenarios: on your own hosts it is the load as well as the sample size, so the scenarios measure different contention (catalogue 6.4 does this on purpose)');
  }
  if (d.influx.url === ctx.influx_placeholder.url) add('info', 2, 'influx.url is the placeholder: your environment\'s INFLUX_URL replaces it at run time');
  if (!d.defaults['obux.email']) add('info', 2, 'No OBUX email: the environment\'s OBUX_EMAIL is used (Setup > Set up environment)');
  // 3-4 scenarios
  if (scs.length < 2) add('fail', 4, 'At least 2 scenarios: the analysis compares with a baseline (use an A/A pair for a single setup)', true);
  else add('ok', 4, `Baseline first: ${scs[0].name || '(unnamed)'}`, true);
  const names = d.scenarios.map((s) => s.name);
  const badNames = names.filter((n) => !SLUG24.test(n));
  if (badNames.length) add('fail', 4, `Scenario names: lowercase a-z, 0-9 and -, max 24 (${badNames.map((n) => n || '(empty)').join(', ')})`, true);
  else if (new Set(names).size !== names.length) add('fail', 4, 'Scenario names must be unique', true);
  else if (names.some((n) => /^(test|scenario|s|run)?-?\d+$/.test(n))) add('warn', 4, 'Name scenarios after the difference (premium-512-readonly, not test2)', true);
  else if (scs.length) add('ok', 4, 'Scenario names are valid and unique', true);
  const varied = c.vary.filter((k) => new Set(scs.map((s) => JSON.stringify(s[k]))).size > 1);
  const unrecorded = varied.filter((k) => c.unrecorded.has(k));
  if (unrecorded.length) add('warn', 4, `${unrecorded.map((k) => setting(k).label).join(', ')} isn't recorded in InfluxDB: the scenario name is the only label`);
  if (varied.length && !varied.some((k) => c.focus.has(k))) add('warn', 4, `Only ${c.noFocus} differ: the analysis still compares disk, CPU and memory, but its summary has no focus and only the scenario names tell what was varied`);
  if (aws && varied.includes('os_disk_size_gb') && scs.every((s) => s['aws.root_volume_type'] === 'gp3') && !varied.some((k) => /iops|throughput/.test(k))) {
    add('warn', 4, 'gp3 performance does not depend on the volume size: a gp3 size test measures nothing (use gp2, catalogue 3.3)');
  }
  if (gcp && varied.includes('os_disk_size_gb') && scs.every((s) => s['gcp.boot_disk_type'] === 'hyperdisk-balanced') && !varied.some((k) => /iops|throughput/.test(k))) {
    add('warn', 4, 'Hyperdisk Balanced performance is set, not sized: a size test measures almost nothing (use pd-balanced, catalogue 3.3)');
  }
  if (gcp && varied.includes('vm_size') && scs.some((s) => !isSet(s['gcp.zone']))) {
    add('warn', 4, 'No zone pinned: each machine type gets the first zone of the region that offers it, which can differ between types and isn\'t recorded. Set a zone that offers all of them (Fixed settings)');
  }
  if (scs.length > 1 && !varied.length) add('info', 4, 'Nothing differs between the scenarios: an A/A noise-floor test');
  if (scs.length > 2) add('info', 4, 'More than 2 scenarios: report.md shows Δ% only against the first comparison; all comparisons are in data.json');
  if (varied.length > 1) add('info', 4, 'Several settings vary: scenarios run hours apart, so alternate the variants to spread drift');
  // 5 sample and time
  const counts = scs.map((s) => Number(s.vm_count) || 1);
  const minCount = counts.length ? Math.min(...counts) : 0;
  if (minCount && minCount < 2) add('fail', 5, 'vm_count at least 2: the analysis needs 2 successful VMs per scenario', true);
  else if (minCount && minCount < 5) add('warn', 5, 'vm_count at least 5, preferably 10', true);
  else if (minCount) add('ok', 5, `vm_count ${minCount === Math.max(...counts) ? minCount : `${minCount}-${Math.max(...counts)}`}`, true);
  const mf = d.execution.max_failed_vms;
  if (minCount && mf >= minCount) add('fail', 5, `max_failed_vms (${mf}) must be below the smallest vm_count (${minCount}), or an attempt where every VM failed counts as valid`, true);
  else if (minCount && mf > Math.ceil(minCount * 0.4)) add('warn', 5, `max_failed_vms ${mf} is high for ${minCount} VMs (about 20-30% is reasonable)`);
  else if (minCount) add('ok', 5, `max_failed_vms ${mf} is below the smallest vm_count`, true);
  const est = estimate();
  if (est.worstScenario > JOB_LIMIT_MIN) add('fail', 5, `A scenario can take ${fmtMin(est.worstScenario)} with retries: over the ${JOB_LIMIT_MIN}-minute job limit (lower the OBUX timeout or the attempts)`, true);
  else if (est.worstScenario > JOB_LIMIT_MIN * 0.8) add('warn', 5, `A scenario can take ${fmtMin(est.worstScenario)} with retries: close to the ${JOB_LIMIT_MIN}-minute job limit`, true);
  else if (scs.length) add('ok', 5, `Attempts × time per scenario (${fmtMin(est.worstScenario)}) under ${JOB_LIMIT_MIN} minutes`, true);
  if (est.maxVms > 50) add('warn', 5, 'More than 50 VMs: Ansible works in batches, so the VMs no longer start OBUX together');
  if (gcp && est.maxVms > 8) add('info', 5, `Every GCP VM has an external IP: the region's IN_USE_ADDRESSES quota must allow ${est.maxVms} (new projects often have 8)`);
  // 6 check
  const json = JSON.stringify(file);
  if (/github_pat_|ghp_[A-Za-z0-9]{20}|sk-ant-|-----BEGIN/.test(json)) add('fail', 6, 'The file looks like it contains a secret', true);
  else add('ok', 6, 'No secrets in the file', true);
  const schema = cloudCtx().schema;
  if (schema) for (const e of schemaErrors(schema, file)) add('fail', /^\/research/.test(e) ? 1 : /^\/defaults/.test(e) ? 2 : /^\/execution/.test(e) ? 5 : 4, `Schema: ${e}`);
  else if (offered(cloudOf(d))) add('warn', 6, `The ${c.label} schema couldn't be read: the file is checked when you submit it`);
  if (checkFresh()) {
    for (const r of d.check.results) add(r.level, 6, `${c.label}: ${r.text}`);
  } else add('warn', 6, `${c.label} not checked yet: ${c.check} (Check step)`, true);
  return out;
}
// What the cloud check looked at: a check is stale when one of these changed.
function checkKey() {
  return JSON.stringify([cloudOf(draft), draft.scenarios.map((sc) => {
    const e = effective(sc);
    if (cloudOf(draft) === 'nutanix') return [e.location, e.vm_size, e.vm_count, e.image_sku, e.os_disk_size_gb, e['nutanix.cores_per_socket']];
    if (cloudOf(draft) === 'vsphere') return [e.location, e.vm_size, e.vm_count, e.image_sku, e.os_disk_size_gb, ...VSPHERE.fixed.filter((k) => k.startsWith('vsphere.')).map((k) => e[k])];
    if (cloudOf(draft) === 'proxmox') return [e.location, e.vm_size, e.vm_count, e.image_sku, e.os_disk_size_gb, ...PROXMOX.fixed.filter((k) => k.startsWith('proxmox.')).map((k) => e[k])];
    if (cloudOf(draft) === 'gcp') return [e.location, e['gcp.zone'], e.vm_size, e.vm_count, e['gcp.image_project'], e['gcp.image_family'], e['gcp.image'], e['gcp.boot_disk_type'], e['gcp.boot_disk_iops'], e['gcp.boot_disk_throughput'], e.os_disk_size_gb];
    return cloudOf(draft) === 'aws'
      ? [e.location, e.vm_size, e.vm_count, e['aws.ami_owner'], e['aws.ami_name'], e['aws.root_volume_type'], e['aws.root_volume_iops'], e['aws.root_volume_throughput'], e.os_disk_size_gb]
      : [e.location, e.vm_size, e.vm_count, e.image_publisher, e.image_offer, e.image_sku, e.image_version, e.os_disk_placement, e.os_disk_size_gb];
  })]);
}
const checkFresh = () => !!(draft.check && draft.checkKey === checkKey());
const RANK = { fail: 0, warn: 1, info: 2, ok: 3 };
function stepLevel(list, step) {
  const own = list.filter((c) => c.step === step);
  if (own.some((c) => c.level === 'fail')) return 'fail';
  if (own.some((c) => c.level === 'warn')) return 'warn';
  return own.length ? 'ok' : '';
}

// ----------------------------------------------------------------------------- frame: nav and summary

function render() {
  renderNav(); renderStep(); renderSummary();
}
const started = () => draft && (draft.title || draft.id || draft.scenarios.length);
function renderNav() {
  const list = started() ? checks() : [];
  const nav = document.getElementById('steps');
  put(nav, ...STEPS.map((name, i) => h('button', {
    type: 'button', class: `step ${draft && draft.step === i ? 'current' : ''} ${stepLevel(list, i)}`,
    disabled: !draft && i > 0, onclick: () => { draft.step = i; changed(true); },
  }, h('span', { class: 'dot' }), `${i + 1}  ${name}`)));
  if (!ctx) return;
  const c = cloud(), docs = cloudCtx(), shared = ctx.shared_docs || {};
  const cloudDocs = docs.docs || {};
  put(document.getElementById('cloud'), draft ? h('span', { class: `badge cloud ${cloudOf(draft)}` }, c.label) : null);
  put(document.getElementById('guides'), ...[
    [shared.designing, 'Designing a research'],
    [cloudDocs.readme && `${cloudDocs.readme}#settings-reference`, `${c.label} settings reference`],
    [cloudDocs.catalogue, `${c.label} scenario catalogue`],
    [shared.limits, 'Framework limits'],
    [cloudDocs.limits, `${c.label} framework limits`],
    [shared.index, 'All documentation'],
  ].filter(([href]) => href).map(([href, label]) => h('a', { href, target: '_blank', rel: 'noopener' }, label, ' ↗')));
}
function renderSummary() {
  const box = document.getElementById('summary');
  if (!draft) { put(box); return; }
  const banner = prBanner();
  if (!started()) {
    put(box, banner, h('h3', {}, 'Checklist'), h('p', { class: 'hint' }, 'Start a research on the left: the checklist from Designing a research, the estimate and the JSON appear here as you go.'));
    return;
  }
  const list = checks().filter((c) => c.level !== 'ok' || c.checklist);
  const cl = list.filter((c) => c.checklist);
  const done = cl.filter((c) => c.level === 'ok').length;
  const est = estimate();
  const issues = list.filter((c) => c.level === 'fail' || c.level === 'warn').sort((a, b) => RANK[a.level] - RANK[b.level]);
  put(box, banner,
    h('h3', {}, 'Checklist ', h('span', { class: `badge ${issues.some((c) => c.level === 'fail') ? 'err' : 'ok'}` }, `${done}/${cl.length}`)),
    h('ul', { class: 'checks' }, issues.length ? issues.slice(0, 12).map((c) => h('li', { class: c.level, onclick: () => { draft.step = c.step; changed(true); } }, c.text))
      : h('li', { class: 'ok' }, 'Nothing to fix.')),
    h('h3', {}, 'Estimate'),
    h('table', { class: 'kv' },
      h('tr', {}, h('td', {}, kindOf(cloudOf(draft))), h('td', {}, cloud().label)),
      h('tr', {}, h('td', {}, 'Scenarios'), h('td', {}, est.scenarios)),
      h('tr', {}, h('td', {}, 'VM deployments'), h('td', {}, est.deployments)),
      h('tr', {}, h('td', {}, 'Peak vCPUs'), h('td', {}, est.peak ? `${est.peak} (largest scenario)` : '?')),
      cloud().onprem ? h('tr', {}, h('td', {}, 'Peak memory'), h('td', {}, est.peakMem ? `${est.peakMem} GB (largest scenario)` : '?')) : null,
      h('tr', {}, h('td', {}, 'Duration'), h('td', {}, est.scenarios ? `≈ ${fmtMin(est.total)}, up to ${fmtMin(est.totalRetries)} with retries` : '-'))),
    h('p', { class: 'hint' }, `Estimate: ${SETUP_MIN} min per attempt for deploy, configure and destroy, plus OBUX up to its timeout.`),
    h('details', {}, h('summary', {}, 'JSON'), h('pre', { class: 'json' }, JSON.stringify(toFile(draft), null, 2))));
}

// ----------------------------------------------------------------------------- steps

function field(label, input, ...after) { return h('div', { class: 'field' }, h('label', {}, label), input, ...after); }
function stepHead(i, intro) { return [h('h2', {}, `Step ${i + 1} · ${STEPS[i]}`), intro ? h('p', { class: 'lead' }, intro) : null]; }
function navButtons(i) {
  return h('div', { class: 'nav-buttons' },
    i > 0 ? h('button', { type: 'button', onclick: () => { draft.step = i - 1; changed(true); } }, '← Back') : null,
    i < STEPS.length - 1 ? h('button', { type: 'button', class: 'primary', onclick: () => { draft.step = i + 1; changed(true); } }, 'Next →') : null);
}
function issuesFor(i) {
  const list = checks().filter((c) => c.step === i && (c.level === 'fail' || c.level === 'warn' || c.level === 'info'));
  return list.length ? h('ul', { class: 'checks inline' }, list.map((c) => h('li', { class: c.level }, c.text))) : null;
}
function renderStep() {
  const main = document.getElementById('main');
  if (!ctx) return;
  const i = draft ? draft.step : 0;
  const body = [stepStart, stepQuestion, stepFixed, stepVary, stepScenarios, stepSample, stepCheck, stepSubmit][i]();
  put(main, body);
  main.scrollTop = 0;
}

function startFrom(newDraft) {
  const hasContent = draft && (draft.title || draft.scenarios.length);
  const other = hasContent && cloudOf(draft) !== cloudOf(newDraft);
  const question = other
    ? `Replace your ${cloud().label} draft "${draft.title || '(untitled)'}" with a new ${CLOUDS[cloudOf(newDraft)].label} research? Settings don't carry over between clouds.`
    : 'Replace the current draft?';
  if (hasContent && !confirm(question)) return;
  draft = newDraft; startCloud = cloudOf(draft); draft.step = 1; changed(true);
}
// What the appliance knows about a cloud: signed in (for the Check step), and whether your environment can run it.
function cloudStatus(c) {
  const cc = cloudCtx(c), label = CLOUDS[c].label;
  const acc = cc.account;
  const who = !acc ? null : c === 'aws' ? `account ${acc.account_id || acc.arn || '?'}`
    : c === 'gcp' ? `${acc.account || '?'}${acc.project ? ` · project ${acc.project}` : ''}`
      : CLOUDS[c].onprem ? `${CLOUDS[c].account} ${acc.endpoint} · ${acc.username}` : `subscription ${acc.subscription || acc.subscription_id || '?'}`;
  if (!offered(c)) return [h('span', { class: 'badge warn' }, `${label}: ${unavailableReason(c)}`)];
  const runner = CLOUDS[c].onprem && cc.runner;
  return [
    h('span', { class: `badge ${acc ? 'ok' : ''}` }, acc ? `${CLOUDS[c].onprem ? 'set up' : 'signed in'}: ${who}` : CLOUDS[c].onprem ? `${CLOUDS[c].account} not set up on the appliance` : 'not signed in on the appliance'),
    ' ',
    runner ? h('span', { class: `badge ${runner.registered && runner.online ? 'ok' : 'warn'}` },
      !runner.registered ? 'no self-hosted runner' : runner.online ? `runner ${runner.name} online` : `runner ${runner.name} offline`) : null,
    runner ? ' ' : null,
    cc.ready === false
      ? h('span', { class: 'badge warn', title: (cc.missing || []).join(', ') }, `environment not set up for ${label}`)
      : cc.ready ? h('span', { class: 'badge ok' }, `environment ready for ${label}`) : null,
  ];
}
function cloudPicker() {
  const pick = (c) => {
    if (c === startCloud) return;
    startCloud = c;
    if (!started()) draft = Object.assign(blankDraft(c), { step: 0, lastPr: draft && draft.lastPr });
    changed(true);
  };
  const cc = cloudCtx(startCloud), label = CLOUDS[startCloud].label;
  const where = SETUP_PATH[startCloud], onprem = CLOUDS[startCloud].onprem;
  const notes = [];
  if (offered(startCloud)) {
    if (!cc.account) notes.push(`${onprem ? `Set up ${CLOUDS[startCloud].account} under` : 'Sign in under'} ${where} on the appliance page for the Check step.`);
    if (cc.ready === false) notes.push(`A run needs ${(cc.missing || []).join(', ') || `the ${label} variables`} in your GitHub environment (${where}); you can still design and submit.`);
    if (cc.runner && !cc.runner.registered) notes.push('A run needs this appliance\'s self-hosted runner (Setup > GitHub access > Self-hosted runner); you can still design and submit.');
    else if (cc.runner && !cc.runner.online) notes.push('The self-hosted runner is offline: a run would wait in GitHub\'s queue. Start it under Setup > GitHub access > Self-hosted runner.');
  }
  return h('div', { class: 'cloud-pick' },
    PLATFORM_GROUPS.map(([group, ids]) => h('div', { class: 'seg-group' }, h('h4', {}, group),
      h('div', { class: 'seg', role: 'radiogroup', 'aria-label': group }, ids.map((c) => h('button', {
        type: 'button', role: 'radio', 'aria-checked': String(c === startCloud), class: c === startCloud ? 'on' : '',
        disabled: !offered(c), title: offered(c) ? null : unavailableReason(c), onclick: () => pick(c),
      }, h('strong', {}, CLOUDS[c].label), h('span', {}, offered(c) ? CLOUD_BLURB[c] : unavailableReason(c))))))),
    h('div', { class: 'cloud-state' }, cloudStatus(startCloud), notes.map((n) => h('p', { class: 'hint' }, n))));
}

function stepStart() {
  const sel = { template: null };
  const label = CLOUDS[startCloud].label;
  const out = stepHead(0, 'Pick the cloud, then start from a template of its scenario catalogue, from scratch, or from an existing research file. One research runs on one cloud. Your draft is kept in this browser.');
  if (ctx.load_error) out.push(h('p', { class: 'error' }, ctx.load_error));
  out.push(cloudPicker());
  const cards = [];
  if (draft && (draft.title || draft.scenarios.length)) {
    cards.push(h('div', { class: 'card' }, h('h3', {}, 'Continue your draft'),
      h('p', {}, `${draft.title || '(untitled)'} · ${cloud().label} · ${draft.scenarios.length} scenario(s) · ${draft.mode === 'new' ? 'new research' : draft.mode === 'edit' ? `edit of ${draft.path}` : `PR #${draft.prNumber}`}`),
      h('button', { type: 'button', class: 'primary', onclick: () => { startCloud = cloudOf(draft); draft.step = 1; changed(true); } }, 'Continue')));
  }
  const ai = ctx.claude || {};
  if (ai.seat) cards.unshift(askClaudeCard(ai));
  else out.push(h('p', { class: 'hint' }, 'Save a Claude token on the appliance page (Setup > 4 Claude, your GO-EUC Team seat) to let Claude design a research from your own words.'));
  cards.push(h('div', { class: 'card' }, h('h3', {}, `Blank ${label} research`), h('p', {}, `${label} built-in defaults, 10 VMs per scenario; you add the scenarios.`),
    h('button', { type: 'button', onclick: () => startFrom(blankDraft(startCloud)) }, 'Start blank')));
  const files = (ctx.research || []);
  const cloudTag = (f) => CLOUDS[cloudOf(f)].label;
  const fileSel = h('select', {}, files.map((f) => h('option', { value: f.config }, `${cloudTag(f)} · ${f.title} (${f.config})`)));
  const firstOfCloud = files.find((f) => cloudOf(f) === startCloud);
  if (firstOfCloud) fileSel.value = firstOfCloud.config;
  cards.push(h('div', { class: 'card' }, h('h3', {}, 'Edit an existing research file'),
    h('p', {}, 'Opens a pull request that changes the file on a dated branch. The cloud comes from the file.'), fileSel,
    h('button', { type: 'button', disabled: !files.length, onclick: async () => {
      const r = await api('research-file', { path: fileSel.value });
      if (!r.ok) { alert(r.message); return; }
      startFrom(draftFromFile(r.file, { mode: 'edit', path: r.path, origId: r.file.research && r.file.research.id, keepInflux: true }));
    } }, 'Load')));
  const prs = ctx.prs || [];
  const prSel = h('select', {}, prs.map((p) => h('option', { value: String(p.number) }, `#${p.number} ${p.title}`)));
  cards.push(h('div', { class: 'card' }, h('h3', {}, 'Continue my open pull request'),
    h('p', {}, prs.length ? 'Loads the file from your branch; submitting adds a commit to the same pull request.' : 'You have no open research pull requests.'),
    prs.length ? prSel : null,
    h('button', { type: 'button', disabled: !prs.length, onclick: async () => {
      const pr = prs.find((p) => String(p.number) === prSel.value);
      const r = await api('research-file', { path: pr.path, branch: pr.branch });
      if (!r.ok) { alert(r.message); return; }
      startFrom(draftFromFile(r.file, { mode: 'update', path: pr.path, branch: pr.branch, prNumber: pr.number, prUrl: pr.url, origId: r.file.research && r.file.research.id, keepInflux: true }));
    } }, 'Load')));
  out.push(h('div', { class: 'grid' }, cards));

  out.push(h('h3', {}, `From the ${label} scenario catalogue`));
  const cat = cloudCtx(startCloud).catalogue;
  if (!cat) { out.push(h('p', { class: 'error' }, cloudCtx(startCloud).catalogue_error || 'The catalogue is unavailable.')); return out; }
  const detail = h('div', { class: 'template-detail' }, h('p', { class: 'hint' }, 'Pick a test type below to see what it answers and its caveats.'));
  out.push(detail);
  const byCat = {};
  for (const t of cat.templates) (byCat[t.category] = byCat[t.category] || []).push(t);
  const showDetail = (t) => {
    sel.template = t;
    document.querySelectorAll('.tpl').forEach((b) => b.classList.toggle('selected', b.dataset.n === t.number));
    put(detail, 
      h('h3', {}, `${t.number} ${t.title} `, h('span', { class: `badge ${t.status === 'ok' ? 'ok' : 'warn'}` }, t.status === 'ok' ? '✅ runs as designed' : '⚠ runs, with a caveat')),
      t.question ? h('p', { class: 'question' }, t.question) : null,
      t.caveats.length ? h('ul', {}, t.caveats.map((c) => h('li', {}, c.replace(/[*`]/g, '')))) : null,
      t.file ? h('p', { class: 'hint' }, `${t.file.scenarios.length} scenarios: ${t.file.scenarios.map((s) => s.name).join(', ')}`) : null,
      t.file ? h('button', { type: 'button', class: 'primary', onclick: () => {
        const d = draftFromFile(t.file, { mode: 'new', template: t.number });
        d.question = d.question || t.question;
        d.influx = clone(ctx.influx_placeholder);
        if (/@example\.com$/.test(d.defaults['obux.email'] || '')) d.defaults['obux.email'] = ''; // catalogue placeholder
        if (ctx.research.some((r) => r.id === d.id)) d.id = slugify(`${d.id}-2`, 40);
        startFrom(d);
      } }, 'Use this template') : h('p', { class: 'hint' }, 'No file for this one: it means running an existing research again.'));
  };
  for (const [category, list] of Object.entries(byCat)) {
    out.push(h('div', { class: 'tpl-group' }, h('h4', {}, category), h('div', { class: 'tpl-list' }, list.map((t) =>
      h('button', { type: 'button', class: 'tpl', 'data-n': t.number, onclick: () => showDetail(t) },
        h('span', { class: 'num' }, t.number), h('span', { class: 'title' }, t.title), h('span', {}, t.status === 'ok' ? '✅' : '⚠️'))))));
  }
  if (cat.not_possible.length) out.push(h('details', {}, h('summary', {}, `Not possible yet (${cat.not_possible.length})`),
    h('p', { class: 'hint' }, 'These need a change in benchmarkle first: ' + cat.not_possible.join(' · '))));
  return out;
}

// ----------------------------------------------------------------------------- Ask Claude

function aiCost(usage) {  // Claude Code on the person's seat: no bill per request, it counts towards the seat's limits
  const u = [].concat(usage || [])[0] || {};
  if (!u.seat) return 'Designed with an Anthropic API key (an earlier appliance release)';
  return `Claude Code on your Claude seat, ${u.turns || '?'} turn(s) in ${Math.floor((u.seconds || 0) / 60)}:${String((u.seconds || 0) % 60).padStart(2, '0')}`;
}
function askClaudeCard(ai) {
  const hasDraft = draft && (draft.title || draft.scenarios.length);
  const label = CLOUDS[startCloud].label;
  const prompt = h('textarea', { rows: 5, placeholder: startCloud === 'proxmox'
    ? 'For example: "Does CPU type host make Windows Server 2025 faster than x86-64-v2-AES at 4vcpu-16gb?" or "Does writeback disk caching help Windows 11 on local-lvm?"'
    : startCloud === 'vsphere'
    ? 'For example: "Does a full clone make Windows Server 2025 faster than a linked clone at 4vcpu-16gb?" or "Does a 4000 MHz CPU reservation help Windows 11 when the host is busy?"'
    : startCloud === 'nutanix'
    ? 'For example: "Does 8 vCPUs beat 4 vCPUs on Windows Server 2025 with 16 GB, 5 VMs each?" or "Compare Windows 11 and Windows Server 2025 at 4vcpu-16gb on my cluster."'
    : startCloud === 'aws'
    ? 'For example: "Does gp3 at 6000 IOPS make Windows Server 2025 faster than the 3000 IOPS default on m7i.xlarge?" or "Compare m7i.xlarge and m7a.xlarge with 10 VMs each in eu-west-1."'
    : startCloud === 'gcp'
      ? 'For example: "Does pd-ssd beat pd-balanced at 128 GB on n2-standard-4, Windows Server 2025?" or "Compare n2-standard-4 and n2d-standard-4 with 10 VMs each in europe-west4."'
      : 'For example: "Does an ephemeral OS disk make Windows 11 25H2 logons faster than Premium SSD on a 4-vCPU AMD VM?" or "Compare D4as_v6 and D4as_v7 with 10 VMs each in Sweden Central."' },
    (draft && draft.ai && draft.ai.prompt) || '');
  const change = h('input', { type: 'checkbox' });
  const status = h('p', { class: 'hint' });
  const button = h('button', { type: 'button', class: 'primary', disabled: !ai.available || !offered(startCloud), onclick: async () => {
    const text = prompt.value.trim();
    if (text.length < 10) { status.textContent = 'Describe what you want to test (a sentence or two).'; return; }
    const useCurrent = change.checked && hasDraft;
    const target = useCurrent ? cloudOf(draft) : startCloud;
    button.disabled = true;
    status.className = 'hint';
    const started = Date.now();
    let step = '';
    const tick = setInterval(() => {
      const s = Math.round((Date.now() - started) / 1000);
      status.textContent = `Claude is designing the ${CLOUDS[target].label} research with the benchmarkle guides... ${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')} (usually one to three minutes)${step ? ` · ${step}` : ''}`;
    }, 1000);
    const poll = setInterval(async () => {  // the agent's steps (go-euc-claude-agent.py progress)
      const p = await api('claude-progress');
      const steps = (p && p.running && p.steps) || [];
      if (steps.length) step = steps[steps.length - 1].text;
    }, 3000);
    const r = await api('claude-research', { prompt: text, cloud: target, current: useCurrent ? toFile(draft) : null });
    clearInterval(tick);
    clearInterval(poll);
    button.disabled = false;
    if (!r.ok) { status.textContent = r.message; status.className = 'error'; return; }
    const keep = useCurrent ? { mode: draft.mode, path: draft.path, branch: draft.branch, prNumber: draft.prNumber, prUrl: draft.prUrl, origId: draft.origId, keepInflux: true } : { mode: 'new' };
    const research = r.research || {};
    research.research = research.research || {};
    if (target !== 'azure') research.research.cloud = target; else delete research.research.cloud; // the cloud asked for
    const d = draftFromFile(research, keep);
    if (useCurrent) { d.influx = clone(draft.influx); d.submitted = draft.submitted; } else d.influx = clone(ctx.influx_placeholder);
    if (/@example\.com$/.test(d.defaults['obux.email'] || '')) d.defaults['obux.email'] = '';
    d.ai = { prompt: text, explanation: r.explanation, caveats: r.caveats || [], problems: r.problems || [], usage: r.usage, steps: r.steps || [], at: new Date().toISOString() };
    if (useCurrent) { draft = d; draft.step = 1; changed(true); } else startFrom(d);
  } }, 'Design with Claude');
  return h('div', { class: 'card wide ai' },
    h('h3', {}, `Ask Claude for ${an(label)} ${label} research `, h('span', { class: 'badge ok' }, `agent on your Claude seat${ai.member ? ` (${ai.member})` : ''}`)),
    h('p', {}, `Describe the test in your own words. Claude Code designs the research as an agent on the appliance: it reads benchmarkle's own guides (Designing a research, and the ${label} settings reference, scenario catalogue, framework limits and schema) and checks its design with the builder's rules; you review and adjust it in the steps before anything is submitted.`),
    prompt,
    hasDraft ? h('label', { class: 'check' }, change, `Change my current ${cloud().label} draft instead of starting a new research`) : null,
    button,
    !ai.available ? h('p', { class: 'error' }, "Claude Code isn't installed on the appliance yet: run Maintenance > Run Full Appliance Update.") : null,
    status,
    h('p', { class: 'hint' }, 'Runs Claude Opus 5.5 on your Claude seat: no API bill, it counts towards your seat\'s usage limits. Typically one to five minutes.'));
}
function aiNotes() {
  const a = draft.ai;
  if (!a) return null;
  return h('div', { class: 'card ai' },
    h('h3', {}, "Claude's design ", h('span', { class: 'badge' }, new Date(a.at).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' }))),
    h('p', { class: 'question' }, `“${a.prompt}”`),
    a.explanation ? h('p', {}, a.explanation) : null,
    a.caveats.length ? [h('h4', {}, 'Caveats'), h('ul', {}, a.caveats.map((c) => h('li', {}, c)))] : null,
    a.problems.length ? [h('h4', {}, 'Still to fix'), h('ul', { class: 'checks inline' }, a.problems.map((p) => h('li', { class: 'fail' }, p)))] : null,
    (a.steps || []).length ? h('details', {}, h('summary', {}, `What the agent did (${a.steps.length} steps)`), h('ol', {}, a.steps.map((s) => h('li', {}, s.text)))) : null,
    h('p', { class: 'hint' }, `${aiCost(a.usage)}. Review every step: Claude's design is a starting point, not a check.`),
    h('button', { type: 'button', onclick: () => { draft.ai = null; changed(true); } }, 'Hide'));
}

function switchCloud(c) {
  const d = draft;
  if (c === cloudOf(d)) return;
  if ((d.scenarios.length || d.vary.length) && !confirm(`Switch this research to ${CLOUDS[c].label}? Its settings and scenarios don't carry over: you start again from the ${CLOUDS[c].label} defaults. The question, title, id and sample settings are kept.`)) { render(); return; }
  d.defaults = flatDefaults({ vm_count: d.defaults.vm_count, obux: { timeout_minutes: d.defaults['obux.timeout_minutes'], email: d.defaults['obux.email'] || undefined } }, c);
  Object.assign(d, { cloud: c, scenarios: [], vary: [], values: {}, aa: false, check: null, checkKey: '' });
  startCloud = c;
  changed(true);
}
function stepQuestion() {
  const d = draft;
  const idInput = h('input', { type: 'text', value: d.id, maxlength: 40, oninput: (e) => { d.id = e.target.value.trim(); d.idTouched = true; changed(); } });
  const aws = cloudOf(d) === 'aws', gcp = cloudOf(d) === 'gcp', ntx = cloudOf(d) === 'nutanix', vsp = cloudOf(d) === 'vsphere', pve = cloudOf(d) === 'proxmox';
  return [
    ...stepHead(1, pve
      ? 'Write the question down, with one variable. Good: "Does CPU type host beat x86-64-v2-AES on Windows Server 2025 with 4vcpu-16gb?" Too broad: "Which CPU, cache and disk settings are best?"'
      : vsp
      ? 'Write the question down, with one variable. Good: "Does a full clone beat a linked clone on Windows Server 2025 with 4vcpu-16gb?" Too broad: "Which clone, disk and CPU settings are best?"'
      : ntx
      ? 'Write the question down, with one variable. Good: "Does 8 vCPUs instead of 4 improve the user experience on Windows Server 2025 with 16 GB?" Too broad: "Which VM shape and OS is best?"'
      : aws
      ? 'Write the question down, with one variable. Good: "Does gp3 at 6,000 IOPS beat the 3,000 IOPS default on m7i.xlarge, Windows Server 2025?" Too broad: "Which instance and volume is best?"'
      : gcp ? 'Write the question down, with one variable. Good: "Does pd-ssd beat pd-balanced at 128 GB on n2-standard-4, Windows Server 2025?" Too broad: "Which machine type and disk is best?"'
        : 'Write the question down, with one variable. Good: "Does ReadOnly caching beat ReadWrite on a 512 GB Premium SSD?" Too broad: "Which disk and VM size is best?"'),
    aiNotes(),
    field('What do you want to find out?', h('textarea', { rows: 3, oninput: (e) => { d.question = e.target.value; changed(); } }, d.question),
      h('p', { class: 'hint' }, 'Stored as research.description: shown in the plan summary and to whoever reads the data later.')),
    field('Title', h('input', { type: 'text', value: d.title, maxlength: 120, oninput: (e) => {
      d.title = e.target.value;
      if (!d.idTouched && d.mode === 'new') { d.id = slugify(d.title, 40); idInput.value = d.id; }
      changed();
    } }), h('p', { class: 'hint' }, '3-120 characters, stored with every data point.')),
    field('Research id', idInput, h('p', { class: 'hint' }, `Lowercase a-z, 0-9 and -, max 40. Becomes research/${d.mode === 'new' ? '<id>' : ''}.json and the research tag in InfluxDB; the analysis finds runs by it.`)),
    field('Platform', h('select', { class: 'narrow', onchange: (e) => switchCloud(e.target.value) },
      PLATFORM_GROUPS.map(([group, ids]) => h('optgroup', { label: group }, ids.map((c) => h('option', { value: c, selected: c === cloudOf(d), disabled: !offered(c) }, offered(c) ? CLOUDS[c].label : `${CLOUDS[c].label} (${unavailableReason(c)})`))))),
    h('p', { class: 'hint' }, pve
      ? 'Written as research.cloud "proxmox". The VMs run on a node of your Proxmox VE cluster, through this appliance\'s self-hosted runner, so the results describe your hardware: compare scenarios within one environment, not with the clouds.'
      : vsp
      ? 'Written as research.cloud "vsphere". The VMs run on an ESXi host of your vCenter, through this appliance\'s self-hosted runner, so the results describe your hardware: compare scenarios within one environment, not with the clouds.'
      : ntx
      ? 'Written as research.cloud "nutanix". The VMs run on your own Nutanix CE cluster, through this appliance\'s self-hosted runner, so the results describe your hardware: compare scenarios within one environment, not with the clouds.'
      : aws
      ? 'Written as research.cloud "aws". AWS runs license-included Windows Server AMIs (no Windows 11), so results are not like-for-like with Azure Windows 11 runs: compare AWS instance types with each other.'
      : gcp ? 'Written as research.cloud "gcp". Google Cloud runs license-included Windows Server images (no Windows 11), so results are not like-for-like with Azure Windows 11 runs: compare machine types with each other. Nothing has run on GCP yet: start with a small pilot.'
        : 'Azure is the default cloud: the file has no research.cloud. A cross-cloud comparison is two researches, one per cloud.')),
    issuesFor(1), navButtons(1)];
}

const dlId = (key) => `dl-${key.replace(/\./g, '-')}`;
function settingInput(key, value, onchange, opts) {
  const meta = setting(key);
  opts = opts || {};
  if (meta.kind === 'enum') {
    const list = enumOf(key);
    return h('select', { onchange: (e) => { const raw = e.target.value; const hit = list.find((x) => String(x) === raw); onchange(hit === undefined ? raw : hit); } },
      !list.includes(value) ? h('option', { value: value === undefined ? '' : value, selected: true }, isSet(value) ? `${value} (not allowed)` : '') : null,
      list.map((v) => h('option', { value: String(v), selected: v === value }, String(v) + (BAD_DISK_TYPES[v] ? ' (fails or untested)' : ''))));
  }
  if (meta.kind === 'location') return locationSelect(value, onchange);
  if (meta.kind === 'num') {
    return h('input', { type: 'number', min: meta.min, max: meta.max, step: meta.step || 'any', value: isSet(value) ? value : '', oninput: (e) => {
      const n = parseFloat(e.target.value); if (!Number.isNaN(n)) onchange(n);
    } });
  }
  if (meta.kind === 'int') {
    return h('input', { type: 'number', min: meta.min, max: meta.max, value: isSet(value) ? value : '', placeholder: meta.optional ? (opts.compact ? 'not set' : meta.optional) : null, oninput: (e) => {
      const n = parseInt(e.target.value, 10);
      if (!Number.isNaN(n)) onchange(n); else if (meta.optional && e.target.value === '') onchange(undefined);
    } });
  }
  return h('input', { type: 'text', value: value === undefined ? '' : value, list: opts.list ? dlId(key) : null, oninput: (e) => onchange(e.target.value.trim()) });
}
function suggestions() {
  const vals = {};
  const add = (k, v) => { if (!isSet(v) || typeof v === 'object') return; (vals[k] = vals[k] || new Set()).add(String(v)); };
  const cat = cloudCtx().catalogue;
  const files = ((cat && cat.templates) || []).map((t) => t.file).filter(Boolean);
  const ntx = cloud().onprem;
  const take = (k, v) => { if (!(ntx && (k === 'location' || k === 'vsphere.datastore' || k === 'proxmox.storage'))) add(k, v); };
  for (const f of files) {
    for (const [k, v] of Object.entries(flatten(f.defaults))) take(k, v);
    for (const sc of f.scenarios || []) for (const [k, v] of Object.entries(flatten(sc))) take(k, v);
  }
  if (ntx) {
    NTX_OS.forEach((v) => add('image_sku', v));
    for (const r of cloudCtx().regions || []) {
      add('location', r.name); (r.datastores || []).forEach((ds) => add('vsphere.datastore', ds));
      (r.storages || []).filter((st) => st.images !== false).forEach((st) => add('proxmox.storage', st.name || st));
      (r.cpu_types || []).forEach((x) => add('proxmox.cpu_type', x));
    }
  }
  return vals;
}
function datalists() {
  const vals = suggestions();
  return Object.entries(vals).filter(([k]) => setting(k).kind === 'text' && cloud().settings[k]).map(([k, set]) =>
    h('datalist', { id: dlId(k) }, [...set].sort().map((v) => h('option', { value: v }))));
}
function tierLabel(gb) {
  const tiers = [[128, 'P10/E10'], [256, 'P15/E15'], [512, 'P20/E20'], [1024, 'P30/E30'], [2048, 'P40/E40'], [4096, 'P50/E50']];
  const t = tiers.find(([size]) => gb <= size);
  return t ? `billed and capped as the ${t[0]} GiB tier (${t[1]})${gb !== t[0] ? ': test on tier boundaries' : ''}` : '';
}
// AWS: what the root volume delivers with these settings (gp3 is set, gp2 grows with size).
function volumeLabel(v) {
  const type = v['aws.root_volume_type'], gb = Number(v.os_disk_size_gb) || 0;
  if (type === 'gp2') return `gp2 at ${gb} GiB: ${Math.min(16000, Math.max(100, 3 * gb)).toLocaleString()} IOPS baseline${gb < 1000 ? ', bursting to 3,000 on credits' : ''}`;
  if (type === 'gp3') return `gp3: ${(isSet(v['aws.root_volume_iops']) ? v['aws.root_volume_iops'] : 3000).toLocaleString()} IOPS, ${isSet(v['aws.root_volume_throughput']) ? v['aws.root_volume_throughput'] : 125} MB/s at any size`;
  return '';
}

// GCP: what the boot disk delivers with these settings (Persistent Disk grows with size, Hyperdisk is set).
function bootDiskLabel(v) {
  const type = v['gcp.boot_disk_type'];
  if (type === 'hyperdisk-balanced') return `hyperdisk-balanced: ${isSet(v['gcp.boot_disk_iops']) ? `${v['gcp.boot_disk_iops'].toLocaleString()} IOPS` : 'GCE default IOPS'}, ${isSet(v['gcp.boot_disk_throughput']) ? `${v['gcp.boot_disk_throughput']} MB/s` : 'GCE default MB/s'} at any size`;
  if (/^pd-/.test(type || '')) return `${type}: performance grows with the size, capped by the machine type's vCPUs`;
  return '';
}

function stepFixed() {
  const d = draft;
  const c = cloud();
  const aws = cloudOf(d) === 'aws', gcp = cloudOf(d) === 'gcp', ntx = cloudOf(d) === 'nutanix' || cloudOf(d) === 'proxmox', vsp = cloudOf(d) === 'vsphere', pve = cloudOf(d) === 'proxmox';
  const builtins = flatten(cloudCtx().builtin_defaults);
  const extra = Object.keys(d.defaults).filter((k) => !c.fixed.includes(k));
  const rows = c.fixed.concat(extra).map((key) => {
    const meta = setting(key);
    const known = !!c.settings[key];
    const builtin = builtins[key];
    const note = h('span', { class: 'hint' });
    const setNote = () => {
      const bits = [!known ? meta.note : meta.rec ? `recorded as ${meta.rec}` : 'not recorded in InfluxDB'];
      if (key !== 'obux.email' && isSet(builtin) && builtin !== d.defaults[key]) bits.push(`built-in default ${builtin}`);
      if (key === 'os_disk_size_gb') bits.push(vsp ? (d.defaults['vsphere.clone'] === 'full' ? 'any size with a full clone' : `a linked clone keeps the template's ${VS_TEMPLATE_GB(d.defaults.image_sku)} GB`) : ntx ? `at least ${/^windows-desktop-11/.test(d.defaults.image_sku || '') ? 64 : 40} GB for this image` : aws ? volumeLabel(d.defaults) : gcp ? bootDiskLabel(d.defaults) : tierLabel(d.defaults[key]));
      if (key === 'image_version') bits.push('pin a version to compare across runs');
      if (key === 'aws.ami_name') bits.push('pin a full, dated name to compare across runs');
      if (key === 'gcp.image_family') bits.push('or pin one image below to compare across runs');
      if (meta.optional && !isSet(d.defaults[key])) bits.push(aws ? 'not set: the AWS default applies' : `not set: ${meta.optional}`);
      if (key === 'vm_count') bits.push('your sample size: at least 5, preferably 10');
      if (key === 'obux.email') bits.push('optional here; your environment\'s OBUX_EMAIL (required there) overrides it');
      note.textContent = bits.filter(Boolean).join(' · ');
    };
    setNote();
    const input = settingInput(key, d.defaults[key], (v) => {
      d.defaults[key] = v;
      if (key === 'os_disk_placement' && v !== 'None') {
        d.defaults.os_disk_type = 'Standard_LRS'; d.defaults.os_disk_caching = 'ReadOnly';
        changed(true); return;
      }
      if (fixes(key)) { fixVolume(d.defaults); changed(true); return; }
      setNote(); changed();
    }, { list: true });
    const varied = d.vary.includes(key);
    return h('tr', {}, h('td', {}, meta.label, varied ? h('span', { class: 'badge warn' }, 'varies') : null),
      h('td', {}, input),
      h('td', {}, note, !known ? h('button', { type: 'button', class: 'small', onclick: () => { delete d.defaults[key]; changed(true); } }, 'Remove') : null));
  });
  return [
    ...stepHead(2, 'Pin everything that stays the same, explicitly, even when it equals the built-in default: built-in defaults can change, and an explicit file is a record of what was tested. Scenarios then contain only the setting that differs.'),
    h('table', { class: 'form' }, rows), datalists(),
    h('p', { class: 'hint' }, pve
      ? 'Leave Node and Storage empty to use your environment\'s (PROXMOX_NODE, PROXMOX_STORAGE), so the file runs in anyone\'s lab. A linked clone (the default) stays on the template\'s storage and needs block storage (LVM-thin, ZFS, Ceph RBD); another storage needs a full clone. The bridge and VLAN are environment settings. Every non-default value becomes part of the recorded labels.'
      : vsp
      ? 'Leave ESXi host and Datastore empty to use your environment\'s (VSPHERE_HOST, VSPHERE_DATASTORE), so the file runs in anyone\'s lab. A linked clone (the default) keeps the template\'s datastore and disk size (128 GB Windows Server, 64 GB Windows 11); another datastore, another size, or thick provisioning needs a full clone. Every non-default value becomes part of the recorded labels.'
      : ntx
      ? 'Leave Cluster empty to use your environment\'s NUTANIX_CLUSTER, so the file runs in anyone\'s lab. The subnet and the storage container are environment settings (On-Prem Providers > Nutanix CE), the same for every scenario. An image that isn\'t in Prism yet is built from the environment\'s ISO before the first scenario.'
      : aws
      ? 'Leave Volume IOPS and throughput empty when scenarios compare volume types: a scenario can\'t remove a value it inherits, gp2 takes neither and io1/io2 no throughput. Choosing gp2 or io1/io2 here clears what that type doesn\'t take.'
      : gcp ? 'Leave Boot disk IOPS and throughput empty when scenarios compare disk types: a scenario can\'t remove a value it inherits, and pd-balanced, pd-ssd and pd-standard take neither (pd-extreme needs IOPS). Leave the zone empty when scenarios compare regions. Choosing a disk type or region here clears what no longer fits.'
        : 'PremiumV2_LRS and the ZRS disk types pass the schema but fail or are untested at deploy time. Choosing an ephemeral placement sets Standard_LRS and ReadOnly, as Azure requires.'),
    issuesFor(2), navButtons(2)];
}

function scenarioName(values) {
  const part = (k, v) => {
    const s = String(v);
    switch (k) {
      case 'os_disk_type': return ({ Premium_LRS: 'premium-ssd', StandardSSD_LRS: 'standard-ssd', Standard_LRS: 'standard-hdd', PremiumV2_LRS: 'premium-v2', StandardSSD_ZRS: 'standard-ssd-zrs', Premium_ZRS: 'premium-zrs' })[s] || slugify(s, 20);
      case 'os_disk_caching': return `cache-${s.toLowerCase()}`;
      case 'os_disk_placement': return s === 'None' ? 'managed' : `ephemeral-${s.replace(/Disk$/, '').toLowerCase()}`;
      case 'vm_size': return slugify(s.replace(/^Standard_/, ''), 20);
      case 'os_disk_size_gb': return `${s}gb`;
      case 'vm_count': return `${s}vms`;
      case 'image_sku': {
        const m = cloud().onprem && /^windows-(?:server-(\d{4})|desktop-(11))(-.+)?$/.exec(s);
        return m ? `${m[1] ? `ws${m[1]}` : `win${m[2]}`}${m[3] || ''}` : slugify(s, 20); // ws2025-2026-01, win11
      }
      case 'nutanix.cores_per_socket': return `${s}-cores-per-socket`;
      case 'vsphere.cores_per_socket': return `${s}-cores-per-socket`;
      case 'vsphere.clone': return `${s}-clone`;
      case 'vsphere.disk_provisioning': return s === 'eager_zeroed' ? 'eagerzeroed' : s;
      case 'vsphere.disk_iops_limit': return Number(s) ? `${s}iops` : 'no-iops-limit';
      case 'vsphere.cpu_reservation_mhz': return Number(s) ? `cpures${s}` : 'no-cpures';
      case 'vsphere.cpu_limit_mhz': return Number(s) >= 0 ? `cpulimit${s}` : 'no-cpulimit';
      case 'vsphere.cpu_shares': return `shares-${s}`;
      case 'vsphere.memory_reservation': return s === 'true' ? 'memres' : 'no-memres';
      case 'vsphere.latency_sensitivity': return `latency-${s}`;
      case 'vsphere.datastore': return slugify(s, 20);
      case 'proxmox.storage': return slugify(s, 20);
      case 'proxmox.clone': return `${s}-clone`;
      case 'proxmox.disk_cache': return `cache-${s}`;
      case 'proxmox.disk_aio': return `aio-${s.replace(/_/g, '')}`;
      case 'proxmox.disk_iothread': return s === 'true' ? 'iothread' : 'no-iothread';
      case 'proxmox.disk_discard': return s === 'true' ? 'discard' : 'no-discard';
      case 'proxmox.disk_ssd': return s === 'true' ? 'ssd' : 'no-ssd';
      case 'proxmox.cpu_type': return slugify(s.toLowerCase(), 20);
      case 'proxmox.cores_per_socket': return `${s}-cores-per-socket`;
      case 'proxmox.numa': return s === 'true' ? 'numa' : 'no-numa';
      case 'proxmox.balloon_min_gb': return `balloon-${s}gb`;
      case 'proxmox.cpu_limit': return Number(s) ? `limit-${s.replace('.', 'p')}` : 'no-limit';
      case 'proxmox.cpu_units': return `units-${s}`;
      case 'location': return slugify(s.replace(/\s+/g, ''), 20);
      case 'image_version': return `v${slugify(s, 18)}`;
      case 'aws.ami_name': {
        const m = /^Windows_Server-(\d{4})-.*?(?:-(\d{4})\.(\d{2})\.\d{2})?$/.exec(s);
        return m ? `ws${m[1]}${m[2] ? `-${m[2]}-${m[3]}` : ''}` : slugify(s.replace(/\*/g, ''), 20);
      }
      case 'aws.ami_owner': return s === 'self' ? 'own-ami' : `${slugify(s, 16)}-ami`;
      case 'aws.root_volume_iops': return `${s}iops`;
      case 'aws.root_volume_throughput': return `${s}mbps`;
      case 'gcp.image_family': { const m = /^windows-(\d{4})$/.exec(s); return m ? `ws${m[1]}` : slugify(s, 20); }
      case 'gcp.image': { const m = /^windows-server-(\d{4})-dc-v(\d{8})$/.exec(s); return m ? `ws${m[1]}-${m[2].slice(0, 6)}` : slugify(s, 20); }
      case 'gcp.image_project': return s === 'windows-cloud' ? 'google-image' : `${slugify(s, 16)}-image`;
      case 'gcp.boot_disk_type': return s === 'hyperdisk-balanced' ? 'hdb' : slugify(s, 20); // hdb-6000iops-200mbps
      case 'gcp.boot_disk_iops': return `${s}iops`;
      case 'gcp.boot_disk_throughput': return `${s}mbps`;
      default: return slugify(s, 20);
    }
  };
  let entries = Object.entries(values);
  if (cloudOf(draft) !== 'azure') entries = entries.sort((x, y) => cloud().vary.indexOf(x[0]) - cloud().vary.indexOf(y[0])); // gp3-6000iops-250mbps
  return slugify(entries.map(([k, v]) => part(k, v)).join('-'), 24);
}
function uniqueNames(list) {
  const seen = {};
  return list.map((n) => {
    let name = n || 'scenario', i = 2;
    while (seen[name]) { name = `${(n || 'scenario').slice(0, 21)}-${i}`; i += 1; }
    seen[name] = true; return name;
  });
}

function stepVary() {
  const d = draft;
  const vals = suggestions();
  const list = h('div', { class: 'vary' });
  const draw = () => {
    put(list, ...d.vary.map((key) => {
      const meta = setting(key);
      const current = d.values[key] || [d.defaults[key]].filter(isSet);
      let editor;
      if (meta.kind === 'enum') {
        editor = h('div', { class: 'chips' }, enumOf(key).map((v) => h('label', { class: 'check' },
          h('input', { type: 'checkbox', checked: current.includes(v), onchange: (e) => {
            const next = e.target.checked ? [...current, v] : current.filter((x) => x !== v);
            d.values[key] = enumOf(key).filter((x) => next.includes(x));
            if (d.values[key][0] !== current[0] && current.includes(d.defaults[key])) d.values[key] = [d.defaults[key], ...d.values[key].filter((x) => x !== d.defaults[key])];
            changed(); draw(); showCount();
          } }), String(v))));
      } else if (meta.kind === 'location') {
        editor = h('div', {},
          h('div', { class: 'chips' }, current.map((v, idx) => h('span', { class: 'chip' }, idx === 0 ? `\u2605 ${v}` : v,
            h('button', { type: 'button', class: 'icon', title: 'Remove', onclick: () => { d.values[key] = current.filter((x) => x !== v); changed(); draw(); showCount(); } }, '\u2715')))),
          locationSelect('', (v) => { if (v && !current.includes(v)) { d.values[key] = [...current, v]; changed(); draw(); showCount(); } }, '+ add a region to compare'));
      } else {
        editor = h('input', { type: 'text', value: current.join(', '), list: dlId(key), placeholder: 'values, comma-separated (the first is the baseline)',
          oninput: (e) => { d.values[key] = e.target.value.split(',').map((x) => x.trim()).filter(Boolean).map((x) => (meta.kind === 'int' ? parseInt(x, 10) : x)).filter((x) => x === x); changed(); showCount(); } });
      }
      return h('div', { class: 'card' }, h('h3', {}, meta.label, ' ', h('span', { class: `badge ${meta.rec ? 'ok' : 'warn'}` }, meta.rec ? `recorded: ${meta.rec}` : 'not recorded')),
        editor, meta.note ? h('p', { class: 'hint' }, meta.note) : null,
        vals[key] && meta.kind !== 'enum' ? h('p', { class: 'hint' }, `Seen in the catalogue: ${[...vals[key]].slice(0, 8).join(', ')}`) : null);
    }));
  };
  const combos = () => d.vary.reduce((n, k) => n * Math.max(1, (d.values[k] || []).length), d.vary.length ? 1 : 0);
  const generate = () => {
    let rows = [{}];
    if (d.aa) rows = [{}, {}];
    else {
      // Every combination, written out. The first variable alternates fastest, so the variants are spread
      // over the run (scenarios run hours apart; this spreads drift, as the guide recommends).
      for (const key of [...d.vary].reverse()) {
        const values = d.values[key] || [];
        if (!values.length) { alert(`Give at least one value for ${setting(key).label}.`); return; }
        const next = [];
        for (const row of rows) for (const v of values) next.push(Object.assign({}, row, { [key]: v }));
        rows = next;
      }
    }
    if (d.scenarios.length && !confirm(`Replace the ${d.scenarios.length} current scenario(s) with ${rows.length} new one(s)?`)) return;
    // AWS and GCP: when the volume type varies, IOPS and throughput go into the scenarios that take them, and on GCP
    // when the region varies, the zone goes into the scenarios of its region (a scenario can't remove a value it
    // inherits from the fixed settings).
    const perScenario = [];
    if (cloudOf(d) === 'aws' && d.vary.includes('aws.root_volume_type')) perScenario.push('aws.root_volume_iops', 'aws.root_volume_throughput');
    if (cloudOf(d) === 'gcp' && d.vary.includes('gcp.boot_disk_type')) perScenario.push('gcp.boot_disk_iops', 'gcp.boot_disk_throughput');
    if (cloudOf(d) === 'gcp' && d.vary.includes('location')) perScenario.push('gcp.zone');
    if (perScenario.length) {
      const keep = {};
      for (const k of perScenario) { if (!d.vary.includes(k) && isSet(d.defaults[k])) keep[k] = d.defaults[k]; delete d.defaults[k]; }
      rows = rows.map((r) => { const x = Object.assign({}, keep, r); fixVolume(x); return x; });
    }
    // a zone that only moved into the scenario of its region isn't part of the name
    const named = (r) => Object.fromEntries(Object.entries(r).filter(([k]) => k !== 'gcp.zone' || d.vary.includes(k)));
    const names = uniqueNames(d.aa ? ['baseline-a', 'baseline-b'] : rows.map((r) => scenarioName(named(r))));
    d.scenarios = rows.map((r, i) => ({ name: names[i], s: Object.fromEntries(Object.entries(r).filter(([k]) => k)) }));
    // the baseline values become the fixed defaults, so the first scenario differs from nothing
    if (!d.aa) for (const key of d.vary) if (!perScenario.includes(key)) d.defaults[key] = d.values[key][0];
    d.step = 4; changed(true);
  };
  const countP = h('p', { class: 'hint' });
  function showCount() { const n = d.aa ? 2 : combos(); countP.textContent = n ? `${n} scenario(s) will be created.` : ''; }
  draw(); showCount();
  return [
    ...stepHead(3, 'Pick the setting you compare: one variable gives the cleanest answer. With several, every combination becomes a scenario you run one after another.'),
    h('div', { class: 'chips big' }, cloud().vary.map((key) => h('label', { class: 'check' },
      h('input', { type: 'checkbox', checked: d.vary.includes(key), disabled: d.aa, onchange: (e) => {
        d.vary = e.target.checked ? [...d.vary, key] : d.vary.filter((k) => k !== key);
        if (e.target.checked && !d.values[key]) d.values[key] = [d.defaults[key]].filter(isSet);
        changed(); draw(); showCount();
      } }), setting(key).label)),
    h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: d.aa, onchange: (e) => { d.aa = e.target.checked; changed(true); } }), 'Nothing: an A/A noise-floor test (two identical scenarios)')),
    list, datalists(),
    countP,
    h('button', { type: 'button', class: 'primary', onclick: generate }, 'Create the scenarios'),
    h('p', { class: 'hint' }, 'You can fine-tune, reorder and rename them in the next step. The first value of each setting is the baseline and becomes the fixed value.'),
    issuesFor(3), navButtons(3)];
}

function stepScenarios() {
  const d = draft;
  const keys = [...new Set([...d.vary, ...d.scenarios.flatMap((sc) => Object.keys(sc.s))])];
  const move = (i, j) => { const [sc] = d.scenarios.splice(i, 1); d.scenarios.splice(j, 0, sc); changed(true); };
  const addCol = h('select', { onchange: (e) => { if (e.target.value) { d.vary = [...new Set([...d.vary, e.target.value])]; changed(true); } } },
    h('option', { value: '' }, '+ add a setting column'), cloud().vary.concat(['obux.timeout_minutes']).filter((k) => !keys.includes(k)).map((k) => h('option', { value: k }, setting(k).label)));
  const rows = d.scenarios.map((sc, i) => h('tr', { class: i === 0 ? 'baseline' : '' },
    h('td', { class: 'order' },
      h('button', { type: 'button', class: 'icon', title: 'Up', disabled: i === 0, onclick: () => move(i, i - 1) }, '↑'),
      h('button', { type: 'button', class: 'icon', title: 'Down', disabled: i === d.scenarios.length - 1, onclick: () => move(i, i + 1) }, '↓'),
      h('button', { type: 'button', class: `icon ${i === 0 ? 'star' : ''}`, title: i === 0 ? 'Baseline' : 'Make this the baseline', onclick: () => i && move(i, 0) }, i === 0 ? '★' : '☆')),
    h('td', {}, h('input', { type: 'text', value: sc.name, maxlength: 24, oninput: (e) => { sc.name = e.target.value.trim(); changed(); } })),
    keys.map((key) => h('td', {}, settingInput(key, key in sc.s ? sc.s[key] : d.defaults[key], (v) => {
      if (!isSet(v) || v === d.defaults[key]) delete sc.s[key]; else sc.s[key] = v;
      if (key === 'os_disk_placement' && v !== 'None') { sc.s.os_disk_type = 'Standard_LRS'; sc.s.os_disk_caching = 'ReadOnly'; changed(true); return; }
      if (fixes(key)) { fixVolume(sc.s); changed(true); return; }
      changed();
    }, { list: true, compact: true }))),
    h('td', {}, h('button', { type: 'button', class: 'icon', title: 'Remove', onclick: () => { d.scenarios.splice(i, 1); changed(true); } }, '✕'))));
  return [
    ...stepHead(4, 'The first scenario is the baseline: every other scenario is compared with it, so put your reference (current production, the cheapest, the older OS) first. Each scenario contains only what differs from the fixed settings.'),
    h('table', { class: 'scenarios' },
      h('tr', {}, h('th', {}, ''), h('th', {}, 'Name'), keys.map((k) => h('th', {}, setting(k).label)), h('th', {}, '')),
      rows),
    datalists(),
    h('div', { class: 'row-buttons' },
      h('button', { type: 'button', onclick: () => {
        const last = d.scenarios[d.scenarios.length - 1];
        d.scenarios.push({ name: uniqueNames([...d.scenarios.map((s) => s.name), last ? last.name : 'scenario'])[d.scenarios.length], s: last ? clone(last.s) : {} });
        changed(true);
      } }, '+ Scenario'),
      h('button', { type: 'button', disabled: !d.scenarios.length, onclick: () => {
        const base = d.scenarios[0];
        d.scenarios.push({ name: slugify(`${base.name.slice(0, 18)}-again`, 24), s: clone(base.s) });
        changed(true);
      } }, 'Add A-B-A drift check'),
      h('button', { type: 'button', onclick: () => {
        const names = uniqueNames(d.scenarios.map((sc) => scenarioName(Object.fromEntries(keys.filter((k) => k in sc.s).map((k) => [k, sc.s[k]]))) || 'baseline'));
        d.scenarios.forEach((sc, i) => { sc.name = names[i]; }); changed(true);
      } }, 'Suggest names'),
      addCol),
    recordedLabels(cloudOf(d), {}) && d.scenarios.length ? h('details', { class: 'card', open: true }, h('summary', {}, `Recorded labels (benchmarkle's Get-${cloudOf(d) === 'vsphere' ? 'Vsphere' : 'Proxmox'}Label)`),
      h('table', { class: 'kv' }, d.scenarios.map((sc) => { const l = recordedLabels(cloudOf(d), effective(sc)); return h('tr', {}, h('td', {}, sc.name), h('td', {}, `sku ${l.sku} · disk_sku ${l.disk}`)); }))) : null,
    h('p', { class: 'hint' }, cloudOf(d) === 'proxmox'
      ? 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (cpu-host, cache-writeback, full-clone, not test2): the node, vm_count and the OBUX timeout are stored nowhere else. Keep vm_count the same in every scenario: on your node it is the load too.'
      : cloudOf(d) === 'vsphere'
      ? 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (full-clone, cpures4000, not test2): the host, vm_count and the OBUX timeout are stored nowhere else. Keep vm_count the same in every scenario: on your host it is the load too.'
      : cloudOf(d) === 'nutanix'
      ? 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (8vcpu-16gb, ws2022, not test2): the cluster, the cores per socket, vm_count and the OBUX timeout are stored nowhere else. Keep vm_count the same in every scenario: on your hosts it is the load too.'
      : cloudOf(d) === 'aws'
      ? 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (m7a-xlarge, gp3-6000-250, not test2): the region, the AMI owner and the OBUX timeout are stored nowhere else. An empty cell inherits the fixed setting; a scenario can\'t remove an inherited IOPS or throughput.'
      : cloudOf(d) === 'gcp'
        ? 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (n2d-standard-4, hdb-6000-200, not test2): the region, the zone, the image project and the OBUX timeout are stored nowhere else. An empty cell inherits the fixed setting; a scenario can\'t remove an inherited IOPS, throughput or zone.'
        : 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (premium-512-readonly, not test2): caching, location, image version and the OBUX timeout are stored nowhere else.'),
    issuesFor(4), navButtons(4)];
}

function stepSample() {
  const d = draft;
  const est = estimate();
  const pct = Math.min(100, Math.round((est.worstScenario / JOB_LIMIT_MIN) * 100));
  const varyCount = d.vary.includes('vm_count');
  const num = (key, obj, label, min, max, hint) => field(label, h('input', { type: 'number', min, max, value: obj[key], oninput: (e) => {
    const n = parseInt(e.target.value, 10); if (!Number.isNaN(n)) { obj[key] = n; changed(); refresh(); }
  } }), hint ? h('p', { class: 'hint' }, hint) : null);
  const bar = h('div', { class: 'budget' }, h('span', { style: `width:${pct}%`, class: pct > 100 ? 'over' : pct > 80 ? 'near' : '' }));
  const barText = h('p', { class: 'hint' });
  function refresh() {
    const e = estimate();
    const p = Math.min(100, Math.round((e.worstScenario / JOB_LIMIT_MIN) * 100));
    bar.firstChild.style.width = `${p}%`;
    bar.firstChild.className = e.worstScenario > JOB_LIMIT_MIN ? 'over' : p > 80 ? 'near' : '';
    barText.textContent = `Longest scenario with ${d.execution.max_attempts} attempt(s): about ${fmtMin(e.worstScenario)} of the ${JOB_LIMIT_MIN}-minute job limit. `
      + `Whole research: ≈ ${fmtMin(e.total)} (${e.deployments} VM deployments, one scenario at a time).`;
  }
  refresh();
  return [
    ...stepHead(5, 'vm_count is your sample size per scenario. The analysis needs at least 2 successful VMs per scenario; 10 is a sensible start.'),
    varyCount ? h('p', { class: 'hint' }, 'vm_count varies per scenario: set it in the Scenarios step.') :
      num('vm_count', d.defaults, 'VMs per scenario', 1, 100, cloud().onprem
        ? 'At least 5, preferably 10. All VMs of a scenario run at once on your hosts: vm_count × memory must fit the cluster\'s free memory, and vCPUs beyond the host threads measure contention.'
        : 'At least 5, preferably 10. Peak vCPUs (vm_count × vCPUs of the size) must fit your quota; only the largest scenario counts.'),
    num('max_failed_vms', d.execution, 'Max failed VMs per attempt', 0, 100, 'An attempt is invalid when MORE than this many VMs fail. Keep it well below the smallest vm_count: about 20-30% (3 for 10).'),
    field('Attempts per scenario', h('select', { onchange: (e) => { d.execution.max_attempts = Number(e.target.value); changed(); refresh(); } },
      [1, 2, 3].map((n) => h('option', { value: n, selected: d.execution.max_attempts === n }, n === 1 ? '1 (no retry)' : `${n} (${n - 1} retr${n > 2 ? 'ies' : 'y'})`))),
    h('p', { class: 'hint' }, 'Each attempt deploys from scratch. All attempts share one 300-minute job limit.')),
    field('When a scenario runs out of attempts', h('div', { class: 'chips' }, ['continue', 'stop'].map((v) => h('label', { class: 'check' },
      h('input', { type: 'radio', name: 'onfail', checked: d.execution.on_scenario_failure === v, onchange: () => { d.execution.on_scenario_failure = v; changed(); } }),
      v === 'continue' ? 'continue with the remaining scenarios' : 'stop the research')))),
    num('obux.timeout_minutes', d.defaults, 'OBUX timeout (minutes)', 10, 240, 'The longest one OBUX run may take. 240 leaves no room for a second attempt.'),
    h('h3', {}, 'Time budget'), bar, barText,
    issuesFor(5), navButtons(5)];
}

function stepCheck() {
  const d = draft;
  const list = checks();
  const group = (level, title) => {
    const items = list.filter((c) => c.level === level);
    return items.length ? [h('h4', {}, `${title} (${items.length})`), h('ul', { class: 'checks inline' }, items.map((c) => h('li', { class: c.level, onclick: () => { d.step = c.step; changed(true); } }, c.text)))] : [];
  };
  const c = cloud();
  const aws = cloudOf(d) === 'aws', gcp = cloudOf(d) === 'gcp', ntx = cloudOf(d) === 'nutanix', vsp = cloudOf(d) === 'vsphere', pve = cloudOf(d) === 'proxmox', own = !!c.checkAccount;
  const signedIn = !!cloudCtx().account && offered(cloudOf(d));
  const checkBox = h('div', { class: 'card' });
  // The Nutanix check signs in with its own Prism Central account (read-only is enough), which the appliance keeps
  // root-only; never the setup's admin password. Asked for when none is saved yet, or when Prism Central refused it.
  const acc = cloudCtx().account || {};
  let askAccount = own && !acc.check_user;
  const checkUser = own ? h('input', { type: 'text', autocomplete: 'off', placeholder: c.checkAccount }) : null;
  const password = own ? h('input', { type: 'password', autocomplete: 'new-password', placeholder: 'password' }) : null;
  const accountBox = own ? h('div', { class: 'row-buttons' }, checkUser, password) : null;
  const drawCheck = (busy, message) => {
    const ch = d.check;
    const fresh = checkFresh();
    put(checkBox,
      h('h3', {}, `${c.label} `, cloudStatus(cloudOf(d))),
      h('p', {}, pve
        ? `Runs benchmarkle's own Proxmox VE environment check (scripts/proxmox/Test-Environment.ps1, read-only) against the Proxmox VE from On-Prem Providers > Proxmox VE: each scenario's node and storage, the bridge, which templates exist or will be built first, whether a linked clone can stay on the template's storage, each node's memory and CPUs for its largest scenario, storage space, the CPU types and the ISOs. ${acc.check_user ? `Signs in with the appliance's read-only token ${acc.check_user}.` : 'It uses the appliance\'s read-only token, which the Proxmox VE setup makes: run the setup again if it is missing.'}`
        : vsp
        ? `Runs benchmarkle's own vSphere environment check (scripts/vsphere/Test-Environment.ps1, read-only) against the vCenter from On-Prem Providers > VMware vSphere: each scenario's host and datastore, the port group, whether a linked clone fits its template (snapshot, disk size), which templates exist or will be built first, each host's memory and CPUs for its largest scenario, datastore space, and the ISOs.${askAccount ? ' The check needs its own vCenter account, entered once: a read-only one is enough. The appliance keeps it, root-only, and never the setup\'s password.' : ` Signs in as ${acc.check_user}.`}`
        : ntx
        ? `Checks, read-only, with the Prism Central from On-Prem Providers > Nutanix CE: the cluster and your environment's subnet exist, the largest scenario fits the cluster's free memory and host threads and the storage container, and each image is in Prism or can be built (its ISO link is set and still current).${askAccount ? ' The check needs its own Prism Central account, entered once: create a user with the read-only Prism Viewer role for it. The appliance keeps it, root-only, and never your admin password.' : ` Signs in as ${acc.check_user}.`}`
        : aws
        ? 'Checks, read-only, with the appliance\'s AWS sign-in: the instance types are offered in each region, the AMI filter finds a Windows AMI, and the On-Demand vCPU quota fits the largest scenario. EBS limits are only checked by AWS when it deploys.'
        : gcp ? 'Checks, read-only, with the appliance\'s Google Cloud sign-in: the machine types are offered in the region (or the zone), the image family resolves to a license-included Windows Server image, and the CPU and external IP quotas fit the largest scenario. Disk type support and Hyperdisk limits are only checked by GCE when it deploys.'
          : 'Checks, read-only, with the appliance\'s Azure sign-in: the image SKUs exist in the region, the VM sizes are offered and not restricted, the vCPU quota fits the largest scenario, and ephemeral disks fit the local disk.'),
      message ? h('p', { class: 'error' }, message) : null,
      ch && fresh ? h('p', { class: 'hint' }, `Last checked ${new Date(ch.at).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' })} in ${ch.account}: `
        + `${ch.results.filter((x) => x.level === 'ok').length} passed, ${ch.results.filter((x) => x.level !== 'ok').length} to look at (listed above).`) : null,
      ch && !fresh ? h('p', { class: 'hint' }, 'The scenarios changed since the last check.') : null,
      accountBox && signedIn && askAccount ? accountBox : null,
      h('button', { type: 'button', class: 'primary', disabled: busy || !signedIn, onclick: async () => {
        drawCheck(true);
        if (askAccount && (!checkUser.value.trim() || !password.value)) { drawCheck(false, 'Enter the user name and password of the check account.'); return; }
        const r = await api('cloud-check', { file: toFile(d), username: askAccount ? checkUser.value.trim() : undefined, password: askAccount ? password.value : undefined });
        if (!r.ok) {
          if (own && /account|password|refused the login/i.test(r.message || '')) askAccount = true; // none saved, or refused
          drawCheck(false, r.message); return;
        }
        if (askAccount) { acc.check_user = checkUser.value.trim(); askAccount = false; }
        d.check = { cloud: r.cloud || cloudOf(d), results: r.results || [], sizes: r.sizes || {}, account: r.account || r.subscription || '?', at: new Date().toISOString() };
        d.checkKey = checkKey();
        changed(true);
      } }, busy ? `Checking ${c.label}...` : (ch ? 'Check again' : `Check ${c.label}`)),
      !signedIn && offered(cloudOf(d)) ? h('p', { class: 'hint' }, `${c.onprem ? `Set up ${c.account} under` : 'Sign in under'} ${SETUP_PATH[cloudOf(d)]} on the appliance page first.`) : null);
  };
  drawCheck(false);
  const json = JSON.stringify(toFile(d), null, 2);
  return [
    ...stepHead(6, 'The checklist from Designing a research, evaluated for your file, plus the pitfalls from Framework limits.'),
    draft.ai && draft.ai.caveats.length ? h('details', { class: 'card' }, h('summary', {}, `Claude's caveats (${draft.ai.caveats.length})`), h('ul', {}, draft.ai.caveats.map((c) => h('li', {}, c)))) : null,
    ...group('fail', 'Must fix'), ...group('warn', 'Worth a look'), ...group('info', 'Good to know'), ...group('ok', 'Done'),
    checkBox,
    h('h3', {}, `research/${d.mode === 'new' ? d.id : (d.path || '').replace(/^research\//, '').replace(/\.json$/, '')}.json`),
    h('div', { class: 'row-buttons' },
      h('button', { type: 'button', onclick: () => navigator.clipboard.writeText(json) }, 'Copy JSON'),
      h('button', { type: 'button', onclick: () => {
        const a = h('a', { href: URL.createObjectURL(new Blob([json + '\n'], { type: 'application/json' })), download: `${d.id || 'research'}.json` });
        a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      } }, 'Download')),
    h('pre', { class: 'json' }, json),
    navButtons(6)];
}

function prBody() {
  const d = draft;
  const est = estimate();
  const list = checks();
  const keys = [...new Set(d.scenarios.flatMap((sc) => Object.keys(sc.s)))];
  const lines = [];
  lines.push('## Question', '', d.question.trim() || '_(none given)_', '');
  lines.push('## Scenarios', '', `| # | Scenario | ${keys.map((k) => `\`${k}\``).join(' | ')} |`, `|---|---|${keys.map(() => '---').join('|')}|`);
  d.scenarios.forEach((sc, i) => lines.push(`| ${i === 0 ? '★ ' : ''}${i + 1} | \`${sc.name}\` | ${keys.map((k) => (k in sc.s ? `\`${sc.s[k]}\`` : '·')).join(' | ')} |`));
  lines.push('', `★ = baseline. ${kindOf(cloudOf(d))}: ${cloud().label}. Fixed settings: ` + cloud().fixed.filter((k) => k !== 'obux.email' && isSet(d.defaults[k])).map((k) => `\`${k}\` ${d.defaults[k]}`).join(', ') + '.', '');
  lines.push('## Estimate', '', `${est.scenarios} scenarios, ${est.deployments} VM deployments, peak ${est.peak || '?'} vCPUs, about ${fmtMin(est.total)} (up to ${fmtMin(est.totalRetries)} with retries).`, '');
  lines.push('## Checklist', '');
  for (const c of list.filter((x) => x.checklist)) lines.push(`- [${c.level === 'ok' ? 'x' : ' '}] ${c.text}`);
  const warns = list.filter((c) => c.level === 'warn' && !c.checklist);
  if (warns.length) { lines.push('', '**Warnings**', ''); for (const c of warns) lines.push(`- ${c.text}`); }
  if (checkFresh()) lines.push('', `${cloud().label} checked in ${d.check.account}: ${d.check.results.filter((r) => r.level === 'ok').length} ok, ${d.check.results.filter((r) => r.level !== 'ok').length} warning(s) or problem(s).`);
  lines.push('', '---', '_Created with the GO-EUC appliance Research Builder. A maintainer reviews and approves this pull request before it is merged; the research can be run from `main` after that._');
  return lines.join('\n');
}

function stepSubmit() {
  const d = draft;
  const list = checks();
  const fails = list.filter((c) => c.level === 'fail');
  if (!d.prTitle) d.prTitle = `Research: ${d.title}`;
  if (!d.prBodyTouched) d.prBody = prBody();
  const today = new Date().toISOString().slice(0, 10).replace(/-/g, '');
  const where = d.mode === 'new' ? [`New file research/${d.id}.json`, `on branch research/${d.id}`]
    : d.mode === 'edit' ? [`Change to ${d.path}`, `on branch research/${d.id}-${today}`]
      : [`New commit to ${d.path}`, `on branch ${d.branch} (pull request #${d.prNumber})`];
  const status = h('div', { class: 'card status' });
  const direct = h('div', { class: 'card status' });
  const blocked = directProblem(d);
  const directButton = (validateOnly, text) => h('button', { type: 'button', disabled: !!fails.length || !!blocked,
    onclick: (e) => runDraft(e.target, direct, validateOnly) }, text);
  const out = [
    ...stepHead(7, 'Open a pull request to add the research to the benchmarkle repository: the appliance creates a branch, commits the file and opens it in your name, and a maintainer reviews and approves it before it is merged. Or validate or run this draft now, without one.'),
    h('table', { class: 'kv' },
      h('tr', {}, h('td', {}, 'Repository'), h('td', {}, `${ctx.repo} (into ${'main'})`)),
      h('tr', {}, h('td', {}, 'What'), h('td', {}, where[0])),
      h('tr', {}, h('td', {}, 'Where'), h('td', {}, where[1])),
      h('tr', {}, h('td', {}, 'As'), h('td', {}, ctx.login || '?'))),
    d.mode !== 'update' ? field('Pull request title', h('input', { type: 'text', value: d.prTitle, maxlength: 200, oninput: (e) => { d.prTitle = e.target.value; changed(); } })) : null,
    d.mode !== 'update' ? field('Pull request description', h('textarea', { rows: 12, oninput: (e) => { d.prBody = e.target.value; d.prBodyTouched = true; changed(); } }, d.prBody),
      h('button', { type: 'button', onclick: () => { d.prBodyTouched = false; changed(true); } }, 'Regenerate')) : null,
    h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: d.validate && !!ctx.environment, disabled: !ctx.environment,
      onchange: (e) => { d.validate = e.target.checked; changed(); } }),
    ctx.environment ? `Validate the file on the branch afterwards (validate-only run in ${ctx.environment}, no cost)` : 'Validate on the branch (set up your environment under Setup > GitHub access first)'),
    fails.length ? h('ul', { class: 'checks inline' }, fails.map((c) => h('li', { class: 'fail', onclick: () => { d.step = c.step; changed(true); } }, c.text))) : null,
    h('div', { class: 'row-buttons' }, h('button', { type: 'button', class: 'primary', disabled: !!fails.length, onclick: async (e) => {
      e.target.disabled = true; e.target.textContent = 'Submitting...';
      const r = await api('submit-research', { file: toFile(d), mode: d.mode, path: d.path, branch: d.branch,
        pr_title: d.prTitle, pr_body: d.prBody, validate: d.validate && !!ctx.environment });
      if (!r.ok) { e.target.disabled = false; e.target.textContent = 'Try again'; put(status, h('p', { class: 'error' }, r.message)); return; }
      d.submitted = { at: new Date().toISOString(), pr: r.pr, run: r.run, steps: r.steps, message: r.message };
      // From now on this draft continues the pull request.
      Object.assign(d, { mode: 'update', branch: r.branch, path: r.path, prNumber: r.pr.number, prUrl: r.pr.url, origId: d.id });
      ctx.research.push({ id: d.id, config: r.path, title: d.title, cloud: cloudOf(d) });
      try { if (window.opener && r.run && window.opener.followRun) window.opener.followRun(r.run); } catch (err) { /* opener closed or elsewhere */ }
      changed(true);
    } }, d.mode === 'update' ? `Update pull request #${d.prNumber}` : 'Open pull request'),
    directButton(true, 'Validate now'), directButton(false, 'Run now')),
    blocked ? h('p', { class: 'hint' }, blocked) : null,
    h('p', { class: 'hint' }, h('strong', {}, 'Run now skips the maintainer\'s review'), ' that a pull request gives, and deploys real VMs, which can cost money. '
      + 'Validate now deploys nothing. Neither adds the research to the repository: the pull request does. '
      + 'Everyone who can read the benchmarkle repository can read the research in the run, so it must not contain secrets.'),
    direct, status];
  drawStatus(status);
  drawDirect(direct);  // after drawStatus, which stops the timers of an earlier drawing
  return out;
}

// Validate now and Run now: this draft as a direct run, without a branch, commit or pull request.
function directProblem(d) {
  const runner = cloudCtx(cloudOf(d)).runner, wf = ctx.workflow || {};
  if (!ctx.environment) return 'Validate now and Run now need your environment: Setup > GitHub access > Set up environment.';
  if (wf.config_json === false) return `Validate now and Run now aren't available: benchmarkle ${ctx.ref} only runs files from the repository. Open a pull request instead.`;
  if (wf.self_hosted && runner && !(runner.registered && runner.online)) return 'Validate now and Run now need this appliance\'s self-hosted runner online: Setup > GitHub access > Self-hosted runner.';
  return '';
}
async function runDraft(button, box, validateOnly) {
  const d = draft, est = estimate(), label = button.textContent;
  if (!validateOnly && !confirm(`Run "${d.title}" now?\n\n${cloud().label}: ${est.scenarios} scenarios, ${est.deployments} VMs.\n\n`
    + 'This deploys real VMs and can cost money. No maintainer has reviewed this research: a direct run skips the review that a pull request gives.')) return;
  button.disabled = true; button.textContent = 'Starting...';
  const r = await api('run', { file: toFile(d), validate_only: validateOnly, analyse: !validateOnly });
  button.disabled = false; button.textContent = label;
  if (!r.ok) { box.hidden = false; put(box, h('p', { class: 'error' }, r.message)); return; }
  d.direct = { validateOnly, run: r.run || null, message: r.message };
  let followed = false;  // the landing page shows the run from here on
  try { if (window.opener && r.run && window.opener.followRun) { window.opener.followRun(r.run); followed = true; } } catch (err) { /* opener closed or elsewhere */ }
  changed(true);
  // A started research needs nothing more here. The window stays open when nothing else shows the run, or when the
  // draft would be lost with it; a validation stays too, because its result is fixed here.
  if (!validateOnly && followed && saveNow()) window.close();
}
function drawDirect(box) {
  const s = draft.direct;
  box.hidden = !s;
  if (!s) return;
  const line = h('div', {});
  put(box, h('h3', {}, s.validateOnly ? 'Validation of this draft' : 'Run of this draft'), line);
  if (s.run) followRun(line, s.run, s.validateOnly, s.validateOnly ? 'try again' : 'run it again');
  else put(line, h('p', { class: 'hint' }, s.message));
}
// A run on GitHub, followed until it completes.
function followRun(line, run, validateOnly, retry) {
  const [busy, noun] = validateOnly ? ['validating...', 'Validation'] : ['running...', 'Research'];
  const poll = async () => {
    const r = await api('run-progress', { id: run.id });
    if (r.ok) {
      const done = r.run.status === 'completed';
      put(line, h('p', {}, h('span', { class: `badge ${done ? (r.run.conclusion === 'success' ? 'ok' : 'err') : ''}` },
        done ? `${noun.toLowerCase()} ${r.run.conclusion}` : busy), ' ', h('a', { href: r.run.url, target: '_blank', rel: 'noopener' }, `${noun} run ↗`),
        done && r.run.conclusion !== 'success' ? ` Open the run to see what ${validateOnly ? 'the plan job' : 'it'} reported, fix it here and ${retry}.` : ''));
      if (!done) tracking.timers.push(setTimeout(poll, 10000));
    } else tracking.timers.push(setTimeout(poll, 15000));
  };
  poll();
}

// A submitted pull request that has been merged or closed: the draft moves on, so it never points at a
// branch that is gone. Merged: the file is on main, so the draft becomes an edit of it (a new pull request).
// Closed without merging: the draft becomes a new research again.
function settlePr(pr) {
  if (!draft || !pr || !['merged', 'closed'].includes(pr.state)) return false;
  draft.lastPr = { number: pr.number, url: pr.url, state: pr.state, title: pr.title || '', at: new Date().toISOString() };
  if (pr.state === 'merged') Object.assign(draft, { mode: 'edit', branch: '', prNumber: null, prUrl: '', origId: draft.id });
  else Object.assign(draft, { mode: 'new', branch: '', prNumber: null, prUrl: '', path: '' });
  draft.submitted = null; draft.prTitle = ''; draft.prBodyTouched = false;
  tracking.timers.forEach(clearTimeout); tracking.timers = [];
  if (pr.state === 'merged' && !ctx.research.some((r) => r.config === draft.path)) ctx.research.push({ id: draft.id, config: draft.path, title: draft.title, cloud: cloudOf(draft) });
  changed(true);
  return true;
}
async function syncPr() {
  if (!draft || !draft.prNumber) return;
  const r = await api('pr-status', { number: draft.prNumber });
  if (!r.ok) return;
  if (!settlePr(r.pr) && draft.submitted) { draft.submitted.pr = Object.assign(draft.submitted.pr || {}, r.pr); changed(true); }
}
function prBanner() {
  const p = draft && draft.lastPr;
  if (!p) return null;
  const merged = p.state === 'merged';
  return h('div', { class: `card pr-note ${merged ? 'ok' : 'closed'}` },
    h('p', {}, h('span', { class: `badge ${merged ? 'ok' : ''}` }, merged ? 'merged' : 'closed'), ' ',
      h('a', { href: p.url, target: '_blank', rel: 'noopener' }, `Pull request #${p.number} \u2197`)),
    h('p', { class: 'hint' }, merged
      ? `The research is on main and can be run under Testing > Run a research on the appliance page. This draft now edits ${draft.path}: submitting again opens a new pull request.`
      : 'It was closed without merging. Submitting again opens a new pull request.'),
    h('button', { type: 'button', class: 'small', onclick: () => { draft.lastPr = null; changed(true); } }, 'Dismiss'));
}

// After submitting: the pull request (needs approval) and the validation run, followed until they settle.
function drawStatus(box) {
  const s = draft.submitted;
  tracking.timers.forEach(clearTimeout); tracking.timers = [];
  if (!s) { box.hidden = true; return; }
  box.hidden = false;
  const prLine = h('p', {});
  const runLine = h('div', {});
  put(box, h('h3', {}, 'Submitted'), h('ul', { class: 'checks inline' }, (s.steps || []).map((x) => h('li', { class: 'ok' }, x))), prLine, runLine);
  const drawPr = (pr) => {
    const cls = { merged: 'ok', approved: 'ok', review: 'warn', changes: 'fail', closed: 'fail' }[pr.state] || '';
    put(prLine, h('span', { class: `badge ${cls}` }, ({ review: 'waiting for approval', approved: 'approved', changes: 'changes requested', merged: 'merged', closed: 'closed' })[pr.state] || pr.state || 'open'),
      ' ', h('a', { href: pr.url, target: '_blank', rel: 'noopener' }, `Pull request #${pr.number} ↗`), ' ', pr.text || 'A maintainer has to approve it before it is merged.');
  };
  drawPr(s.pr);
  const pollPr = async () => {
    const r = await api('pr-status', { number: s.pr.number });
    if (r.ok && settlePr(r.pr)) return;
    if (r.ok) { s.pr = Object.assign(s.pr, r.pr); drawPr(s.pr); save(); }
    tracking.timers.push(setTimeout(pollPr, 30000));
  };
  tracking.timers.push(setTimeout(pollPr, 5000));
  if (s.run) {
    followRun(runLine, s.run, true, 'submit again');
  } else if (s.message && /Validation/.test(s.message)) put(runLine, h('p', { class: 'hint' }, s.message.replace(/^.*?\.\s*It needs[^.]*\.\s*/, '')));
}

// ----------------------------------------------------------------------------- start

async function init() {
  const main = document.getElementById('main');
  put(main, h('p', { class: 'hint' }, 'Loading the schema, the catalogue and the research files from GitHub...'));
  const r = await api('builder-context');
  if (!r.ok) {
    put(main, h('h2', {}, 'Research Builder'), h('p', { class: 'error' }, r.message),
      h('p', {}, 'The builder needs GitHub access on the appliance (Setup > GitHub access) with Contents and Pull requests read and write.'));
    return;
  }
  ctx = r;
  if (!ctx.clouds) {
    // An appliance from before AWS support: Azure only, in the old shape.
    ctx.clouds = { azure: { label: 'Azure', schema: r.schema, schema_error: r.schema_error, catalogue: r.catalogue, catalogue_error: r.catalogue_error,
      builtin_defaults: r.builtin_defaults, account: r.azure, regions: r.locations || [],
      docs: r.docs ? { catalogue: r.docs['test-scenario-catalogue'], limits: r.docs['framework-limits'] } : {} } };
    ctx.shared_docs = r.docs ? { designing: r.docs['designing-a-research'] } : {};
  }
  document.getElementById('repo').textContent = `${ctx.repo} @ ${ctx.ref}${ctx.login ? ` · ${ctx.login}` : ''}`;
  try {
    const saved = JSON.parse(localStorage.getItem(STORE) || 'null');
    if (saved && saved.v === 1) {
      draft = saved; draft.step = 0;
      draft.cloud = cloudOf(saved); // drafts from before AWS support are Azure
      if (saved.azure && !saved.check) {
        draft.check = Object.assign({ cloud: 'azure', account: saved.azure.subscription }, saved.azure);
        draft.checkKey = `["azure",${saved.azureKey}]`; // the same key as checkKey() writes
      }
      delete draft.azure; delete draft.azureKey;
    }
  } catch (err) { draft = null; }
  // An empty draft of a cloud that isn't offered (any more) starts over on Azure; a started one keeps its cloud and
  // the checklist says why it can't run.
  if (draft && !offered(cloudOf(draft)) && !started()) draft = Object.assign(blankDraft('azure'), { step: 0, lastPr: draft.lastPr });
  if (!draft) draft = Object.assign(blankDraft('azure'), { step: 0 });
  startCloud = cloudOf(draft);
  render();
  syncPr();
}
window.addEventListener('DOMContentLoaded', init);
