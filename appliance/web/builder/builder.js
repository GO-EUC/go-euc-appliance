// GO-EUC appliance: Research Builder.
// A guided editor for GO-EUC/benchmarkle research files, based on its guides (docs/designing-a-research.md,
// docs/test-scenario-catalogue.md, docs/framework-limits.md). It talks to /api/benchmarkle/* on the appliance,
// which holds the GitHub token and the Azure sign-in. The draft lives in this browser (localStorage).
'use strict';

const API = '/api/benchmarkle/';
const STORE = 'goeuc-research-builder-draft';
const SETUP_MIN = 50; // estimate per attempt besides OBUX: provision, configure (Windows Update, reboots), destroy
const JOB_LIMIT_MIN = 300; // research.yml: timeout of one scenario job, all attempts included
const STEPS = ['Start', 'Question', 'Fixed settings', 'What varies', 'Scenarios', 'Sample & time', 'Check', 'Submit'];

// Scenario settings: label, kind, what InfluxDB records (null = not recorded), notes from the guides.
const SETTINGS = {
  location: { label: 'Location', kind: 'location', rec: null, note: 'Not recorded in InfluxDB: put it in the scenario name. The analysis shows CPU metrics only when only the region differs.' },
  vm_size: { label: 'VM size', kind: 'text', rec: 'tag sku', note: 'The analysis adds CPU and memory metrics when the size differs. Sizes have different disk caps, which changes storage results too.' },
  image_publisher: { label: 'Image publisher', kind: 'text', rec: null, note: 'Not recorded: only image_sku is. Server images (MicrosoftWindowsServer) are untested as a desktop.' },
  image_offer: { label: 'Image offer', kind: 'text', rec: null, note: 'Not recorded, but a different image_sku is enough for the analysis.' },
  image_sku: { label: 'Image SKU', kind: 'text', rec: 'tag image_sku', note: 'Updates are installed during configure: you compare release plus today\'s updates. Run it in one go.' },
  image_version: { label: 'Image version', kind: 'text', rec: null, note: 'Not recorded, and every scenario installs the current updates, so patch-level differences mostly disappear (catalogue 1.6).' },
  os_disk_type: { label: 'OS disk type', kind: 'enum', rec: 'tag disk_sku', note: '' },
  os_disk_size_gb: { label: 'OS disk size (GB)', kind: 'int', min: 128, max: 4095, rec: 'tag disk_size', note: 'Disks come in size tiers (P10 128, P15 256, P20 512, P30 1024, P40 2048, P50 4096 GiB). Test on tier boundaries.' },
  os_disk_caching: { label: 'Disk caching', kind: 'enum', rec: null, note: 'Not recorded and not detected as a storage change: the report gets CPU metrics only. The scenario name is the only label.' },
  os_disk_placement: { label: 'Ephemeral placement', kind: 'enum', rec: 'disk_sku = Ephemeral_<placement>', note: 'Ephemeral needs Standard_LRS, ReadOnly caching, a VM size with a local disk and a size that fits it.' },
  vm_count: { label: 'VMs per scenario', kind: 'int', min: 1, max: 100, rec: 'number of VMs', note: 'Varying vm_count is a sample-size pilot (catalogue 6.4); the analysis shows CPU metrics only.' },
  'obux.timeout_minutes': { label: 'OBUX timeout (min)', kind: 'int', min: 10, max: 240, rec: null, note: 'Not recorded.' },
  'obux.email': { label: 'OBUX contact email', kind: 'text', rec: null, note: '' },
};
const FIXED_ORDER = ['location', 'vm_size', 'image_publisher', 'image_offer', 'image_sku', 'image_version', 'os_disk_type',
  'os_disk_size_gb', 'os_disk_caching', 'os_disk_placement', 'vm_count', 'obux.timeout_minutes', 'obux.email'];
const VARY_KEYS = ['image_sku', 'image_offer', 'image_publisher', 'image_version', 'vm_size', 'os_disk_type', 'os_disk_size_gb',
  'os_disk_caching', 'os_disk_placement', 'location', 'vm_count'];
const UNRECORDED = new Set(['location', 'image_publisher', 'image_offer', 'image_version', 'os_disk_caching', 'obux.timeout_minutes']);
// The analysis adds disk metrics only when one of these differs (framework-limits.md, Analysis).
const DISK_PROFILE = new Set(['os_disk_type', 'os_disk_size_gb', 'vm_size', 'image_sku', 'os_disk_placement']);
const FALLBACK_ENUMS = {
  os_disk_type: ['Standard_LRS', 'StandardSSD_LRS', 'Premium_LRS', 'PremiumV2_LRS', 'StandardSSD_ZRS', 'Premium_ZRS'],
  os_disk_caching: ['None', 'ReadOnly', 'ReadWrite'],
  os_disk_placement: ['None', 'CacheDisk', 'ResourceDisk', 'NvmeDisk'],
};
const BAD_DISK_TYPES = { PremiumV2_LRS: 'fail', StandardSSD_ZRS: 'warn', Premium_ZRS: 'warn' };
// Used when the appliance isn't signed in to Azure (the list then comes from the Azure sign-in).
const FALLBACK_LOCATIONS = [
  ['Europe', ['West Europe', 'North Europe', 'France Central', 'Germany West Central', 'Italy North', 'Norway East', 'Poland Central', 'Spain Central', 'Sweden Central', 'Switzerland North']],
  ['UK', ['UK South', 'UK West']],
  ['US', ['East US', 'East US 2', 'Central US', 'South Central US', 'West US 2', 'West US 3']],
  ['Asia Pacific', ['Australia East', 'Southeast Asia', 'East Asia', 'Japan East', 'Central India', 'Korea Central']],
  ['Other', ['Canada Central', 'Brazil South', 'South Africa North', 'UAE North']],
];
function locationGroups() {
  if (ctx && ctx.locations && ctx.locations.length) {
    const groups = {};
    for (const l of ctx.locations) (groups[l.geo || 'Other'] = groups[l.geo || 'Other'] || []).push(l.display);
    const order = ['Europe', 'UK', 'US', 'Canada', 'Mexico', 'South America', 'Asia Pacific', 'Middle East', 'Africa'];
    return Object.entries(groups).sort((a, b) => ((order.indexOf(a[0]) + 1) || 99) - ((order.indexOf(b[0]) + 1) || 99));
  }
  return FALLBACK_LOCATIONS;
}
function locationSelect(value, onchange, placeholder) {
  const groups = locationGroups();
  const known = groups.some(([, list]) => list.includes(value));
  return h('select', { onchange: (e) => onchange(e.target.value) },
    placeholder ? h('option', { value: '' }, placeholder) : null,
    !known && value ? h('option', { value, selected: true }, `${value} (not in the list)`) : null,
    groups.map(([geo, list]) => h('optgroup', { label: geo }, list.map((name) => h('option', { value: name, selected: name === value }, name)))));
}

let ctx = null; // builder-context from the appliance
let draft = null;
let saveTimer = null;
const tracking = { run: null, pr: null, timers: [] };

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
  const p = ctx && ctx.schema && ctx.schema.definitions && ctx.schema.definitions.scenarioSettings.properties[key];
  return (p && p.enum) || FALLBACK_ENUMS[key] || [];
}
function vcpusOf(size, location) {
  const az = draft && draft.azure && draft.azure.sizes;
  const loc = String(location || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  const hit = az && az[`${loc}|${String(size).toLowerCase()}`];
  if (hit && hit.vcpus) return hit.vcpus;
  const m = /^Standard_[A-Za-z]+?(\d+)/.exec(size || '');
  return m ? Number(m[1]) : 0;
}
async function api(path, body) {
  const opts = body === undefined ? { cache: 'no-store' } :
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  const res = await fetch(API + path, opts);
  let data;
  try { data = await res.json(); } catch (err) { data = { ok: false, message: `The appliance answered ${res.status}.` }; }
  return data;
}

// ----------------------------------------------------------------------------- draft model

function flatDefaults(defaults) {
  const out = {};
  const b = ctx.builtin_defaults;
  for (const key of FIXED_ORDER) {
    if (key.startsWith('obux.')) {
      const sub = key.slice(5);
      const v = defaults && defaults.obux && defaults.obux[sub] !== undefined ? defaults.obux[sub] : b.obux[sub];
      out[key] = v;
    } else {
      out[key] = defaults && defaults[key] !== undefined ? defaults[key] : b[key];
    }
  }
  return out;
}
function flatScenario(sc) {
  const s = {};
  for (const [k, v] of Object.entries(sc)) {
    if (k === 'name') continue;
    if (k === 'obux' && v && typeof v === 'object') for (const [ok, ov] of Object.entries(v)) s[`obux.${ok}`] = ov;
    else s[k] = v;
  }
  return { name: sc.name || '', s };
}
function blankDraft() {
  return {
    v: 1, mode: 'new', path: '', branch: '', prNumber: null, prUrl: '', template: '', origId: '',
    question: '', title: '', id: '', idTouched: false,
    defaults: flatDefaults({ vm_count: 10, obux: { timeout_minutes: 60 } }),
    vary: [], values: {}, aa: false,
    scenarios: [],
    execution: clone(ctx.default_execution),
    influx: clone(ctx.influx_placeholder),
    step: 0, validate: true, prTitle: '', prBody: '', prBodyTouched: false, azure: null, azureKey: '', submitted: null,
  };
}
function draftFromFile(cfg, meta) {
  const d = blankDraft();
  Object.assign(d, meta || {});
  const r = cfg.research || {};
  d.question = r.description || ''; d.title = r.title || ''; d.id = r.id || ''; d.idTouched = true;
  d.defaults = flatDefaults(cfg.defaults || {});
  d.scenarios = (cfg.scenarios || []).map(flatScenario);
  d.vary = [...new Set(d.scenarios.flatMap((sc) => Object.keys(sc.s)))];
  d.values = {};
  for (const key of d.vary) d.values[key] = [...new Set(d.scenarios.map((sc) => (key in sc.s ? sc.s[key] : d.defaults[key])))];
  d.execution = Object.assign(clone(ctx.default_execution), cfg.execution || {});
  if (meta && meta.keepInflux && cfg.influx) d.influx = clone(cfg.influx);
  return d;
}
function effective(sc) { return Object.assign({}, draft.defaults, sc.s, { name: sc.name }); }
function toFile(d) {
  const research = { id: d.id, title: d.title };
  if (d.question.trim()) research.description = d.question.trim();
  const defaults = {};
  const obux = {};
  for (const key of FIXED_ORDER) {
    const v = d.defaults[key];
    if (key.startsWith('obux.')) {
      if (key === 'obux.email' && !v) continue;
      obux[key.slice(5)] = v;
    } else defaults[key] = v;
  }
  defaults.obux = obux;
  const scenarios = d.scenarios.map((sc) => {
    const out = { name: sc.name };
    const ob = {};
    for (const [k, v] of Object.entries(sc.s)) {
      if (k.startsWith('obux.')) ob[k.slice(5)] = v; else out[k] = v;
    }
    if (Object.keys(ob).length) out.obux = ob;
    return out;
  });
  return { research, influx: d.influx, defaults, scenarios, execution: d.execution };
}
function save() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    try {
      localStorage.setItem(STORE, JSON.stringify(draft));
      document.getElementById('saved').textContent = `draft saved ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
    } catch (err) { /* storage full or disabled: the draft lives only in this window */ }
  }, 300);
}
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
  let deployments = 0, peak = 0, worstScenario = 0, total = 0, totalRetries = 0;
  for (const sc of scs) {
    const n = Number(sc.vm_count) || 1;
    const t = Number(sc['obux.timeout_minutes']) || 60;
    deployments += n;
    peak = Math.max(peak, n * vcpusOf(sc.vm_size, sc.location));
    worstScenario = Math.max(worstScenario, attempts * (SETUP_MIN + t));
    total += SETUP_MIN + t;
    totalRetries += attempts * (SETUP_MIN + t);
  }
  return { scenarios: scs.length, deployments, peak, worstScenario, total, totalRetries, maxVms: Math.max(0, ...scs.map((s) => Number(s.vm_count) || 1)) };
}

function checks() {
  const out = [];
  const add = (level, step, text, checklist) => out.push({ level, step, text, checklist });
  const d = draft;
  const file = toFile(d);
  const scs = d.scenarios.map(effective);
  const ids = new Set((ctx.research || []).map((r) => r.id).filter(Boolean));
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
  add('ok', 2, 'Every setting pinned in defaults (the builder writes all of them)', true);
  for (const sc of scs) {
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
  if (d.influx.url === ctx.influx_placeholder.url) add('info', 2, 'influx.url is the placeholder: your environment\'s INFLUX_URL replaces it at run time');
  if (!d.defaults['obux.email']) add('info', 2, 'No OBUX email: the environment\'s OBUX_EMAIL is used when set');
  // 3-4 scenarios
  if (scs.length < 2) add('fail', 4, 'At least 2 scenarios: the analysis compares with a baseline (use an A/A pair for a single setup)', true);
  else add('ok', 4, `Baseline first: ${scs[0].name || '(unnamed)'}`, true);
  const names = d.scenarios.map((s) => s.name);
  const badNames = names.filter((n) => !SLUG24.test(n));
  if (badNames.length) add('fail', 4, `Scenario names: lowercase a-z, 0-9 and -, max 24 (${badNames.map((n) => n || '(empty)').join(', ')})`, true);
  else if (new Set(names).size !== names.length) add('fail', 4, 'Scenario names must be unique', true);
  else if (names.some((n) => /^(test|scenario|s|run)?-?\d+$/.test(n))) add('warn', 4, 'Name scenarios after the difference (premium-512-readonly, not test2)', true);
  else if (scs.length) add('ok', 4, 'Scenario names are valid and unique', true);
  const varied = VARY_KEYS.filter((k) => new Set(scs.map((s) => JSON.stringify(s[k]))).size > 1);
  const unrecorded = varied.filter((k) => UNRECORDED.has(k));
  if (unrecorded.length) add('warn', 4, `${unrecorded.map((k) => SETTINGS[k].label).join(', ')} isn't recorded in InfluxDB: the scenario name is the only label`);
  if (varied.length && !varied.some((k) => DISK_PROFILE.has(k))) add('warn', 4, 'Only caching, location or vm_count differ: the analysis shows CPU metrics only, no disk metrics');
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
  // 6 check
  const json = JSON.stringify(file);
  if (/github_pat_|ghp_[A-Za-z0-9]{20}|sk-ant-|-----BEGIN/.test(json)) add('fail', 6, 'The file looks like it contains a secret', true);
  else add('ok', 6, 'No secrets in the file', true);
  if (ctx.schema) for (const e of schemaErrors(ctx.schema, file)) add('fail', /^\/research/.test(e) ? 1 : /^\/defaults/.test(e) ? 2 : /^\/execution/.test(e) ? 5 : 4, `Schema: ${e}`);
  if (draft.azure && draft.azureKey === azureKey()) {
    for (const r of draft.azure.results) add(r.level, 6, `Azure: ${r.text}`);
  } else add('warn', 6, 'Azure not checked yet: image, VM size and quota (Check step)', true);
  return out;
}
function azureKey() {
  return JSON.stringify(draft.scenarios.map((sc) => {
    const e = effective(sc);
    return [e.location, e.vm_size, e.vm_count, e.image_publisher, e.image_offer, e.image_sku, e.image_version, e.os_disk_placement, e.os_disk_size_gb];
  }));
}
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
  const docs = ctx && ctx.docs;
  put(document.getElementById('guides'), ...(docs ? [
    ['designing-a-research', 'Designing a research'], ['test-scenario-catalogue', 'Test scenario catalogue'], ['framework-limits', 'Framework limits'],
  ].map(([k, label]) => h('a', { href: docs[k], target: '_blank', rel: 'noopener' }, label, ' ↗')) : []));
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
      h('tr', {}, h('td', {}, 'Scenarios'), h('td', {}, est.scenarios)),
      h('tr', {}, h('td', {}, 'VM deployments'), h('td', {}, est.deployments)),
      h('tr', {}, h('td', {}, 'Peak vCPUs'), h('td', {}, est.peak ? `${est.peak} (largest scenario)` : '?')),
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
  if (hasContent && !confirm('Replace the current draft?')) return;
  draft = newDraft; draft.step = 1; changed(true);
}

function stepStart() {
  const sel = { template: null };
  const out = stepHead(0, 'Start from a template from the Test scenario catalogue, from scratch, or from an existing research file. Your draft is kept in this browser.');
  if (ctx.load_error) out.push(h('p', { class: 'error' }, ctx.load_error));
  const cards = [];
  if (draft && (draft.title || draft.scenarios.length)) {
    cards.push(h('div', { class: 'card' }, h('h3', {}, 'Continue your draft'),
      h('p', {}, `${draft.title || '(untitled)'} · ${draft.scenarios.length} scenario(s) · ${draft.mode === 'new' ? 'new research' : draft.mode === 'edit' ? `edit of ${draft.path}` : `PR #${draft.prNumber}`}`),
      h('button', { type: 'button', class: 'primary', onclick: () => { draft.step = 1; changed(true); } }, 'Continue')));
  }
  const ai = ctx.claude || {};
  if (ai.key) cards.unshift(askClaudeCard(ai));
  cards.push(h('div', { class: 'card' }, h('h3', {}, 'Blank research'), h('p', {}, 'Built-in defaults, 10 VMs per scenario; you add the scenarios.'),
    h('button', { type: 'button', onclick: () => startFrom(blankDraft()) }, 'Start blank')));
  const files = (ctx.research || []);
  const fileSel = h('select', {}, files.map((f) => h('option', { value: f.config }, `${f.title} (${f.config})`)));
  cards.push(h('div', { class: 'card' }, h('h3', {}, 'Edit an existing research file'),
    h('p', {}, 'Opens a pull request that changes the file on a dated branch.'), fileSel,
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

  out.push(h('h3', {}, 'From the Test scenario catalogue'));
  const cat = ctx.catalogue;
  if (!cat) { out.push(h('p', { class: 'error' }, ctx.catalogue_error || 'The catalogue is unavailable.')); return out; }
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

const PRICE = { input: 4, output: 20, cacheRead: 0.2, cacheWrite: 5 }; // claude-opus-5-5, $ per million tokens
function aiCost(usage) {
  const list = [].concat(usage || []);
  const sum = (k) => list.reduce((n, u) => n + (u[k] || 0), 0);
  const dollars = (sum('input') * PRICE.input + sum('output') * PRICE.output + sum('cache_read') * PRICE.cacheRead + sum('cache_write') * PRICE.cacheWrite) / 1e6;
  return `${list.length} request(s), ${(sum('input') + sum('cache_read') + sum('cache_write')).toLocaleString()} tokens in, ${sum('output').toLocaleString()} out, about $${dollars.toFixed(2)}`;
}
function askClaudeCard(ai) {
  const hasDraft = draft && (draft.title || draft.scenarios.length);
  const prompt = h('textarea', { rows: 5, placeholder: 'For example: "Does an ephemeral OS disk make Windows 11 25H2 logons faster than Premium SSD on a 4-vCPU AMD VM?" or "Compare D4as_v6 and D4as_v7 with 10 VMs each in Sweden Central."' },
    (draft && draft.ai && draft.ai.prompt) || '');
  const change = h('input', { type: 'checkbox' });
  const status = h('p', { class: 'hint' });
  const button = h('button', { type: 'button', class: 'primary', disabled: !ai.available, onclick: async () => {
    const text = prompt.value.trim();
    if (text.length < 10) { status.textContent = 'Describe what you want to test (a sentence or two).'; return; }
    const useCurrent = change.checked && hasDraft;
    button.disabled = true;
    status.className = 'hint';
    const started = Date.now();
    const tick = setInterval(() => {
      const s = Math.round((Date.now() - started) / 1000);
      status.textContent = `Claude is designing the research with the benchmarkle guides... ${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')} (usually one to three minutes)`;
    }, 1000);
    const r = await api('claude-research', { prompt: text, current: useCurrent ? toFile(draft) : null });
    clearInterval(tick);
    button.disabled = false;
    if (!r.ok) { status.textContent = r.message; status.className = 'error'; return; }
    const keep = useCurrent ? { mode: draft.mode, path: draft.path, branch: draft.branch, prNumber: draft.prNumber, prUrl: draft.prUrl, origId: draft.origId, keepInflux: true } : { mode: 'new' };
    const d = draftFromFile(r.research, keep);
    if (useCurrent) { d.influx = clone(draft.influx); d.submitted = draft.submitted; } else d.influx = clone(ctx.influx_placeholder);
    if (/@example\.com$/.test(d.defaults['obux.email'] || '')) d.defaults['obux.email'] = '';
    d.ai = { prompt: text, explanation: r.explanation, caveats: r.caveats || [], problems: r.problems || [], repaired: r.repaired, usage: r.usage, at: new Date().toISOString() };
    if (useCurrent) { draft = d; draft.step = 1; changed(true); } else startFrom(d);
  } }, 'Design with Claude');
  return h('div', { class: 'card wide ai' },
    h('h3', {}, 'Ask Claude ', h('span', { class: 'badge ok' }, 'uses your Anthropic API key')),
    h('p', {}, "Describe the test in your own words. Claude designs the research with benchmarkle's own guides (Designing a research, the Test scenario catalogue, Framework limits and the schema); the builder then checks it, and you review and adjust it in the steps before anything is submitted."),
    prompt,
    hasDraft ? h('label', { class: 'check' }, change, 'Change my current draft instead of starting a new research') : null,
    button,
    !ai.available ? h('p', { class: 'error' }, "The Anthropic SDK isn't installed on the appliance yet: run Maintenance > Run Full Appliance Update.") : null,
    status,
    h('p', { class: 'hint' }, 'Each design is one or two requests to Claude Opus 5.5, typically a few tens of cents; the guides are cached between requests.'));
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
    h('p', { class: 'hint' }, `${a.repaired ? 'The first design failed validation and Claude repaired it. ' : ''}${aiCost(a.usage)}. Review every step: Claude's design is a starting point, not a check.`),
    h('button', { type: 'button', onclick: () => { draft.ai = null; changed(true); } }, 'Hide'));
}

function stepQuestion() {
  const d = draft;
  const idInput = h('input', { type: 'text', value: d.id, maxlength: 40, oninput: (e) => { d.id = e.target.value.trim(); d.idTouched = true; changed(); } });
  return [
    ...stepHead(1, 'Write the question down, with one variable. Good: "Does ReadOnly caching beat ReadWrite on a 512 GB Premium SSD?" Too broad: "Which disk and VM size is best?"'),
    aiNotes(),
    field('What do you want to find out?', h('textarea', { rows: 3, oninput: (e) => { d.question = e.target.value; changed(); } }, d.question),
      h('p', { class: 'hint' }, 'Stored as research.description: shown in the plan summary and to whoever reads the data later.')),
    field('Title', h('input', { type: 'text', value: d.title, maxlength: 120, oninput: (e) => {
      d.title = e.target.value;
      if (!d.idTouched && d.mode === 'new') { d.id = slugify(d.title, 40); idInput.value = d.id; }
      changed();
    } }), h('p', { class: 'hint' }, '3-120 characters, stored with every data point.')),
    field('Research id', idInput, h('p', { class: 'hint' }, `Lowercase a-z, 0-9 and -, max 40. Becomes research/${d.mode === 'new' ? '<id>' : ''}.json and the research tag in InfluxDB; the analysis finds runs by it.`)),
    issuesFor(1), navButtons(1)];
}

function settingInput(key, value, onchange, opts) {
  const meta = SETTINGS[key];
  opts = opts || {};
  if (meta.kind === 'enum') {
    return h('select', { onchange: (e) => onchange(e.target.value) }, enumOf(key).map((v) =>
      h('option', { value: v, selected: v === value }, v + (BAD_DISK_TYPES[v] ? ' (fails or untested)' : ''))));
  }
  if (meta.kind === 'location') return locationSelect(value, onchange);
  if (meta.kind === 'int') {
    return h('input', { type: 'number', min: meta.min, max: meta.max, value, oninput: (e) => { const n = parseInt(e.target.value, 10); if (!Number.isNaN(n)) onchange(n); } });
  }
  return h('input', { type: 'text', value: value === undefined ? '' : value, list: opts.list ? `dl-${key.replace('.', '-')}` : null, oninput: (e) => onchange(e.target.value.trim()) });
}
function suggestions() {
  const vals = {};
  const add = (k, v) => { if (v === undefined || v === '' || typeof v === 'object') return; (vals[k] = vals[k] || new Set()).add(String(v)); };
  const files = [...((ctx.catalogue && ctx.catalogue.templates) || []).map((t) => t.file).filter(Boolean)];
  for (const f of files) {
    for (const [k, v] of Object.entries(f.defaults || {})) add(k, v);
    for (const sc of f.scenarios || []) for (const [k, v] of Object.entries(sc)) add(k, v);
  }
  return vals;
}
function datalists() {
  const vals = suggestions();
  return Object.entries(vals).filter(([k]) => SETTINGS[k] && SETTINGS[k].kind === 'text').map(([k, set]) =>
    h('datalist', { id: `dl-${k.replace('.', '-')}` }, [...set].sort().map((v) => h('option', { value: v }))));
}
function tierLabel(gb) {
  const tiers = [[128, 'P10/E10'], [256, 'P15/E15'], [512, 'P20/E20'], [1024, 'P30/E30'], [2048, 'P40/E40'], [4096, 'P50/E50']];
  const t = tiers.find(([size]) => gb <= size);
  return t ? `billed and capped as the ${t[0]} GiB tier (${t[1]})${gb !== t[0] ? ': test on tier boundaries' : ''}` : '';
}

function stepFixed() {
  const d = draft;
  const rows = FIXED_ORDER.map((key) => {
    const meta = SETTINGS[key];
    const builtin = key.startsWith('obux.') ? ctx.builtin_defaults.obux[key.slice(5)] : ctx.builtin_defaults[key];
    const note = h('span', { class: 'hint' });
    const setNote = () => {
      const bits = [meta.rec ? `recorded as ${meta.rec}` : 'not recorded in InfluxDB'];
      if (key !== 'obux.email' && builtin !== undefined && builtin !== '' && builtin !== d.defaults[key]) bits.push(`built-in default ${builtin}`);
      if (key === 'os_disk_size_gb') bits.push(tierLabel(d.defaults[key]));
      if (key === 'image_version') bits.push('pin a version to compare across runs');
      if (key === 'vm_count') bits.push('your sample size: at least 5, preferably 10');
      if (key === 'obux.email') bits.push('optional; your environment\'s OBUX_EMAIL overrides it');
      note.textContent = bits.filter(Boolean).join(' · ');
    };
    setNote();
    const input = settingInput(key, d.defaults[key], (v) => {
      d.defaults[key] = v;
      if (key === 'os_disk_placement' && v !== 'None') {
        d.defaults.os_disk_type = 'Standard_LRS'; d.defaults.os_disk_caching = 'ReadOnly';
        changed(true); return;
      }
      setNote(); changed();
    }, { list: true });
    const varied = d.vary.includes(key);
    return h('tr', {}, h('td', {}, meta.label, varied ? h('span', { class: 'badge warn' }, 'varies') : null), h('td', {}, input), h('td', {}, note));
  });
  return [
    ...stepHead(2, 'Pin everything that stays the same, explicitly, even when it equals the built-in default: built-in defaults can change, and an explicit file is a record of what was tested. Scenarios then contain only the setting that differs.'),
    h('table', { class: 'form' }, rows), datalists(),
    h('p', { class: 'hint' }, 'PremiumV2_LRS and the ZRS disk types pass the schema but fail or are untested at deploy time. Choosing an ephemeral placement sets Standard_LRS and ReadOnly, as Azure requires.'),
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
      case 'location': return slugify(s.replace(/\s+/g, ''), 20);
      case 'image_version': return `v${slugify(s, 18)}`;
      default: return slugify(s, 20);
    }
  };
  return slugify(Object.entries(values).map(([k, v]) => part(k, v)).join('-'), 24);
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
      const meta = SETTINGS[key];
      const current = d.values[key] || [d.defaults[key]];
      let editor;
      if (meta.kind === 'enum') {
        editor = h('div', { class: 'chips' }, enumOf(key).map((v) => h('label', { class: 'check' },
          h('input', { type: 'checkbox', checked: current.includes(v), onchange: (e) => {
            const next = e.target.checked ? [...current, v] : current.filter((x) => x !== v);
            d.values[key] = enumOf(key).filter((x) => next.includes(x));
            if (d.values[key][0] !== current[0] && current.includes(d.defaults[key])) d.values[key] = [d.defaults[key], ...d.values[key].filter((x) => x !== d.defaults[key])];
            changed(); draw(); showCount();
          } }), v)));
      } else if (meta.kind === 'location') {
        editor = h('div', {},
          h('div', { class: 'chips' }, current.map((v, idx) => h('span', { class: 'chip' }, idx === 0 ? `\u2605 ${v}` : v,
            h('button', { type: 'button', class: 'icon', title: 'Remove', onclick: () => { d.values[key] = current.filter((x) => x !== v); changed(); draw(); showCount(); } }, '\u2715')))),
          locationSelect('', (v) => { if (v && !current.includes(v)) { d.values[key] = [...current, v]; changed(); draw(); showCount(); } }, '+ add a region to compare'));
      } else {
        editor = h('input', { type: 'text', value: current.join(', '), list: `dl-${key}`, placeholder: 'values, comma-separated (the first is the baseline)',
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
        if (!values.length) { alert(`Give at least one value for ${SETTINGS[key].label}.`); return; }
        const next = [];
        for (const row of rows) for (const v of values) next.push(Object.assign({}, row, { [key]: v }));
        rows = next;
      }
    }
    if (d.scenarios.length && !confirm(`Replace the ${d.scenarios.length} current scenario(s) with ${rows.length} new one(s)?`)) return;
    const names = uniqueNames(d.aa ? ['baseline-a', 'baseline-b'] : rows.map((r) => scenarioName(r)));
    d.scenarios = rows.map((r, i) => ({ name: names[i], s: Object.fromEntries(Object.entries(r).filter(([k]) => k)) }));
    // the baseline values become the fixed defaults, so the first scenario differs from nothing
    if (!d.aa) for (const key of d.vary) d.defaults[key] = d.values[key][0];
    d.step = 4; changed(true);
  };
  const countP = h('p', { class: 'hint' });
  function showCount() { const n = d.aa ? 2 : combos(); countP.textContent = n ? `${n} scenario(s) will be created.` : ''; }
  draw(); showCount();
  return [
    ...stepHead(3, 'Pick the setting you compare: one variable gives the cleanest answer. With several, every combination becomes a scenario you run one after another.'),
    h('div', { class: 'chips big' }, VARY_KEYS.map((key) => h('label', { class: 'check' },
      h('input', { type: 'checkbox', checked: d.vary.includes(key), disabled: d.aa, onchange: (e) => {
        d.vary = e.target.checked ? [...d.vary, key] : d.vary.filter((k) => k !== key);
        if (e.target.checked && !d.values[key]) d.values[key] = [d.defaults[key]];
        changed(); draw(); showCount();
      } }), SETTINGS[key].label)),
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
    h('option', { value: '' }, '+ add a setting column'), VARY_KEYS.concat(['obux.timeout_minutes']).filter((k) => !keys.includes(k)).map((k) => h('option', { value: k }, SETTINGS[k].label)));
  const rows = d.scenarios.map((sc, i) => h('tr', { class: i === 0 ? 'baseline' : '' },
    h('td', { class: 'order' },
      h('button', { type: 'button', class: 'icon', title: 'Up', disabled: i === 0, onclick: () => move(i, i - 1) }, '↑'),
      h('button', { type: 'button', class: 'icon', title: 'Down', disabled: i === d.scenarios.length - 1, onclick: () => move(i, i + 1) }, '↓'),
      h('button', { type: 'button', class: `icon ${i === 0 ? 'star' : ''}`, title: i === 0 ? 'Baseline' : 'Make this the baseline', onclick: () => i && move(i, 0) }, i === 0 ? '★' : '☆')),
    h('td', {}, h('input', { type: 'text', value: sc.name, maxlength: 24, oninput: (e) => { sc.name = e.target.value.trim(); changed(); } })),
    keys.map((key) => h('td', {}, settingInput(key, key in sc.s ? sc.s[key] : d.defaults[key], (v) => {
      if (v === d.defaults[key]) delete sc.s[key]; else sc.s[key] = v;
      if (key === 'os_disk_placement' && v !== 'None') { sc.s.os_disk_type = 'Standard_LRS'; sc.s.os_disk_caching = 'ReadOnly'; changed(true); return; }
      changed();
    }, { list: true }))),
    h('td', {}, h('button', { type: 'button', class: 'icon', title: 'Remove', onclick: () => { d.scenarios.splice(i, 1); changed(true); } }, '✕'))));
  return [
    ...stepHead(4, 'The first scenario is the baseline: every other scenario is compared with it, so put your reference (current production, the cheapest, the older OS) first. Each scenario contains only what differs from the fixed settings.'),
    h('table', { class: 'scenarios' },
      h('tr', {}, h('th', {}, ''), h('th', {}, 'Name'), keys.map((k) => h('th', {}, SETTINGS[k].label)), h('th', {}, '')),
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
    h('p', { class: 'hint' }, 'Names: lowercase a-z, 0-9 and -, max 24, unique. Describe the difference (premium-512-readonly, not test2): caching, location, image version and the OBUX timeout are stored nowhere else.'),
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
      num('vm_count', d.defaults, 'VMs per scenario', 1, 100, 'At least 5, preferably 10. Peak vCPUs (vm_count × vCPUs of the size) must fit your quota; only the largest scenario counts.'),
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
  const azureBox = h('div', { class: 'card' });
  const drawAzure = (busy, message) => {
    const fresh = d.azure && d.azureKey === azureKey();
    put(azureBox, 
      h('h3', {}, 'Azure ', h('span', { class: 'badge' }, ctx.azure ? `signed in: ${ctx.azure.subscription}` : 'not signed in')),
      h('p', {}, 'Checks, read-only, with the appliance\'s Azure sign-in: the image SKUs exist in the region, the VM sizes are offered and not restricted, the vCPU quota fits the largest scenario, and ephemeral disks fit the local disk.'),
      message ? h('p', { class: 'error' }, message) : null,
      d.azure && fresh ? h('p', { class: 'hint' }, `Last checked ${new Date(d.azure.at).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' })} in ${d.azure.subscription}: `
        + `${d.azure.results.filter((x) => x.level === 'ok').length} passed, ${d.azure.results.filter((x) => x.level !== 'ok').length} to look at (listed above).`) : null,
      d.azure && !fresh ? h('p', { class: 'hint' }, 'The scenarios changed since the last check.') : null,
      h('button', { type: 'button', class: 'primary', disabled: busy || !ctx.azure, onclick: async () => {
        drawAzure(true);
        const r = await api('azure-check', { file: toFile(d) });
        if (!r.ok) { drawAzure(false, r.message); return; }
        d.azure = { results: r.results, sizes: r.sizes, subscription: r.subscription, at: new Date().toISOString() };
        d.azureKey = azureKey();
        changed(true);
      } }, busy ? 'Checking Azure...' : (d.azure ? 'Check again' : 'Check Azure')),
      !ctx.azure ? h('p', { class: 'hint' }, 'Sign in under Testing > 2. Azure on the appliance page first.') : null);
  };
  drawAzure(false);
  const json = JSON.stringify(toFile(d), null, 2);
  return [
    ...stepHead(6, 'The checklist from Designing a research, evaluated for your file, plus the pitfalls from Framework limits.'),
    draft.ai && draft.ai.caveats.length ? h('details', { class: 'card' }, h('summary', {}, `Claude's caveats (${draft.ai.caveats.length})`), h('ul', {}, draft.ai.caveats.map((c) => h('li', {}, c)))) : null,
    ...group('fail', 'Must fix'), ...group('warn', 'Worth a look'), ...group('info', 'Good to know'), ...group('ok', 'Done'),
    azureBox,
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
  lines.push('', '★ = baseline. Fixed settings: ' + FIXED_ORDER.filter((k) => k !== 'obux.email').map((k) => `\`${k}\` ${d.defaults[k]}`).join(', ') + '.', '');
  lines.push('## Estimate', '', `${est.scenarios} scenarios, ${est.deployments} VM deployments, peak ${est.peak || '?'} vCPUs, about ${fmtMin(est.total)} (up to ${fmtMin(est.totalRetries)} with retries).`, '');
  lines.push('## Checklist', '');
  for (const c of list.filter((x) => x.checklist)) lines.push(`- [${c.level === 'ok' ? 'x' : ' '}] ${c.text}`);
  const warns = list.filter((c) => c.level === 'warn' && !c.checklist);
  if (warns.length) { lines.push('', '**Warnings**', ''); for (const c of warns) lines.push(`- ${c.text}`); }
  if (d.azure && d.azureKey === azureKey()) lines.push('', `Azure checked in ${d.azure.subscription}: ${d.azure.results.filter((r) => r.level === 'ok').length} ok, ${d.azure.results.filter((r) => r.level !== 'ok').length} warning(s) or problem(s).`);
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
  const out = [
    ...stepHead(7, 'The appliance creates a branch in the benchmarkle repository, commits the file and opens a pull request in your name. A maintainer reviews and approves it before it is merged.'),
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
    ctx.environment ? `Validate the file on the branch afterwards (validate-only run in ${ctx.environment}, no cost)` : 'Validate on the branch (set up your environment under Testing > 1 first)'),
    fails.length ? h('ul', { class: 'checks inline' }, fails.map((c) => h('li', { class: 'fail', onclick: () => { d.step = c.step; changed(true); } }, c.text))) : null,
    h('button', { type: 'button', class: 'primary', disabled: !!fails.length, onclick: async (e) => {
      e.target.disabled = true; e.target.textContent = 'Submitting...';
      const r = await api('submit-research', { file: toFile(d), mode: d.mode, path: d.path, branch: d.branch,
        pr_title: d.prTitle, pr_body: d.prBody, validate: d.validate && !!ctx.environment });
      if (!r.ok) { e.target.disabled = false; e.target.textContent = 'Try again'; put(status, h('p', { class: 'error' }, r.message)); return; }
      d.submitted = { at: new Date().toISOString(), pr: r.pr, run: r.run, steps: r.steps, message: r.message };
      // From now on this draft continues the pull request.
      Object.assign(d, { mode: 'update', branch: r.branch, path: r.path, prNumber: r.pr.number, prUrl: r.pr.url, origId: d.id });
      ctx.research.push({ id: d.id, config: r.path, title: d.title });
      try { if (window.opener && r.run && window.opener.followRun) window.opener.followRun(r.run); } catch (err) { /* opener closed or elsewhere */ }
      changed(true);
    } }, d.mode === 'update' ? `Update pull request #${d.prNumber}` : 'Open pull request'),
    status];
  drawStatus(status);
  return out;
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
  if (pr.state === 'merged' && !ctx.research.some((r) => r.config === draft.path)) ctx.research.push({ id: draft.id, config: draft.path, title: draft.title });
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
      ? `The research is on main and can be run from the Testing section. This draft now edits ${draft.path}: submitting again opens a new pull request.`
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
    const pollRun = async () => {
      const r = await api('run-progress', { id: s.run.id });
      if (r.ok) {
        const done = r.run.status === 'completed';
        put(runLine, h('p', {}, h('span', { class: `badge ${done ? (r.run.conclusion === 'success' ? 'ok' : 'err') : ''}` },
          done ? `validation ${r.run.conclusion}` : 'validating...'), ' ', h('a', { href: r.run.url, target: '_blank', rel: 'noopener' }, 'Validation run ↗'),
          done && r.run.conclusion !== 'success' ? ' Open the run to see what the plan job reported, fix it here and submit again.' : ''));
        if (!done) tracking.timers.push(setTimeout(pollRun, 10000));
      } else tracking.timers.push(setTimeout(pollRun, 15000));
    };
    pollRun();
  } else if (s.message && /Validation/.test(s.message)) put(runLine, h('p', { class: 'hint' }, s.message.replace(/^.*?\.\s*It needs[^.]*\.\s*/, '')));
}

// ----------------------------------------------------------------------------- start

async function init() {
  const main = document.getElementById('main');
  put(main, h('p', { class: 'hint' }, 'Loading the schema, the catalogue and the research files from GitHub...'));
  const r = await api('builder-context');
  if (!r.ok) {
    put(main, h('h2', {}, 'Research Builder'), h('p', { class: 'error' }, r.message),
      h('p', {}, 'The builder needs GitHub access on the appliance (Testing > GitHub access) with Contents and Pull requests read and write.'));
    return;
  }
  ctx = r;
  document.getElementById('repo').textContent = `${ctx.repo} @ ${ctx.ref}${ctx.login ? ` · ${ctx.login}` : ''}`;
  try {
    const saved = JSON.parse(localStorage.getItem(STORE) || 'null');
    if (saved && saved.v === 1) { draft = saved; draft.step = 0; }
  } catch (err) { draft = null; }
  if (!draft) draft = Object.assign(blankDraft(), { step: 0 });
  render();
  syncPr();
}
window.addEventListener('DOMContentLoaded', init);
