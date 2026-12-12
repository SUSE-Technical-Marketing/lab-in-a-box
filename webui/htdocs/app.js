"use strict";
/*
 * lab-builder frontend.
 *
 * The lab is built on a canvas of 3D cubes (VM, cluster, add-on, common settings):
 * drag them in, double-click to edit. Each editor is the same schema-driven form
 * as before; the canvas only changes how the lab.json is assembled.
 *
 * The renderer knows nothing about any specific script or field. It walks a
 * schema tree (Option B): any object with `name`+`type` is a FIELD, wherever it
 * lives; `fields`/`sections` are structural wrappers that don't appear in output;
 * any other named object is a GROUP that becomes an output key. So new fields,
 * new components and new nested sections all render with zero code changes.
 */
const API = "api";

// ---- schema vocabulary (the only fixed convention) -------------------------
const STRUCTURAL = new Set(["fields", "sections"]);        // containers, not output keys
// Keys of a schema that describe the add-on rather than configure it: they carry no fields, so rendering them as
// form groups left a heading with nothing under it. The dialog shows the layers as badges instead.
const SCHEMA_METADATA = new Set(["capabilities"]);
const META_SCALAR = new Set(["schema_version", "addon", "section",
  "component", "description", "repeatable", "key_label", "name", "type",
  "required", "default"]);

const isField = (o) => o && typeof o === "object" && !Array.isArray(o) &&
  typeof o.name === "string" && typeof o.type === "string";

// ---- state -----------------------------------------------------------------
// commonDefaults: name -> live value typed into a `common.*` field on the base
// topology form. setup_lab.py resolves a per-node field to the node's own
// value if set, else falls back to `common`'s value, else the schema default
// — so once a common field has a value, every other rendered field sharing
// that name (node/kcluster instances, present and future) should show it as
// their *effective* default instead of the schema's hardcoded one. Reset on
// every fresh schema load (selectBase/selectComponent).
const state = {
  components: [], facets: [], lab: {}, commonDefaults: {}, credTypes: {},
  // block model behind the canvas (see compileLab); state.lab is compiled from it
  // extra: top-level lab keys the canvas does not model, kept as they are
  model: { common: {}, items: [], addonCfg: {}, extra: {}, seq: 0 },
  sel: "common", editing: null, base: null, schemaCache: {},
  textError: "",   // why the lab.json text does not parse, "" when it does
  previewAddr: {},   // {vm: ip} the run would allocate for a VM with no address (api "addresses")
};

// ---- draft persistence (a page refresh must not lose in-progress work) -----
// labbuilder.draft: the live model, re-saved after every renderCanvas() (so after every
// drag/drop, editor apply, remove, or lab.json text edit — see the "persistDraft()" call at
// the end of renderCanvas()). Restored automatically on load. labbuilder.lastDraft: a single
// backup slot, written by "Start fresh" right before it clears the canvas, so "Restore" can
// undo that one step. Browser-local only: never read back by the server, never shared between
// browsers/devices — same per-viewer-convenience role as labbuilder.requiredOnly below.
const DRAFT_KEY = "labbuilder.draft";
const LAST_DRAFT_KEY = "labbuilder.lastDraft";
const EMPTY_MODEL = { common: {}, items: [], addonCfg: {}, extra: {}, seq: 0 };

function isModelEmpty(m) {
  return !m.items.length && !Object.keys(m.common).length && !Object.keys(m.extra).length;
}
function readDraft(key) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : null;
  } catch (e) { return null; }
}
function persistDraft(model = state.model) {
  try {
    if (isModelEmpty(model)) { localStorage.removeItem(DRAFT_KEY); return; }
    localStorage.setItem(DRAFT_KEY, JSON.stringify({ model }));
  } catch (e) { /* storage unavailable/full: the draft just won't survive a refresh */ }
}
function updateRestoreAvailability() {
  const btn = $("#restoreBtn");
  if (btn) btn.disabled = !readDraft(LAST_DRAFT_KEY);
}
// Clears the canvas, keeping the just-cleared draft in the one-slot backup so Restore can
// bring it back. loadLab({}) is the same reset path "Open a file"/an example takes.
function startFresh() {
  if (!isModelEmpty(state.model) &&
      !window.confirm("Start a fresh lab? The current one will be cleared — Restore brings it back.")) return;
  try {
    const current = localStorage.getItem(DRAFT_KEY);
    if (current) localStorage.setItem(LAST_DRAFT_KEY, current);
  } catch (e) { /* ignore */ }
  loadLab({});
  $("#labName").value = "lab";
  updateRestoreAvailability();
  toast("Started a fresh lab");
}
// Undoes the last "Start fresh" (or brings back whatever was last cleared).
function restoreDraft() {
  const saved = readDraft(LAST_DRAFT_KEY);
  if (!saved || !saved.model) { toastError("Nothing to restore"); return; }
  if (!isModelEmpty(state.model) &&
      !window.confirm("Restore the previous lab? The current one will be replaced.")) return;
  state.model = Object.assign({}, EMPTY_MODEL, saved.model);
  state.sel = "common";
  state.textError = "";
  renderCanvas();
  refreshLab();
  preloadMissingSchemas();
  toast("Restored");
}

// ---- tiny DOM helpers ------------------------------------------------------
const $ = (s, r = document) => r.querySelector(s);
function el(tag, cls, txt) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (txt != null) e.textContent = txt;
  return e;
}
/* A message at the bottom of the window. `kind` "error" makes it an error: red, announced to a screen reader, and
   held long enough to read a sentence rather than the 2.6 s a confirmation gets. toastError() is the short way. */
function toast(msg, kind) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (kind === "error" ? " toast-error" : "");
  t.setAttribute("role", kind === "error" ? "alert" : "status");
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), kind === "error" ? 9000 : 2600);
}

function toastError(msg) {
  toast(msg, "error");
}

// ---- API -------------------------------------------------------------------
async function apiGet(action, params = {}) {
  const q = new URLSearchParams({ action, ...params });
  const r = await fetch(`${API}?${q}`);
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
async function apiPost(action, payload) {
  const r = await fetch(`${API}?action=${action}`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

// The login endpoint: saved labs, Save to server, credentials, Create lab. The
// browser asks for the login (HTTP Basic) on the first call. GET without payload.
const ADMIN_API = "admin";
async function adminCall(action, payload, params = {}) {
  const q = new URLSearchParams({ action, ...params });
  const opts = payload === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  };
  const r = await fetch(`${ADMIN_API}?${q}`, opts);
  let j = {};
  try { j = await r.json(); } catch (e) { /* not JSON: an error page */ }
  if (r.status === 401) throw new Error("log in to use this");
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

// Why the server actions (login endpoint) cannot be used here, or "" when they can.
const HTTPS_ONLY = "You must connect via HTTPS to use this UI";
function serverLock() {
  if (window.LAB_STATIC) return "Available on the lab-builder of your automation node";
  if (location.protocol !== "https:") return HTTPS_ONLY;
  if (state.auth && !state.auth.login_configured) return "Set up access first: run lab-builder-passwd <user> on the automation node, or configure single sign-on and list the identity in /etc/lab-builder/authorized";
  return "";
}

// ---- catalogue (palette) ----------------------------------------------------
async function loadComponents() {
  const data = await apiGet("components");
  state.components = data.components.filter((c) => (c.kind || "addon") === "addon");
  state.facets = data.facets || [];
  $("#countNum").textContent = state.components.length;
  $("#srcNote").textContent = `read from ${data.scripts_dir}`;
  renderFacetFilter();
  renderPalette($("#filter").value || "");
}

// The filter beside the text box. Each option is a fact read off the add-ons' own capabilities — how it
// installs, what it needs of a cluster, what it supplies, whether it can be checked — which webui/lib/discovery.py
// derives, so nothing has to be kept in step by hand. It is narrowed to the facets this installation's own
// add-ons actually carry, so it never offers one that would show nothing, and a selection survives a reload of the
// catalogue when it is still on offer.
function renderFacetFilter() {
  const sel = $("#facetFilter");
  if (!sel) return;
  const keep = state.facets || [];
  const chosen = sel.value;
  sel.innerHTML = "";
  const all = el("option", "", "Everything");
  all.value = "";
  sel.appendChild(all);
  let group = null;
  keep.forEach((x) => {
    if (!group || group.label !== x.group) {
      group = el("optgroup");
      group.label = x.group;
      sel.appendChild(group);
    }
    const o = el("option", "", x.title);
    o.value = x.name;
    group.appendChild(o);
  });
  sel.value = keep.some((x) => x.name === chosen) ? chosen : "";
}

// The facet selected in that dropdown, "" for everything.
function selectedFacet() {
  const sel = $("#facetFilter");
  return (sel && sel.value) || "";
}

// What a palette entry creates when it is dropped on the lab. Add-ons are
// discovered at run time (state.components); "__pxe" is the one base-schema
// section that is optional and flat, so it behaves like an add-on cube.
const PXE_SPEC = { type: "addon", comp: "__pxe", title: "pxe" };
let drag = null;   // current drag payload: {from:"palette", spec} | {from:"item", id}

function paletteCube(spec, label, letter, tip) {
  const d = el("div", "pal-cube");
  d.tabIndex = 0; d.draggable = true; d.title = tip + " — drag into the lab, or click to add";
  d.appendChild(makeCube(spec.type, 44, letter));
  d.appendChild(el("span", "pal-label", label));
  d.addEventListener("dragstart", (e) => { drag = { from: "palette", spec }; e.dataTransfer.effectAllowed = "copy"; try { e.dataTransfer.setData("text/plain", label); } catch (x) { /* ignore */ } });
  d.addEventListener("dragend", () => { drag = null; clearOver(); });
  d.addEventListener("click", () => addFromPalette(spec));
  d.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); addFromPalette(spec); } });
  return d;
}

function paletteRow(spec, title, desc, meta, layers, tip, note) {
  const li = el("li", "pal-row");
  li.tabIndex = 0; li.draggable = true; li.title = tip + ", or click to add";
  const flat = el("span", "flat");
  for (let j = 0; j < 9; j++) { const t = el("span"); t.style.background = CUBE_PAL.addon[CUBE_PAT[j]]; flat.appendChild(t); }
  li.appendChild(flat);
  const txt = el("div", "pal-txt");
  const head = el("div", "ci-title", title);
  if (note) {
    const b = el("span", "status-badge", "under construction");
    b.title = note; b.tabIndex = 0; b.setAttribute("aria-label", "Under construction: " + note);
    b.addEventListener("click", (e) => e.stopPropagation());
    head.appendChild(b);
  }
  txt.appendChild(head);
  if (desc) txt.appendChild(el("div", "ci-desc", desc));
  if (meta) txt.appendChild(el("div", "ci-meta", meta));
  if (layers && layers.length) {
    const l = el("div", "ci-layers");
    layers.forEach((x) => l.appendChild(el("span", "layer-badge layer-" + x, x)));
    txt.appendChild(l);
  }
  li.appendChild(txt);
  li.addEventListener("dragstart", (e) => { drag = { from: "palette", spec }; e.dataTransfer.effectAllowed = "copy"; try { e.dataTransfer.setData("text/plain", title); } catch (x) { /* ignore */ } });
  li.addEventListener("dragend", () => { drag = null; clearOver(); });
  li.addEventListener("click", () => addFromPalette(spec));
  li.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); addFromPalette(spec); } });
  return li;
}

// Add-on palette sections, by where an add-on can be dropped (its layers:
// "kubernetes" = on a Kubernetes cluster, "standalone-container"/"os-native" =
// on a VM). `layer` is the badge a section's title already states, so its rows
// do not repeat it.
const ADDON_SECTIONS = [
  { key: "cluster", title: "Kubernetes cluster add-ons", hint: "Drop on a Kubernetes cluster", layer: "kubernetes" },
  { key: "host", title: "VM add-ons", hint: "Drop on a VM" },
  { key: "both", title: "Kubernetes cluster or VM add-ons", hint: "Drop on a Kubernetes cluster or a VM" },
];

// Where an add-on with these layers can be attached: "cluster", "host" or "both".
function addonSection(layers) {
  const onCluster = layers.includes("kubernetes");
  const onHost = layers.some((l) => l !== "kubernetes");
  return onCluster && onHost ? "both" : onHost ? "host" : "cluster";
}

// The layers a row in palette section `key` shows: all but the one its title states.
function shownLayers(layers, key) {
  const s = ADDON_SECTIONS.find((x) => x.key === key);
  return (layers || []).filter((l) => !s || l !== s.layer);
}

function paletteSection(title, hint, rows) {
  const g = el("div", "pal-group");
  g.appendChild(el("h3", "pal-title", title));
  g.appendChild(el("p", "pal-hint", hint));
  const ul = el("ul", "component-list");
  rows.forEach((r) => ul.appendChild(r));
  g.appendChild(ul);
  return g;
}

function renderPalette(filter) {
  const root = $("#palette");
  root.innerHTML = "";
  const f = (filter || "").toLowerCase();
  const facet = selectedFacet();
  if (!f && !facet) {
    const g = el("div", "pal-group");
    g.appendChild(el("h3", "pal-title", "Lab"));
    const grid = el("div", "pal-grid");
    grid.appendChild(paletteCube({ type: "node" }, "VM", "V", "A virtual machine (or an existing host)"));
    grid.appendChild(paletteCube({ type: "cluster" }, "Kubernetes cluster", "K", "A Kubernetes cluster (RKE2 or K3s)"));
    g.appendChild(grid);
    root.appendChild(g);
  }
  const matches = state.components
    .filter((c) => !f || c.title.toLowerCase().includes(f) || (c.description || "").toLowerCase().includes(f))
    .filter((c) => !facet || (c.facets || []).includes(facet));
  ADDON_SECTIONS.forEach((s) => {
    const rows = matches
      .filter((c) => addonSection(c.layers || []) === s.key)
      .map((c) => paletteRow({ type: "addon", comp: c.name, title: c.title }, c.title,
        c.description, `${c.field_count} option${c.field_count === 1 ? "" : "s"}`, shownLayers(c.layers, s.key), s.hint,
        c.status === "under-construction" ? (c.status_note || "Under construction: may not work") : ""));
    if (rows.length) root.appendChild(paletteSection(s.title, s.hint, rows));
  });
  // pxe is the one base-schema section in this palette, and it is itself a lab-wide service, so a facet narrows
  // it away unless that is the facet asked for.
  const pxe = (!f || "pxe tftp dhcp boot service".includes(f)) && !facet;
  if (pxe) {
    root.appendChild(paletteSection("Infrastructure", "Lab-wide services on the automation node",
      [paletteRow(PXE_SPEC, "pxe", "TFTP / PXE-boot / DHCP service on the automation node", "", [],
        "Drop on Common settings")]));
  }
  if ((f || facet) && !matches.length && !pxe) {
    const named = $("#facetFilter") && $("#facetFilter").selectedOptions[0];
    const where = facet ? ` under “${named ? named.textContent : facet}”` : "";
    root.appendChild(el("p", "pal-hint", f ? `No add-on matches “${filter}”${where}.`
      : `No add-on${where}.`));
  }
}

// ---- the step-by-step builder (Simplify) ------------------------------------
// Four questions and the server works the rest out: webui/lib/wizard.py holds the questions and builds the
// definition, so what is here is the form and nothing else. Every answer is sent back for the next step, because
// a later question can depend on an earlier one (choosing SUSE Virtualization narrows the backends and drops the
// add-on question), and the finished definition goes onto the canvas through loadLab() — the same path an
// example or an opened file takes, so Validate, Save and Create lab all work on it unchanged.
const wiz = { open: false, workflows: [], workflow: "", steps: [], answers: {}, index: 0, config: null };

// Simplify asks for nothing: its three actions are served by the public API (webui/lib/api.py's _wizard), so the
// browser never puts up a login dialog here. When a login already exists, the same actions are read through the
// admin endpoint instead, where the server adds the credential store's cloud accounts to the "where" question.
async function wizardCall(action, payload, params = {}) {
  const q = new URLSearchParams({ action, ...params });
  const base = state.auth && state.auth.user ? ADMIN_API : API;
  const opts = payload === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  };
  const r = await fetch(`${base}?${q}`, opts);
  let j = {};
  try { j = await r.json(); } catch (e) { /* not JSON: an error page */ }
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

async function openWizard() {
  // The workflows are read before anything is shown: a panel that opened on a failed read would stand there
  // empty, as if Simplify had nothing to offer.
  let workflows;
  try {
    workflows = (await wizardCall("wizard")).workflows || [];
  } catch (e) {
    toastError(e.message);
    return;
  }
  wiz.open = true;
  wiz.workflows = workflows;
  wiz.workflow = "";
  wiz.answers = {};
  wiz.index = 0;
  wiz.config = null;
  renderWizard();
  showDialog("#wizardPanel");
}

function closeWizard() {
  wiz.open = false;
  closeDialog("#wizardPanel");
}

function wizardButtons({ back = false, next = false, open = false, create = false, keep = false }) {
  $("#wizardBack").hidden = !back;
  $("#wizardNext").hidden = !next;
  $("#wizardOpen").hidden = !open;
  $("#wizardCreate").hidden = !create;
  // Save to server needs a login; downloading the file never does.
  $("#wizardDownload").hidden = !keep;
  $("#wizardSave").hidden = !keep;
  $("#wizardSave").disabled = Boolean(serverLock());
  $("#wizardSave").title = serverLock() || "Save this lab on the automation node";
}

function renderWizard() {
  const body = $("#wizardBody");
  body.innerHTML = "";
  wizardSay("");
  if (!wiz.workflow) {
    renderWizardStrip(false);
    renderWizardSoFar(false);
    return renderWizardWorkflows(body);
  }
  if (wiz.index >= wiz.steps.length) {
    // The final screen is itself a summary of the built lab, so the running one beside it would say the same
    // thing twice; it steps aside and lets that have the width.
    renderWizardStrip(true);
    renderWizardSoFar(false);
    return renderWizardSummary(body);
  }
  renderWizardStrip(true);
  renderWizardSoFar(true);
  return renderWizardStep(body, wiz.steps[wiz.index]);
}

/* The steps across the top of the dialog: one per question, ticked once answered, the current one marked. A step
 * already answered can be clicked to go back to it; one not yet reached cannot, because the questions that
 * follow depend on the answers before them. Names only, never answers: those are in "Your lab so far". */
function renderWizardStrip(show) {
  const strip = $("#wizardSteps");
  if (!strip) return;
  strip.hidden = !show;
  strip.innerHTML = "";
  if (!show) return;
  (wiz.steps || []).forEach((step, i) => {
    const done = i < wiz.index;
    const chip = el("button", "wizard-step" + (done ? " done can-go" : i === wiz.index ? " now" : ""));
    chip.type = "button";
    chip.appendChild(el("span", "tick", done ? "✓" : String(i + 1)));
    chip.appendChild(document.createTextNode(step.title || step.name));
    if (done) chip.addEventListener("click", () => wizardGoToStep(i));
    else chip.disabled = i !== wiz.index;
    strip.appendChild(chip);
  });
}

/* The readable form of an answer: a choice's own option label rather than the value stored, a multi-choice's
 * labels joined, and a count or a name as typed. "" when the question has not been answered. */
function wizardAnswerLabel(step) {
  const value = wiz.answers[step.name];
  if (value === undefined || value === null || value === "") return "";
  const labelOf = (v) => {
    const option = (step.options || []).find((o) => String(o.value) === String(v));
    return option ? option.label : String(v);
  };
  if (Array.isArray(value)) return value.length ? value.map(labelOf).join(", ") : "";
  return labelOf(value);
}

/* What the lab is becoming, beside the question: every step with its answer, and the ones still to come named as
 * such, so the shape of the result is visible before it is committed to. */
function renderWizardSoFar(show) {
  const box = $("#wizardSoFar");
  if (!box) return;
  box.hidden = !show;
  box.innerHTML = "";
  if (!show) return;
  box.appendChild(el("h4", "", "Your lab so far"));
  const list = el("ul");
  (wiz.steps || []).forEach((step, i) => {
    const row = el("li");
    row.appendChild(el("span", "k", step.title || step.name));
    const answer = wizardAnswerLabel(step);
    const pending = i === wiz.index ? "this question" : "not yet";
    row.appendChild(el("span", "v" + (answer ? "" : " pending"), answer || pending));
    list.appendChild(row);
  });
  box.appendChild(list);
  if (!(wiz.steps || []).length) {
    box.appendChild(el("p", "wizard-help", "Nothing answered yet."));
  }
  const totals = wizardTotalsText(wiz.totals);
  if (totals) box.appendChild(el("p", "wizard-totals", totals));
}

/* What the lab adds up to, from the server's totals of the answers so far ({vms, vcpu, ram_mib, disk_gib}), or "". */
function wizardTotalsText(totals) {
  if (!totals || !totals.vms) return "";
  const ram = Math.round((totals.ram_mib / 1024) * 10) / 10;
  return `${totals.vms} VM${totals.vms === 1 ? "" : "s"} · ${totals.vcpu} vCPU · ${ram} GiB RAM · ${totals.disk_gib} GiB disk`;
}

/* Go back to a question already answered. Forward is Next's job: an answer can change which questions follow, so
 * they are read again rather than skipped over. */
async function wizardGoToStep(index) {
  if (index >= wiz.index) return;
  wiz.index = index;
  await loadWizardSteps();
  renderWizard();
}

function renderWizardWorkflows(body) {
  $("#wizardWhere").textContent = "";
  wizardButtons({});
  body.appendChild(el("p", "wizard-q", "What kind of lab?"));
  body.appendChild(el("p", "wizard-help",
    "Each one asks a few questions. Nothing is created until you say so."));
  const list = el("div", "wizard-choice");
  (wiz.workflows || []).forEach((workflow) => {
    const label = el("label");
    const button = el("input");
    button.type = "radio";
    button.name = "wizard-workflow";
    button.addEventListener("change", () => startWizardWorkflow(workflow.name));
    label.appendChild(button);
    const text = el("span");
    text.appendChild(el("strong", "", workflow.title));
    text.appendChild(el("span", "opt-help", workflow.description));
    label.appendChild(text);
    list.appendChild(label);
  });
  body.appendChild(list);
  if (!(wiz.workflows || []).length) {
    body.appendChild(el("p", "wizard-help", "This installation offered no workflows."));
  }
}

async function startWizardWorkflow(name) {
  wiz.workflow = name;
  wiz.answers = {};
  wiz.index = 0;
  wiz.steps = [];
  wiz.totals = null;
  if (!(await loadWizardSteps())) wiz.workflow = "";
  renderWizard();
}

// Re-read on every answer: the server decides which questions follow from what has been answered so far.
// Returns false when the read failed, which leaves wiz.steps as it was so the caller can stay where it is
// rather than walk on into a summary of nothing.
async function loadWizardSteps() {
  try {
    const data = await wizardCall("wizard-steps", undefined, { name: wiz.workflow, answers: JSON.stringify(wiz.answers) });
    wiz.steps = data.steps || [];
    wiz.prerequisites = data.prerequisites || [];
    wiz.totals = data.totals || null;
    return true;
  } catch (e) {
    toastError(e.message);
    return false;
  }
}

function renderWizardStep(body, step) {
  $("#wizardWhere").textContent = `Step ${wiz.index + 1} of ${wiz.steps.length}`;
  wizardButtons({ back: true, next: true });
  (wiz.prerequisites || []).forEach((p) => {
    const warn = el("div", "wizard-blocked");
    warn.appendChild(el("strong", "", "This needs " + p.what + "."));
    warn.appendChild(el("div", "opt-help", p.why + " " + p.fix));
    if (p.credential) {
      // A new tab, so the answers given here are still here once the credential is added.
      const link = el("a", "", "Open Credentials in a new tab");
      link.href = "?credentials=" + encodeURIComponent(p.credential);
      link.target = "_blank";
      link.rel = "noopener";
      warn.appendChild(link);
    }
    body.appendChild(warn);
  });
  body.appendChild(el("p", "wizard-q", step.title));
  if (step.help) body.appendChild(el("p", "wizard-help", step.help));
  const value = wiz.answers[step.name] !== undefined ? wiz.answers[step.name] : step.default;

  if (step.kind === "choice" || step.kind === "multi") {
    const list = el("div", "wizard-choice");
    (step.options || []).forEach((option) => {
      const label = el("label");
      const input = el("input");
      input.type = step.kind === "multi" ? "checkbox" : "radio";
      input.name = "wizard-" + step.name;
      input.value = option.value;
      input.checked = step.kind === "multi"
        ? (value || []).indexOf(option.value) !== -1
        : String(value) === String(option.value);
      input.addEventListener("change", () => {
        if (step.kind === "multi") {
          const chosen = Array.from(list.querySelectorAll("input")).filter((i) => i.checked).map((i) => i.value);
          wiz.answers[step.name] = chosen;
        } else {
          wiz.answers[step.name] = option.value;
        }
      });
      label.appendChild(input);
      const text = el("span");
      text.appendChild(el("strong", "", option.label));
      if (option.help) text.appendChild(el("span", "opt-help", option.help));
      label.appendChild(text);
      list.appendChild(label);
    });
    body.appendChild(list);
    if (!(step.options || []).length) {
      body.appendChild(el("p", "wizard-help", "Nothing to choose from on this installation."));
    }
    if (step.kind === "multi" && wiz.answers[step.name] === undefined) wiz.answers[step.name] = value || [];
    if (step.kind === "choice" && wiz.answers[step.name] === undefined) wiz.answers[step.name] = value;
    return;
  }

  const input = el("input");
  input.type = step.kind === "count" ? "number" : "text";
  if (step.kind === "count") {
    input.min = step.min;
    input.max = step.max;
  }
  input.value = value === undefined || value === null ? "" : value;
  wiz.answers[step.name] = input.value;
  input.addEventListener("input", () => { wiz.answers[step.name] = input.value; });
  body.appendChild(input);
}

async function wizardStepBack() {
  if (wiz.index === 0) {
    wiz.workflow = "";
    renderWizard();
    return;
  }
  wiz.index -= 1;
  await loadWizardSteps();
  renderWizard();
}

async function wizardStepNext() {
  wiz.index += 1;
  // The answer just given may change what follows, so the steps are read again before the next one is shown.
  if (!(await loadWizardSteps())) {
    wiz.index -= 1;
  } else if (wiz.index >= wiz.steps.length) {
    await buildWizardLab();
  }
  renderWizard();
}

async function buildWizardLab() {
  try {
    const data = await wizardCall("wizard-build", { workflow: wiz.workflow, answers: wiz.answers });
    wiz.config = data.config || null;
  } catch (e) {
    wiz.config = null;
    toastError(e.message);
  }
}

function renderWizardSummary(body) {
  $("#wizardWhere").textContent = "Ready";
  wizardButtons({ back: true, open: !!wiz.config, create: !!wiz.config, keep: !!wiz.config });
  if (!wiz.config) {
    body.appendChild(el("p", "wizard-help", "The server could not build this lab. Go back and change an answer."));
    return;
  }
  const nodes = Object.keys(wiz.config.nodes || {});
  const common = wiz.config.common || {};
  body.appendChild(el("p", "wizard-q", "This is what it will build"));
  const list = el("dl", "wizard-summary");
  const rows = [
    ["Nodes", nodes.length ? nodes.join(", ") : "none"],
    ["Zone", common.mydomain || "—"],
    ["Where", common.cloud_account ? "cloud account " + common.cloud_account : (common.backend || "libvirt")],
    ["Each node", `${common.VM_CPU} vCPU · ${common.VM_MEM} MiB · ${common.VM_DSK} GiB, and more where a node needs it`],
    ["Addresses", common.mygw ? "allocated from " + common.mygw + "/" + common.mymask : "assigned by the provider"],
  ];
  Object.keys(wiz.config.kclusters || {}).forEach((name) => {
    const clu = wiz.config.kclusters[name];
    rows.push(["Cluster " + name, clu.clu_type + (clu.addons && clu.addons.length ? " with " + clu.addons.join(", ") : "")]);
    // A password the builder generated is shown here, once: it is in the lab file, and nowhere else says it.
    if (clu.harvester_password) rows.push(["Harvester password", "user rancher, password " + clu.harvester_password]);
  });
  rows.forEach(([key, text]) => {
    list.appendChild(el("dt", "", key));
    list.appendChild(el("dd", "", text));
  });
  body.appendChild(list);
}

// What the lab is called: the name answered in the first question.
function wizardLabName() {
  return (wiz.answers.name || "lab").toString();
}

function wizardToCanvas() {
  if (!wiz.config) return;
  const name = wizardLabName();
  $("#labName").value = name;
  loadLab(wiz.config);
  closeWizard();
  toast("On the canvas: every field can be changed before you create it");
}

// Why the step builder's lab cannot be created from here, or "": the canvas's Create lab rules (serverLock(), the
// lab's own errors), checked before the step builder closes so a refusal is said where the reader is.
function wizardCreateBlocker() {
  const lock = serverLock();
  if (lock) return lock;
  const errors = lintLab(decompileLab(wiz.config)).errors;
  return errors.length ? "Open it in the canvas and fix this first: " + errors.join(" ") : "";
}

// Shows `text` under the step builder's question, or hides the line when it is "".
function wizardSay(text) {
  const msg = $("#wizardMsg");
  if (!msg) return;
  msg.textContent = text;
  msg.hidden = !text;
}

async function wizardCreate() {
  if (!wiz.config) return;
  wizardSay("");
  const why = wizardCreateBlocker();
  if (why) { wizardSay(why); return; }
  // No login yet: an admin call is what makes the browser ask for one, and Create lab only goes on once it is given.
  if (!(state.auth && state.auth.user)) {
    try {
      await adminCall("jobs");
    } catch (e) {
      wizardSay("Creating a lab needs a login: " + e.message);
      return;
    }
  }
  // Onto the canvas and through its Validate, whose report stays there when the lab is refused; then the canvas's
  // own Create lab, which saves the definition, asks for the passphrase it needs and follows the job: one path,
  // whichever way the lab was written.
  wizardToCanvas();
  await createLab();
}

// ---- hypervisor status panel (read-only) ------------------------------------
// Populated from the "status" action, which just reads a cached JSON
// snapshot (webui/lib/discovery.py's status()) — the CGI never queries the
// hypervisor itself. Any secret-shaped config value already arrives masked
// as a fixed "********" from the server; this renders whatever it's given
// verbatim, it never tries to unmask or judge anything.
async function loadStatus() {
  const body = $("#statusBody");
  body.innerHTML = "";
  try {
    const s = await apiGet("status");
    if (!s.available) {
      body.appendChild(el("p", "muted",
        "No hypervisor status snapshot yet — refresh_hypervisor_status.py hasn't run yet, or lab_creation.cfg isn't reachable."));
      $("#statusFreshness").textContent = "";
      return;
    }
    $("#statusFreshness").textContent = s.generated_at ? `as of ${s.generated_at}` : "";

    const hosts = s.hosts || [];
    if (hosts.length) {
      const hostsBox = el("div", "status-hosts");
      hosts.forEach((h) => {
        const card = el("div", h.error ? "host-card host-error" : "host-card");
        card.appendChild(el("div", "host-name", h.host));
        if (h.error) {
          card.appendChild(el("div", "host-error-msg", h.error));
        } else {
          card.appendChild(el("div", null, `${h.free_cpu} vCPU free`));
          card.appendChild(el("div", null, `${h.free_mem_mb} MiB RAM free`));
          card.appendChild(el("div", null, `${h.free_disk_mb} MiB disk free`));
        }
        hostsBox.appendChild(card);
      });
      body.appendChild(hostsBox);
    }

    const cfgBox = el("div", "status-config");
    const chip = (k, v) => {
      const c = el("span", "status-chip");
      c.appendChild(el("span", "k", k + ": "));
      c.appendChild(el("span", "v", String(v)));
      return c;
    };
    Object.entries(s.config || {}).forEach(([k, v]) => cfgBox.appendChild(chip(k, v)));
    cfgBox.appendChild(chip("images", (s.images || []).length));
    body.appendChild(cfgBox);

    if (s.error) body.appendChild(el("p", "host-error-msg", s.error));
  } catch (e) {
    body.appendChild(el("p", "muted", "Could not load hypervisor status: " + e.message));
  }
}

// ---- cubes -------------------------------------------------------------------
// Every block is a 3D cube with nine tiles per face, like the logo. The colour
// family says what it is: navy VM, coral cluster, teal add-on, sand common.
const CUBE_PAL = {
  node: ["#1f2f4a", "#12a99d", "#d9c7a3"],
  cluster: ["#e2725b", "#1f2f4a", "#d9c7a3"],
  addon: ["#12a99d", "#1f2f4a", "#d9c7a3"],
  common: ["#d9c7a3", "#12a99d", "#e2725b"],
};
const CUBE_PAT = [0, 1, 0, 2, 0, 1, 0, 2, 0];
const CUBE_FACES = [
  ["rotateY(0deg)", 1], ["rotateY(90deg)", 0.86], ["rotateX(90deg)", 1.1],
  ["rotateY(180deg)", 0.9], ["rotateY(-90deg)", 0.78], ["rotateX(-90deg)", 0.8],
];
function makeCube(kind, size, letter) {
  const pal = CUBE_PAL[kind] || CUBE_PAL.node;
  const wrap = el("span", "cube");
  wrap.style.setProperty("--s", size + "px");
  wrap.setAttribute("aria-hidden", "true");
  const box = el("span", "cube-box");
  CUBE_FACES.forEach((fc, fi) => {
    const face = el("span", "cube-face");
    face.style.transform = fc[0] + " translateZ(calc(var(--s) / 2))";
    face.style.filter = "brightness(" + fc[1] + ")";
    for (let j = 0; j < 9; j++) {
      const t = el("span", "cube-tile");
      t.style.background = pal[CUBE_PAT[(j + fi * 2) % 9]];
      if (fi === 0 && j === 4 && letter) t.textContent = letter;
      face.appendChild(t);
    }
    box.appendChild(face);
  });
  wrap.appendChild(box);
  return wrap;
}

// ---- lab model: blocks -> lab.json ---------------------------------------------
// The canvas edits state.model; state.lab (what Validate/Download/Save/the JSON
// tab/the diagram all read) is always compileLab(state.model). Nothing about
// the saved format changes — only how it is assembled.
//   model.common   : {field: value}                       -> lab.common
//   model.items    : {id,type:"node"|"cluster"|"addon",…}  -> lab.nodes / lab.kclusters / add-on sections
//   model.addonCfg : {section: {field: value}}             -> one shared section per add-on
const HIDDEN_NODE_FIELDS = new Set(["kcluster", "addons"]);   // set by dropping, not typing
const HIDDEN_CLUSTER_FIELDS = new Set(["addons"]);

/* The fields of `fields` that apply to an instance configured as `cfg`: a
   field's "show_if" names another field it depends on, and it applies only
   while that field has a value. The Kubernetes node fields
   (KUBERNETES_NODE_TYPE, harvester_role) depend on
   "kcluster", so a VM in no Kubernetes cluster does not offer them. */
function shownFields(fields, cfg) {
  const set = (k) => { const v = (cfg || {})[k]; return v !== undefined && v !== null && v !== ""; };
  return (fields || []).filter((f) => !f.show_if || set(f.show_if));
}

/* An instance's own fields plus the keys the canvas sets for it rather than
   the form: a VM's "kcluster" is the name of the Kubernetes cluster block it
   sits in. */
function structuralCfg(item) {
  const cfg = Object.assign({}, item.cfg);
  if (item.type === "node" && item.parent) {
    const c = state.model.items.find((i) => i.id === item.parent);
    if (c && c.name) cfg.kcluster = c.name;
  }
  return cfg;
}

function cleanObj(o) {
  const r = {};
  Object.keys(o || {}).forEach((k) => {
    const v = o[k];
    if (v === undefined || v === null || v === "" || (Array.isArray(v) && !v.length)) return;
    r[k] = v;
  });
  return r;
}

/* The lab a model describes. A VM with no myip or mymac written in is simply left without one: the run allocates
   both, deterministically, from the network the lab already describes (libs/ipalloc.py, backends.py), so a
   definition with no addresses is portable between sites. */
function compileLab(model) {
  const lab = {};
  const common = cleanObj(model.common);
  if (Object.keys(common).length) lab.common = common;
  const byId = {};
  model.items.forEach((i) => { byId[i.id] = i; });
  // addons[] of item `id`: "<addon>", or {"<addon>": {...}} with that item's own overrides.
  const attached = (id) => {
    const names = [], entries = [];
    model.items.forEach((a) => {
      if (a.type !== "addon" || a.parent !== id || !a.section || names.includes(a.section)) return;
      names.push(a.section);
      entries.push(a.override && Object.keys(a.override).length ? { [a.section]: a.override } : a.section);
    });
    return entries;
  };
  const nodes = {}, clusters = {};
  model.items.forEach((i) => {
    if (i.type === "node" && i.name) {
      const o = cleanObj(i.cfg);
      const c = i.parent && byId[i.parent];
      if (c && c.name) o.kcluster = c.name;
      const ad = attached(i.id);
      if (ad.length) o.addons = ad;
      nodes[i.name] = o;
    } else if (i.type === "cluster" && i.name) {
      const o = cleanObj(i.cfg);
      const ad = attached(i.id);
      if (ad.length) o.addons = ad;
      clusters[i.name] = o;
    }
  });
  if (Object.keys(nodes).length) lab.nodes = nodes;
  if (Object.keys(clusters).length) lab.kclusters = clusters;
  model.items.forEach((a) => {
    if (a.type !== "addon" || !a.section) return;
    const frag = model.addonCfg[a.section] || {};
    if (a.flat === false) Object.assign(lab, frag); else lab[a.section] = frag;
  });
  const versions = schemaVersions(model);
  if (Object.keys(versions).length) lab.schema_versions = versions;
  Object.keys(model.extra || {}).forEach((k) => { if (!(k in lab)) lab[k] = model.extra[k]; });
  return lab;
}

// schema_versions of model `model`'s lab: the schema version of the lab definition and of each add-on section it uses
// (libs/migrations.py). The versions a loaded lab recorded win, so setup_lab.py still asks for its migration.
function schemaVersions(model) {
  const versions = {};
  if (state.base && state.base.schema_version) versions.lab = state.base.schema_version;
  model.items.forEach((a) => {
    const sc = a.type === "addon" && a.section && a.comp && state.schemaCache[a.comp];
    if (sc && sc.schema_version) versions["addon:" + a.section] = sc.schema_version;
  });
  return Object.assign(versions, model.recordedVersions || {});
}

// The add-on component that owns top-level lab section `section`, or undefined.
function componentFor(section) {
  if (section === "pxe") return PXE_SPEC.comp;
  const c = state.components.find((x) => x.title === section) || state.components.find((x) => x.name === section);
  return c && c.name;
}

// The block model for lab definition `lab` (the inverse of compileLab): VMs
// join the Kubernetes cluster their kcluster names, each addons[] entry
// becomes an add-on block (keeping per-VM overrides), add-on sections no VM or
// Kubernetes cluster lists go under Common settings, other keys stay in extra.
function decompileLab(lab) {
  const m = { common: Object.assign({}, lab.common || {}), items: [], addonCfg: {}, extra: {}, seq: 0 };
  const nextId = (type) => type[0] + (++m.seq);
  const addonItem = (entry, parent) => {
    const sec = typeof entry === "string" ? entry : Object.keys(entry || {})[0];
    if (!sec) return;
    const it = { id: nextId("addon"), type: "addon", comp: componentFor(sec), section: sec, flat: true, parent };
    if (typeof entry === "object" && entry[sec] && Object.keys(entry[sec]).length) it.override = entry[sec];
    m.items.push(it);
  };
  Object.keys(lab.kclusters || {}).forEach((name) => {
    const cfg = Object.assign({}, lab.kclusters[name] || {});
    const addons = cfg.addons || [];
    delete cfg.addons;
    const c = { id: nextId("cluster"), type: "cluster", name, cfg, parent: null };
    m.items.push(c);
    addons.forEach((a) => addonItem(a, c.id));
  });
  Object.keys(lab.nodes || {}).forEach((name) => {
    const cfg = Object.assign({}, lab.nodes[name] || {});
    const addons = cfg.addons || [];
    delete cfg.addons;
    const c = m.items.find((i) => i.type === "cluster" && i.name === cfg.kcluster);
    if (c) delete cfg.kcluster;
    const n = { id: nextId("node"), type: "node", name, cfg, parent: c ? c.id : null };
    m.items.push(n);
    addons.forEach((a) => addonItem(a, n.id));
  });
  m.recordedVersions = recordedVersions(lab, m);
  Object.keys(lab).forEach((k) => {
    if (k === "common" || k === "nodes" || k === "kclusters" || k === "schema_versions") return;
    const v = lab[k];
    const comp = componentFor(k);
    if (!comp || !v || typeof v !== "object" || Array.isArray(v)) { m.extra[k] = v; return; }
    m.addonCfg[k] = v;
    if (!m.items.some((i) => i.type === "addon" && i.section === k)) {
      m.items.push({ id: nextId("addon"), type: "addon", comp, section: k, flat: true, parent: null });
    }
  });
  return m;
}

// The schema versions loaded lab `lab` records. A lab with content that records none was written for version 1.0 of
// the lab definition and of each add-on section in model `m`.
function recordedVersions(lab, m) {
  if (lab.schema_versions && typeof lab.schema_versions === "object") return Object.assign({}, lab.schema_versions);
  if (!Object.keys(lab).length) return {};
  const versions = { lab: "1.0" };
  m.items.forEach((i) => { if (i.type === "addon" && i.section) versions["addon:" + i.section] = "1.0"; });
  Object.keys(lab).forEach((k) => {
    if (componentFor(k) && lab[k] && typeof lab[k] === "object" && !Array.isArray(lab[k])) versions["addon:" + k] = "1.0";
  });
  return versions;
}

// The lab definition in `text`, JSON or YAML. Throws when it is neither, or not a mapping.
function parseLab(text) {
  let lab;
  try { lab = JSON.parse(text); } catch (e) {
    if (!window.jsyaml || /^\s*[{[]/.test(text)) throw e;
    lab = window.jsyaml.load(text);
  }
  if (!lab || typeof lab !== "object" || Array.isArray(lab)) throw new Error("a lab definition is a JSON or YAML object");
  return lab;
}

function getPath(obj, path) {
  let o = obj;
  for (const k of path) { if (o == null) return undefined; o = o[k]; }
  return o;
}

// Kubernetes-cluster fields that take the Common settings value when the cluster leaves them empty
// (same rule as k8s.load_kclu_vars).
const CLUSTER_FROM_COMMON = new Set(["mydomain"]);
const isSet = (o, k) => !!o && o[k] !== undefined && o[k] !== null && o[k] !== "";
// Whether Kubernetes cluster setting `name` has a value, its own or the one it takes from `common`.
function clusterFieldSet(cfg, name, common) {
  return isSet(cfg, name) || (CLUSTER_FROM_COMMON.has(name) && isSet(common, name));
}

// The common.mydomain lab definition `lab` is given when it is written, or "" when it needs none (same rule as
// primary.default_domain()): only a lab that names no domain anywhere, or has a Kubernetes cluster without one while
// common has none either, gets one. The domain the node names share, else "<name>-<6 random characters>.lab".
function defaultDomain(lab, name) {
  const common = lab.common || {};
  if (isSet(common, "mydomain")) return "";
  const nodes = Object.entries(lab.nodes || {});
  const clusters = Object.values(lab.kclusters || {}).map((c) => c || {});
  if (!nodes.length && !clusters.length) return "";
  const domains = new Set(nodes.filter(([, cfg]) => !isSet(cfg, "mydomain"))
    .map(([n]) => (n.includes(".") ? n.slice(n.indexOf(".") + 1) : "")));
  const fqdn = [...domains].filter((d) => d);
  if (fqdn.length && domains.size > 1) return "";
  const shared = fqdn[0] || "";
  const named = !!shared || nodes.some(([, cfg]) => isSet(cfg, "mydomain")) || clusters.some((c) => isSet(c, "mydomain"));
  if (named && clusters.every((c) => isSet(c, "mydomain"))) return "";
  if (shared) return shared;
  const label = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "")
    .slice(0, 40).replace(/-+$/, "") || "lab";
  const chars = "abcdefghijklmnopqrstuvwxyz0123456789";
  let suffix = "";
  for (let i = 0; i < 6; i++) suffix += chars[Math.floor(Math.random() * chars.length)];
  return label + "-" + suffix + ".lab";
}
// Writes defaultDomain() into `definition` (a lab definition the caller is about to save or send); returns it.
function fillDefaultDomain(definition, name) {
  const domain = defaultDomain(definition, name);
  if (domain) definition.common = Object.assign({}, definition.common, { mydomain: domain });
  return definition;
}
// The canvas's lab name, as Save and Create file it.
function canvasLabName() {
  return ($("#labName").value.trim() || "lab").replace(/\.json$/, "");
}
// Gives the canvas's lab its default domain before it is written, in Common settings where the reader sees it.
function fillCanvasDomain() {
  const domain = defaultDomain(state.lab, canvasLabName());
  if (!domain) return;
  state.model.common.mydomain = domain;
  refreshLab();
  toast("This lab names no domain: it is " + domain + " from now on (Common settings, mydomain).");
}

// `model`'s Common settings, with the domain defaultDomain() gives the lab when it is written, if any.
function withPendingDomain(model) {
  return isSet(model.common, "mydomain") ? model.common
    : Object.assign({}, model.common, { mydomain: defaultDomain(compileLab(model), "lab") });
}

// "needs input" markers: required fields with no value and no schema default.
function missingRequired(item) {
  const secs = state.base && state.base.sections;
  if (!secs) return 0;
  const m = state.model;
  const needed = (fields) => (fields || []).filter((f) => f.required && (f.default === undefined || f.default === ""));
  const miss = (fields, cfg) => needed(fields).filter((f) => cfg[f.name] === undefined || cfg[f.name] === "").length;
  if (item === "common") return miss(secs.common.fields, m.common);
  if (item.type === "node") return miss(secs.nodes.fields, item.cfg) + (item.name ? 0 : 1);
  if (item.type === "cluster") {
    const common = withPendingDomain(m);
    return needed(secs.kclusters.fields).filter((f) => !clusterFieldSet(item.cfg, f.name, common)).length
      + (item.name ? 0 : 1);
  }
  const sc = state.schemaCache[item.comp];
  return sc ? miss(sc.fields, m.addonCfg[item.section] || {}) : 0;
}


// What is wrong with the lab in `model`: { errors, warnings }, each a list of
// sentences. Errors block Download, Save and Create; warnings do not. Checks
// that need a schema (state.base, state.schemaCache) are skipped until it is loaded.
// ---- add-on version matrix (same rules as libs/versions.py) -----------------
function normalizeVersion(value) {
  const v = String(value == null ? "" : value).trim().replace(/^--version[=\s]+/, "");
  return /^[vV]\d/.test(v) ? v.slice(1) : v;
}
function versionNumbers(v) {
  const m = normalizeVersion(v).match(/^\d+(\.\d+)*/);
  return m ? m[0].split(".").map(Number) : [];
}
function compareVersions(a, b) {
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const d = (a[i] || 0) - (b[i] || 0);
    if (d) return d;
  }
  return 0;
}
function versionMatches(declared, value) {
  const d = normalizeVersion(declared), v = normalizeVersion(value);
  return !!d && (v === d || v.startsWith(d + "."));
}
// The declared versions of `field` in version matrix `versions`, newest first.
function versionSuggestions(versions, field) {
  return ((versions || {})[field] || []).map((e) => e.version).filter(Boolean).map(String);
}
// Why add-on config `cfg` falls outside version matrix `versions`, as sentences (see libs/versions.py issues()).
function versionIssues(versions, cfg, cluType, cluRel, osVariants) {
  const out = [];
  const kube = /^v?\d+\.\d+/.test(String(cluRel || "").trim()) ? versionNumbers(cluRel).slice(0, 2) : [];
  Object.keys(versions || {}).sort().forEach((field) => {
    const value = (cfg || {})[field];
    if (value === undefined || value === null || value === "") return;
    const entry = (versions[field] || []).find((e) => versionMatches(String(e.version || ""), String(value)));
    if (!entry) {
      out.push(`${field} '${value}' is not in the version matrix (${versionSuggestions(versions, field).join(", ") || "none declared"})`);
      return;
    }
    const supported = entry.kubernetes;
    if (supported && cluType) {
      if (!(cluType in supported)) {
        out.push(`${field} ${entry.version} is not declared for clu_type '${cluType}' (declared: ${Object.keys(supported).sort().join(", ")})`);
      } else if (kube.length) {
        const rng = supported[cluType] || {};
        const low = versionNumbers(rng.min || "").slice(0, 2), high = versionNumbers(rng.max || "").slice(0, 2);
        if ((low.length && compareVersions(kube, low) < 0) || (high.length && compareVersions(kube, high) > 0)) {
          out.push(`${field} ${entry.version} supports Kubernetes ${rng.min || "any"}–${rng.max || "any"} on ${cluType}, the kcluster's clu_rel is '${cluRel}'`);
        }
      }
    }
    if (entry.os && entry.os.length) {
      [...new Set(osVariants || [])].sort().forEach((v) => {
        if (!entry.os.includes(v)) out.push(`${field} ${entry.version} is not declared for VM_OSVARIANT '${v}' (declared: ${entry.os.join(", ")})`);
      });
    }
  });
  return out;
}

// Gives each version field of add-on schema `sc` on `form` a list of the versions its matrix declares.
function attachVersionSuggestions(form, sc) {
  const versions = (sc.capabilities && sc.capabilities.versions) || {};
  form.querySelectorAll("input[data-outpath]").forEach((input) => {
    const name = input._field && input._field.name;
    const list = versionSuggestions(versions, name);
    if (!list.length) return;
    const dl = el("datalist");
    dl.id = "versions-" + name;
    list.forEach((v) => { const o = el("option"); o.value = v; dl.appendChild(o); });
    form.appendChild(dl);
    input.setAttribute("list", dl.id);
  });
}

function lintLab(model) {
  const errors = [], warnings = [];
  const items = model.items;
  const byId = {};
  items.forEach((i) => { byId[i.id] = i; });
  const nodes = items.filter((i) => i.type === "node");
  const clusters = items.filter((i) => i.type === "cluster");
  const addons = items.filter((i) => i.type === "addon");
  const has = (o, k) => o && o[k] !== undefined && o[k] !== null && o[k] !== "";
  const label = (a) => a.section || a.comp;

  clusters.forEach((c) => {
    if (!nodes.some((n) => n.parent === c.id)) errors.push("Kubernetes cluster " + c.name + " has no VM.");
  });
  const clusterNames = new Set(clusters.map((c) => c.name));
  nodes.forEach((n) => {
    if (!n.parent && has(n.cfg, "kcluster") && !clusterNames.has(n.cfg.kcluster)) {
      errors.push("VM " + n.name + " is in Kubernetes cluster " + n.cfg.kcluster + ", which the lab does not define.");
    }
  });

  const secs = state.base && state.base.sections;
  if (secs) {
    const set = (o, k) => has(o, k);
    secs.common.fields.filter((f) => f.required && (f.default === undefined || f.default === "")).forEach((f) => {
      if (set(model.common, f.name)) return;
      const without = nodes.filter((n) => !n.cfg.existing && !set(n.cfg, f.name)).map((n) => n.name);
      if (without.length) errors.push("Common setting " + f.name + " is not set, and VM " + without.join(", ") + " has no value of its own.");
    });
    const clusterCommon = withPendingDomain(model);
    clusters.forEach((c) => {
      secs.kclusters.fields.filter((f) => f.required && !clusterFieldSet(c.cfg, f.name, clusterCommon)).forEach((f) => {
        errors.push("Kubernetes cluster " + c.name + ": " + f.name + " is not set.");
      });
    });
  }

  const seen = {};
  nodes.forEach((n) => {
    ["myip", "mymac"].forEach((k) => {
      if (!has(n.cfg, k)) return;
      const key = k + "=" + String(n.cfg[k]).toLowerCase();
      if (seen[key]) errors.push("VM " + seen[key] + " and VM " + n.name + " have the same " + k + " " + n.cfg[k] + ".");
      else seen[key] = n.name;
    });
  });

  const unknown = new Set();
  addons.forEach((a) => {
    if (!a.comp) { unknown.add(label(a)); return; }
    const t = a.parent && byId[a.parent];
    const where = addonPlacement(a.comp);
    if (t && (where === "common" || (where === "host" && t.type === "cluster") || (where === "cluster" && t.type === "node"))) {
      errors.push(label(a) + " cannot be attached to " + (t.type === "node" ? "VM " : "Kubernetes cluster ") + t.name + "."
        + (where === "common" ? " It is lab-wide." : where === "host" ? " It installs on a VM." : " It installs on a Kubernetes cluster."));
    }
  });
  unknown.forEach((n) => errors.push("Add-on " + n + " is not installed on this lab-builder."));

  addons.forEach((a) => {
    const sc = a.comp && state.schemaCache[a.comp];
    const versions = sc && sc.capabilities && sc.capabilities.versions;
    if (!versions || !Object.keys(versions).length) return;
    const t = a.parent && byId[a.parent];
    const osOf = (n) => n.cfg.VM_OSVARIANT || model.common.VM_OSVARIANT || "";
    const where = t ? " on " + (t.type === "node" ? "VM " : "Kubernetes cluster ") + t.name : "";
    const hosts = !t ? [] : t.type === "node" ? [t] : nodes.filter((n) => n.parent === t.id);
    const cluster = t && t.type === "cluster" ? t.cfg : {};
    versionIssues(versions, model.addonCfg[label(a)] || {}, cluster.clu_type || "", cluster.clu_rel || "",
      hosts.map(osOf).filter(Boolean)).forEach((w) => warnings.push("Add-on " + label(a) + where + ": " + w + "."));
  });

  const sections = new Set(addons.map(label));
  sections.forEach((sec) => {
    const mine = addons.filter((a) => label(a) === sec);
    const sc = mine[0].comp && state.schemaCache[mine[0].comp];
    if (sc) {
      const cfg = model.addonCfg[sec] || {};
      (sc.fields || []).filter((f) => f.required && (f.default === undefined || f.default === "") && !has(cfg, f.name))
        .forEach((f) => errors.push("Add-on " + sec + ": " + f.name + " is not set."));
    }
    if (addonPlacement(mine[0].comp) !== "common" && mine.every((a) => !a.parent)) {
      warnings.push("Add-on " + sec + " has settings, but no VM or Kubernetes cluster lists it.");
    }
  });
  return { errors, warnings };
}

async function loadBase() {
  state.base = await apiGet("base");
  return state.base;
}
async function loadAddonSchema(comp) {
  let sc;
  if (comp === "__pxe") {
    const base = await loadBase();
    sc = { section: "pxe", description: base.sections.pxe.description, fields: base.sections.pxe.fields };
  } else {
    sc = await apiGet("schema", { name: comp });
  }
  state.schemaCache[comp] = sc;
  return sc;
}

async function createItem(spec) {
  const m = state.model;
  const count = m.items.filter((i) => i.type === spec.type).length + 1;
  const id = spec.type[0] + (++m.seq);
  if (spec.type === "node") {
    const dom = m.common.mydomain;
    return { id, type: "node", name: "node" + count + (dom ? "." + dom : ""), cfg: {}, parent: null };
  }
  if (spec.type === "cluster") {
    return { id, type: "cluster", name: "cluster" + count, parent: null,
      cfg: cleanObj({ clu_type: "rke2", clu_rel: "stable", mydomain: m.common.mydomain }) };
  }
  const sc = await loadAddonSchema(spec.comp);
  return { id, type: "addon", comp: spec.comp, section: sc.section || sc.component || spec.comp,
    flat: Array.isArray(sc.fields) && !!sc.section, parent: null };
}

// Where an add-on can be attached: "common" (Infrastructure: Common settings
// only), "cluster", "host" (a VM) or "both", from its layers.
function addonPlacement(comp) {
  if (comp === PXE_SPEC.comp) return "common";
  const c = state.components.find((x) => x.name === comp);
  return c ? addonSection(c.layers || []) : "both";
}

// The parent a block gets when dropped on `targetId` ("common", an item id, or
// null for the empty canvas): { parent } (null = top level, for an add-on its
// settings only, under Common settings), or { error } when it may not go there.
// VMs join a Kubernetes cluster; Kubernetes clusters always sit at the top level.
function dropParent(item, targetId) {
  const items = state.model.items;
  let t = targetId && targetId !== "common" ? items.find((i) => i.id === targetId) : null;
  if (t && t.id === item.id) t = null;
  if (item.type === "cluster") return { parent: null };
  if (item.type === "node") return { parent: t ? (t.type === "cluster" ? t.id : t.parent || null) : null };
  if (t && t.type === "addon") t = t.parent ? items.find((i) => i.id === t.parent) : null;
  if (!t) return { parent: null };
  const where = addonPlacement(item.comp);
  const name = item.section || item.title || item.comp;
  if (where === "common") return { error: name + " is lab-wide: drop it on Common settings" };
  if (t.type === "cluster") {
    return where === "host" ? { error: name + " installs on a VM: drop it on a VM" } : { parent: t.id };
  }
  if (where !== "cluster") return { parent: t.id };
  return t.parent ? { parent: t.parent } : { error: name + " installs on a Kubernetes cluster: drop it on a Kubernetes cluster" };
}

// The block a drag payload creates or moves, as dropParent() needs it.
function dragItem(d) {
  if (!d) return null;
  return d.from === "palette" ? { type: d.spec.type, comp: d.spec.comp, title: d.spec.title }
    : state.model.items.find((i) => i.id === d.id);
}

async function handleDrop(targetId) {
  const d = drag; drag = null; clearOver();
  if (!d) return;
  const m = state.model;
  const where = dropParent(dragItem(d) || {}, targetId);
  if (where.error) { toast(where.error); return; }
  let item;
  try {
    if (d.from === "palette") { item = await createItem(d.spec); m.items.push(item); }
    else item = m.items.find((i) => i.id === d.id);
  } catch (e) { toastError("Could not add: " + e.message); return; }
  if (!item) return;
  item.parent = where.parent;
  state.sel = item.id;
  renderCanvas();
  if (window.CubeFX) CubeFX.land(item);
  refreshLab();
}

function addFromPalette(spec) {
  const sel = state.model.items.find((i) => i.id === state.sel);
  drag = { from: "palette", spec };
  return handleDrop(sel && sel.type !== "addon" ? sel.id : null);
}

function removeItem(id) {
  const m = state.model;
  m.items = m.items.filter((i) => i.id !== id && !(i.type === "addon" && i.parent === id));
  m.items.forEach((i) => { if (i.type === "node" && i.parent === id) i.parent = null; });
  if (state.sel === id) state.sel = "common";
  renderCanvas();
  refreshLab();
}

// ---- canvas ------------------------------------------------------------------
function clearOver() { document.querySelectorAll(".drop-over").forEach((x) => x.classList.remove("drop-over")); }
function wireDrop(elm, targetId) {
  elm.addEventListener("dragover", (e) => {
    if (!drag || dropParent(dragItem(drag) || {}, targetId).error) return;
    e.preventDefault(); e.stopPropagation();
    if (!elm.classList.contains("drop-over")) { clearOver(); elm.classList.add("drop-over"); }
  });
  elm.addEventListener("drop", (e) => { e.preventDefault(); e.stopPropagation(); handleDrop(targetId); });
}
function selectBlock(id) {
  state.sel = id;
  document.querySelectorAll("#canvas .block").forEach((b) => b.classList.toggle("selected", b.dataset.id === id));
}

const BLOCK_SIZE = { common: 64, cluster: 60, node: 50, addon: 36, mini: 24 };

function blockEl(item, mini) {
  const type = item === "common" ? "common" : item.type;
  const id = item === "common" ? "common" : item.id;
  const b = el("div", "block block-" + type + (mini ? " block-mini" : ""));
  b.dataset.id = id;
  b.tabIndex = 0;
  b.draggable = type !== "common" && type !== "cluster";
  let name, sub, letter;
  if (type === "common") {
    const c = state.model.common;
    name = "Common settings";
    const bits = [];
    if (c.VM_MEM) bits.push(c.VM_MEM + " MiB");
    if (c.VM_CPU) bits.push(c.VM_CPU + " vCPU");
    if (c.VM_DSK) bits.push(c.VM_DSK + " GiB");
    if (c.SOURCE_IMAGE) bits.push(c.SOURCE_IMAGE);
    sub = bits.length ? bits.join(" · ") : "defaults for every VM — double-click to set";
    letter = "C";
  } else if (type === "node") {
    name = item.name || "unnamed VM";
    sub = item.cfg.myip
      || (state.previewAddr[item.name] ? state.previewAddr[item.name] + " (allocated)" : "address allocated at creation");
    letter = "V";
  } else if (type === "cluster") {
    name = item.name || "unnamed Kubernetes cluster"; sub = item.cfg.clu_type || "Kubernetes cluster"; letter = "K";
  } else {
    name = item.section; sub = ""; letter = String(item.section).charAt(0).toUpperCase();
  }
  b.appendChild(makeCube(type, mini ? BLOCK_SIZE.mini : BLOCK_SIZE[type], mini ? "" : letter));
  const txt = el("div", "block-txt");
  txt.appendChild(el("div", "block-name", name));
  if (sub && !mini) txt.appendChild(el("div", "block-sub", sub));
  b.appendChild(txt);
  const miss = missingRequired(item);
  if (miss) { const w = el("span", "block-warn"); w.title = miss + " required field" + (miss === 1 ? "" : "s") + " still empty"; b.appendChild(w); }
  b.title = type === "common" ? "Double-click to edit" : "Double-click to edit · drag to move · Delete to remove";
  b.addEventListener("click", (e) => { e.stopPropagation(); selectBlock(id); });
  b.addEventListener("dblclick", (e) => { e.stopPropagation(); openEditor(id); });
  b.addEventListener("keydown", (e) => {
    if (e.target !== b) return;
    if (e.key === "Enter") { e.preventDefault(); openEditor(id); }
    else if ((e.key === "Delete" || e.key === "Backspace") && type !== "common") { e.preventDefault(); removeItem(id); }
  });
  if (b.draggable) {
    b.addEventListener("dragstart", (e) => { e.stopPropagation(); drag = { from: "item", id }; e.dataTransfer.effectAllowed = "move"; try { e.dataTransfer.setData("text/plain", name); } catch (x) { /* ignore */ } });
    b.addEventListener("dragend", () => { drag = null; clearOver(); });
  }
  if (type === "node" || type === "common") wireDrop(b, id);
  if (id === state.sel) b.classList.add("selected");
  return b;
}

function nodeBlock(n) {
  const b = blockEl(n);
  const kids = state.model.items.filter((a) => a.type === "addon" && a.parent === n.id);
  if (kids.length) {
    const row = el("div", "mini-addons");
    kids.forEach((a) => row.appendChild(blockEl(a, true)));
    b.appendChild(row);
  }
  return b;
}

function renderCanvas() {
  const root = $("#canvas");
  if (!root) return;
  const m = state.model;
  root.innerHTML = "";
  const common = el("div", "common-area");
  common.appendChild(blockEl("common"));
  const settings = m.items.filter((a) => a.type === "addon" && !a.parent);
  if (settings.length) {
    const row = el("div", "common-addons");
    row.appendChild(el("span", "dz-label", "Add-on settings"));
    settings.forEach((a) => row.appendChild(blockEl(a)));
    common.appendChild(row);
  }
  root.appendChild(common);

  const zone = el("div", "dropzone");
  wireDrop(zone, null);
  root.appendChild(zone);
  if (!m.items.length) zone.appendChild(el("p", "empty-state", "Drag a VM, a Kubernetes cluster or an add-on here"));

  m.items.filter((i) => i.type === "cluster").forEach((c) => {
    const tray = el("div", "tray");
    wireDrop(tray, c.id);
    const body = el("div", "tray-body");
    body.appendChild(blockEl(c));
    const nodes = el("div", "tray-nodes");
    m.items.filter((n) => n.type === "node" && n.parent === c.id).forEach((n) => nodes.appendChild(nodeBlock(n)));
    body.appendChild(nodes);
    tray.appendChild(body);
    const ads = el("div", "tray-addons");
    ads.appendChild(el("span", "dz-label", "Kubernetes cluster add-ons"));
    const mine = m.items.filter((a) => a.type === "addon" && a.parent === c.id);
    mine.forEach((a) => ads.appendChild(blockEl(a)));
    if (!mine.length) ads.appendChild(el("span", "block-sub", "drop add-ons here"));
    tray.appendChild(ads);
    zone.appendChild(tray);
  });

  const loose = m.items.filter((i) => i.type === "node" && !i.parent);
  if (loose.length) {
    const wrap = el("div", "loose");
    wrap.appendChild(el("span", "dz-label", "Standalone VMs"));
    const row = el("div", "loose-row");
    loose.forEach((i) => row.appendChild(nodeBlock(i)));
    wrap.appendChild(row);
    zone.appendChild(wrap);
  }
  persistDraft();
}

// ---- editor (double-click) ------------------------------------------------------
// Reuses the schema-driven renderer unchanged: walk()/fieldRow()/instanceBox()
// build the form, serializeForm()/readWidget() read it back.
function setWidgetValue(input, val) {
  if (val === undefined || val === null) return;
  if (typeof input._setItems === "function") { input._setItems(Array.isArray(val) ? val : [val]); return; }
  const s = Array.isArray(val) ? val.join(",") : String(val);
  if (typeof input._setFromValue === "function") input._setFromValue(s);
  if (input.tagName === "SELECT") {
    if (!Array.from(input.options).some((o) => o.value === s)) { const o = el("option", null, s); o.value = s; input.appendChild(o); }
    input.dataset.userTouched = "1";
  }
  input.value = s;
}

function readInstance(inst) {
  const key = inst.querySelector(".inst-key").value.trim();
  const obj = {};
  inst.querySelectorAll("[data-field]").forEach((elm) => {
    const v = readWidget(elm);
    if (v === undefined || (Array.isArray(v) && !v.length)) return;
    obj[elm.dataset.field] = v;
  });
  return { key, obj };
}

async function openEditor(id) {
  selectBlock(id);
  const m = state.model;
  const item = id === "common" ? null : m.items.find((i) => i.id === id);
  if (id !== "common" && !item) return;
  const form = $("#schemaForm");
  let kind, title, desc = "", layers = [];
  try {
    const base = await loadBase();   // fresh each time: SOURCE_IMAGE choices follow the hypervisor
    const secs = base.sections;
    form.innerHTML = "";
    state.commonDefaults = {};
    Object.keys(m.common).forEach((k) => { if (m.common[k] !== "" && m.common[k] != null) state.commonDefaults[k] = String(m.common[k]); });
    if (id === "common") {
      kind = "Lab · defaults"; title = "Common settings"; desc = secs.common.description;
      walk({ fields: secs.common.fields }, form, ["common"]);
      form.querySelectorAll("[data-outpath]").forEach((i) => setWidgetValue(i, getPath({ common: m.common }, JSON.parse(i.dataset.outpath))));
    } else if (item.type === "node" || item.type === "cluster") {
      const spec = item.type === "node" ? secs.nodes : secs.kclusters;
      const hidden = item.type === "node" ? HIDDEN_NODE_FIELDS : HIDDEN_CLUSTER_FIELDS;
      kind = item.type === "node" ? "VM" : "Kubernetes cluster"; title = item.name; desc = spec.description;
      const shown = shownFields(spec.fields.filter((f) => !hidden.has(f.name)), structuralCfg(item));
      const inst = instanceBox(shown, spec.key_label || "name");
      form.appendChild(inst);
      inst.querySelector(".inst-key").value = item.name;
      inst.querySelectorAll("[data-field]").forEach((i) => setWidgetValue(i, item.cfg[i.dataset.field]));
    } else {
      const sc = await loadAddonSchema(item.comp);
      kind = "Add-on"; title = item.section; desc = sc.description || "";
      layers = (sc.capabilities && sc.capabilities.layers) || [];
      walk(sc, form, []);
      wireDependentFields(form);
      attachVersionSuggestions(form, sc);
      const frag = m.addonCfg[item.section] || {};
      form.querySelectorAll("[data-outpath]").forEach((i) => setWidgetValue(i, getPath(frag, JSON.parse(i.dataset.outpath))));
    }
  } catch (e) { toastError("Load error: " + e.message); return; }
  state.editing = id;
  $("#editorKind").textContent = kind;
  $("#editorTitle").textContent = title;
  $("#editorDesc").textContent = desc || "";
  const lay = $("#formLayers");
  lay.innerHTML = "";
  layers.forEach((l) => lay.appendChild(el("span", "layer-badge layer-" + l, l)));
  $("#editorRemove").hidden = id === "common";
  const dlg = $("#editor");
  if (typeof dlg.showModal === "function") { if (!dlg.open) dlg.showModal(); } else dlg.setAttribute("open", "");
}

function closeEditor() {
  const dlg = $("#editor");
  state.editing = null;
  if (typeof dlg.close === "function") dlg.close(); else dlg.removeAttribute("open");
}

function applyEditor() {
  const id = state.editing;
  if (!id) return;
  const m = state.model, form = $("#schemaForm");
  if (id === "common") {
    m.common = serializeForm().common || {};
  } else {
    const item = m.items.find((i) => i.id === id);
    if (!item) return closeEditor();
    if (item.type === "node" || item.type === "cluster") {
      const r = readInstance(form.querySelector(".instance"));
      if (!r.key) { toast("A name is required."); return; }
      if (m.items.some((o) => o !== item && o.type === item.type && o.name === r.key)) { toast("“" + r.key + "” is already used."); return; }
      // Keys the form does not show (hidden fields, keys set in lab.json) are kept.
      const shown = new Set([...form.querySelectorAll("[data-field]")].map((i) => i.dataset.field));
      const kept = {};
      Object.keys(item.cfg || {}).forEach((k) => { if (!shown.has(k)) kept[k] = item.cfg[k]; });
      item.name = r.key; item.cfg = Object.assign(kept, r.obj);
    } else {
      m.addonCfg[item.section] = serializeForm();
    }
  }
  closeEditor();
  renderCanvas();
  refreshLab();
}

/* Connect every field in `container` whose options depend on another field there (fieldRow's enum_by branch) to
 * the sibling it depends on, so choosing a distribution narrows the version list in that same row. Called once
 * the container holds both, because either may be rendered first. */
function wireDependentFields(container) {
  if (!container || !container.querySelectorAll) return;
  const dependents = Array.from(container.querySelectorAll("input")).filter((i) => i._dependsOn);
  dependents.forEach((dep) => {
    const source = Array.from(container.querySelectorAll("input, select")).find(
      (i) => i._field && i._field.name === dep._dependsOn);
    if (!source) return;
    const apply = () => { if (dep._refillFor) dep._refillFor(source.value || ""); };
    source.addEventListener("change", apply);
    source.addEventListener("input", apply);
    apply();
  });
}

/* Recursively render `node` into `parent`, tracking the output-key path. */
function walk(node, parent, outPath) {
  if (Array.isArray(node)) { node.forEach((n) => walk(n, parent, outPath)); return; }
  if (!node || typeof node !== "object") return;
  if (isField(node)) { if (!node.hidden) parent.appendChild(fieldRow(node, outPath)); return; }

  for (const [key, val] of Object.entries(node)) {
    if (!val || typeof val !== "object") continue;      // skip scalar meta
    if (SCHEMA_METADATA.has(key)) continue;            // describes the add-on, not a setting
    if (STRUCTURAL.has(key)) { walk(val, parent, outPath); continue; }  // wrapper: no output key
    if (val.repeatable === true) {                                      // keyed map of instances
      parent.appendChild(repeatGroup(key, val, outPath.concat(key)));
      continue;
    }
    // named group -> heading + new output segment
    const box = el("div", "group");
    const head = el("div", "group-head", key);
    if (typeof val.description === "string") head.appendChild(el("span", "gh-desc", val.description));
    box.appendChild(head);
    const body = el("div", "group-body");
    box.appendChild(body);
    parent.appendChild(box);
    walk(val, body, outPath.concat(key));
    // A group that turned out to hold no field is not shown at all: a heading with nothing under it says nothing.
    if (!body.childNodes.length) parent.removeChild(box);
  }
}

function fieldRow(field, outPath, repeatMode) {
  const row = el("div", field.required ? "field field-required" : "field field-optional");
  const label = el("label");
  label.appendChild(document.createTextNode(field.name));
  if (field.required) label.appendChild(el("span", "req", "*"));
  label.appendChild(el("span", "type-tag", field.type));
  row.appendChild(label);
  if (field.description) row.appendChild(el("div", "desc", field.description));

  // A field with a fixed set of options (boolean, or an explicit `enum` list
  // from the schema) gets a dropdown instead of free text, with whichever
  // option matches the *effective* default (see applyFieldDefault) visually
  // marked. `enum` entries may be plain strings or {value, label} objects,
  // for cases (like an empty-string default) where the raw value alone isn't
  // a readable label.
  const options = field.type === "boolean" ? ["true", "false"]
                : Array.isArray(field.enum) && field.enum.length ? field.enum
                : null;

  let input;
  // Special hybrid control for SOURCE_IMAGE, one list in three parts (field.enum, injected by discovery.dynamic_enums()):
  // the product names, which work on every target ({value, label, group: "products"}), the image files really present
  // on the KVM hosts ({value: file name, label: "<host> - <file name>"}), and a free-text file name, URL or image ID.
  // Where neither can be read, such as the published static build, only the free-text input is left.
  if (field.type === "array" && Array.isArray(field.item_fields)) {
    input = itemsWidget(field, row);
  } else if (field.name === "SOURCE_IMAGE") {
    const container = el("div", "source-image-container");

    const select = el("select");
    select.className = "source-image-select";

    const listed = Array.isArray(field.enum) ? field.enum : [];
    const entries = listed.map((o) => (o && typeof o === "object") ? o : { label: o, value: o });
    const addOption = (parent, label, value) => {
      const opt = el("option", null, label);
      opt.value = value;
      parent.appendChild(opt);
    };
    const addGroup = (title, members) => {
      if (!members.length) return;
      const group = el("optgroup");
      group.label = title;
      members.forEach((o) => addOption(group, o.label, o.value));
      select.appendChild(group);
    };
    addOption(select, listed.length ? "— Select a product or an image —" : "— Enter a file name, URL or image ID —", "");
    addGroup("Products (any target)", entries.filter((o) => o.group === "products"));
    addGroup("Image files on your hypervisors", entries.filter((o) => o.group !== "products"));
    addOption(select, "— Other: file name, URL or image ID —", "CUSTOM_URL");

    // Text input for custom URL or local path
    const textInput = el("input");
    textInput.type = "text";
    textInput.className = "source-image-custom";
    textInput.placeholder = "File name, URL (http://, https://, ftp://) or provider image ID";
    textInput.style.display = "none";

    select.addEventListener("change", () => {
      if (select.value === "CUSTOM_URL") {
        textInput.style.display = "block";
        textInput.focus();
      } else if (select.value === "") {
        textInput.style.display = "none";
        textInput.value = "";
      } else {
        textInput.style.display = "none";
        textInput.value = select.value;
      }
    });

    textInput.addEventListener("input", () => {
      // Update hidden field value when user types in custom URL
      select.value = "CUSTOM_URL";
    });

    container.appendChild(select);
    container.appendChild(textInput);

    // Create a hidden input field that tracks the actual value
    input = el("input");
    input.type = "hidden";
    input.className = "source-image-value";

    // Sync dropdown and text input to the hidden field
    const syncValue = () => {
      if (select.value === "CUSTOM_URL" || select.value === "") {
        input.value = textInput.value;
      } else {
        input.value = select.value;
      }
    };

    select.addEventListener("change", syncValue);
    textInput.addEventListener("input", syncValue);

    // Show a value that was set from outside (loading a lab, a common default): select it when it is one of the
    // listed images, otherwise put it in the free-text input, so the form always shows what the lab actually holds.
    input._setFromValue = (v) => {
      const inList = listed.some((o) => ((o && typeof o === "object") ? o.value : o) === v);
      if (v && inList) {
        select.value = v; textInput.value = v; textInput.style.display = "none";
      } else if (v) {
        select.value = "CUSTOM_URL"; textInput.value = v; textInput.style.display = "block";
      } else {
        select.value = ""; textInput.value = ""; textInput.style.display = "none";
      }
    };

    row.appendChild(container);
    // Don't append input here; let the normal flow handle it after initialization
  } else if (field.enum_by && field.enum_by.options) {
    // A field whose choices depend on another field in the same section (discovery.dynamic_enum_by): clu_rel is
    // one field serving every distribution, and each names its releases differently, so the list is narrowed
    // here by whatever clu_type this row has chosen. Free text stays available: a release the server's list
    // does not mention is still installable by naming it.
    const byField = field.enum_by.on;
    const byOptions = field.enum_by.options;
    const container = el("div", "enum-by-container");
    const select = el("select");
    select.className = "enum-by-select";
    const textInput = el("input");
    textInput.type = "text";
    textInput.className = "enum-by-custom";
    textInput.placeholder = "or type a version";
    textInput.style.display = "none";

    input = el("input");
    input.type = "hidden";
    input.className = "enum-by-value";

    const fill = (depends, keep) => {
      const listed = byOptions[depends] || [];
      select.innerHTML = "";
      const blank = el("option", null, listed.length ? "— select or type —" : "— type a version —");
      blank.value = "";
      select.appendChild(blank);
      listed.forEach((v) => { const o = el("option", null, v); o.value = v; select.appendChild(o); });
      const custom = el("option", null, "— other —");
      custom.value = "CUSTOM_VALUE";
      select.appendChild(custom);
      if (keep && listed.indexOf(keep) >= 0) {
        select.value = keep; textInput.value = keep; textInput.style.display = "none";
      } else if (keep) {
        select.value = "CUSTOM_VALUE"; textInput.value = keep; textInput.style.display = "block";
      }
      input.value = keep || "";
    };

    const syncValue = () => {
      if (select.value === "CUSTOM_VALUE") {
        textInput.style.display = "block";
        input.value = textInput.value;
      } else {
        textInput.style.display = "none";
        input.value = select.value;
      }
    };
    select.addEventListener("change", syncValue);
    textInput.addEventListener("input", () => { input.value = textInput.value; });

    container.appendChild(select);
    container.appendChild(textInput);
    // The sibling this depends on may be rendered after this field, so the list is filled on every change of it
    // rather than only once: _dependsOn is read by the section renderer, which knows both rows.
    input._dependsOn = byField;
    input._refillFor = (depends) => fill(depends, input.value);
    input._setFromValue = (v) => { fill(select._depends || "", v); };
    fill("", "");

    row.appendChild(container);
  } else if (options) {
    const optValue = (o) => (o && typeof o === "object") ? o.value : o;
    const optLabel = (o) => (o && typeof o === "object") ? o.label : o;
    input = el("select");
    if (!options.some((o) => optValue(o) === "")) {
      const blank = el("option", null, "— unset —");
      blank.value = "";
      blank.dataset.blank = "1";
      input.appendChild(blank);
    }
    options.forEach((o) => {
      const v = optValue(o);
      const isObj = o && typeof o === "object";
      const opt = el("option", null, optLabel(o));
      opt.value = v;
      opt.dataset.label = optLabel(o);
      opt.dataset.fixedLabel = isObj ? "1" : "";   // objects carry their own label; never append "(default)"
      input.appendChild(opt);
    });
    // Once the user has actually picked something, live common-default
    // cascades must not silently switch their selection back — only the
    // "(default)" marking/bolding keeps updating.
    input.addEventListener("change", () => { input.dataset.userTouched = "1"; });
  } else {
    switch (field.type) {
      case "integer": case "port": input = el("input"); input.type = "number"; break;
      case "password": input = el("input"); input.type = "password"; break;
      case "array": input = el("input"); input.type = "text"; break;
      default: input = el("input"); input.type = "text";
    }
  }
  input._field = field;
  if (repeatMode) input.dataset.repeat = "1";
  applyFieldDefault(input, state.commonDefaults[field.name]);

  if (repeatMode) input.dataset.field = field.name;         // serialized per-instance
  else input.dataset.outpath = JSON.stringify(outPath.concat(field.name));
  input.dataset.ftype = Array.isArray(field.item_fields) ? "items" : field.type;
  row.appendChild(input);

  // Fields under `common` feed their live value forward as the effective
  // default for every other rendered field of the same name (nodes/kclusters
  // instances, present and future) — see state.commonDefaults above.
  if (!repeatMode && outPath[0] === "common") {
    const cascade = () => {
      const v = input.value;
      if (v === "") delete state.commonDefaults[field.name];
      else state.commonDefaults[field.name] = v;
      applyLiveDefault(field.name);
    };
    input.addEventListener("input", cascade);
    input.addEventListener("change", cascade);
  }

  // Schema-driven live validation — the schema is the source of truth for
  // what's correct (pattern/min/max/enum), not hand-coded per-field rules
  // here. A field left empty is never flagged (an empty optional field is
  // fine, and flagging an empty required one before the user has had a
  // chance to fill it in would just be naggy — required-ness is already
  // shown via the "*" marker, and unfilled requireds still get caught by
  // the server-side Validate button).
  if (!options) {
    const errBox = el("div", "field-error");
    errBox.hidden = true;
    row.appendChild(errBox);
    const check = () => {
      const msg = validateFieldValue(field, input.value);
      input.classList.toggle("invalid", !!msg);
      errBox.hidden = !msg;
      errBox.textContent = msg || "";
    };
    input.addEventListener("input", check);
    input.addEventListener("blur", check);
  }

  return row;
}

/* Re-render `input`'s placeholder (plain input) or default-marked option
 * (select) using `liveVal` if set, else the field's own schema default —
 * this is the single place that decides what "the effective default" looks
 * like, used both at field-creation time and when a common value cascades
 * into already-rendered fields. Never touches the user's actual typed value
 * (placeholders don't override input.value; a select's value is only synced
 * to a new default before the user has ever changed it themselves).
 *
 * Repeat-group instance fields (nodes/kclusters, dataset.repeat) are the one
 * exception: their select's OWN .value is never auto-set to the default,
 * even before the user touches it — only the option relabeling runs. A
 * flat/common select auto-filling its default is harmless (it's the exact
 * value setup_lab.py would have used anyway), but for a per-node override
 * field it would write an explicit value into the saved lab.json for
 * every instance the user never configured — leaving it unset
 * lets the node genuinely inherit common/the addon's own default instead,
 * matching how a plain text field's placeholder-only default already works. */
function applyFieldDefault(input, liveVal) {
  const field = input._field;
  const hasDefault = liveVal != null || field.default != null;
  const def = hasDefault ? String(liveVal != null ? liveVal : field.default) : "";

  if (input.tagName === "SELECT") {
    Array.from(input.options).forEach((opt) => {
      if (opt.dataset.blank === "1") return;
      const isDefault = hasDefault && opt.value === def;
      const fixedLabel = opt.dataset.fixedLabel === "1";
      opt.textContent = (!fixedLabel && isDefault) ? `${opt.dataset.label} (default)` : opt.dataset.label;
      opt.className = isDefault ? "opt-default" : "";
    });
    if (!input.dataset.userTouched && input.dataset.repeat !== "1") {
      input.value = Array.from(input.options).some((o) => o.value === def) ? def : "";
    }
    return;
  }

  switch (field.type) {
    case "password": input.placeholder = def ? "default set" : ""; break;
    case "array": input.placeholder = def || "comma,separated,values"; break;
    default: input.placeholder = def;
  }
}

/* A common.* field's value changed — push it as the new effective default
 * onto every other currently-rendered field sharing that name: repeat-group
 * instances (nodes/kclusters, tagged data-field) and any other flat field
 * (tagged data-outpath), common's own field excluded. */
function applyLiveDefault(name) {
  const liveVal = state.commonDefaults[name];
  document.querySelectorAll(`#schemaForm [data-field="${name}"]`).forEach((elm) => {
    applyFieldDefault(elm, liveVal);
  });
  document.querySelectorAll("#schemaForm [data-outpath]").forEach((elm) => {
    const path = JSON.parse(elm.dataset.outpath);
    if (path[0] === "common") return;
    if (path[path.length - 1] !== name) return;
    applyFieldDefault(elm, liveVal);
  });
}

/* Schema-driven validation for one field's current (string) value. Returns
 * an error message, or null if the value is fine (or empty — see fieldRow's
 * caller for why empty is never flagged here). Every rule comes from the
 * schema itself (type/pattern/min/max) — nothing here is hard-coded to a
 * specific field name, matching this renderer's "no per-script knowledge"
 * design principle. */
function validateFieldValue(field, value) {
  if (value === "" || value == null) return null;

  if (field.type === "integer" || field.type === "port") {
    if (!/^-?\d+$/.test(value)) return "must be a whole number";
    const n = parseInt(value, 10);
    const lo = field.type === "port" ? 1 : field.min;
    const hi = field.type === "port" ? 65535 : field.max;
    if (lo != null && n < lo) return `must be ${lo} or more`;
    if (hi != null && n > hi) return `must be ${hi} or less`;
    return null;
  }

  if (field.pattern) {
    try {
      if (!new RegExp(field.pattern).test(value)) return "doesn't match the expected format";
    } catch (e) { /* malformed pattern from the schema — don't block on it */ }
  }

  return null;
}

/* Gather every field under a node, wherever it lives (container-agnostic). */
function collectFields(node) {
  let out = [];
  if (Array.isArray(node)) node.forEach((n) => { out = out.concat(collectFields(n)); });
  else if (node && typeof node === "object") {
    if (isField(node)) return [node];
    for (const v of Object.values(node)) out = out.concat(collectFields(v));
  }
  return out;
}

/* A repeatable group -> a keyed map of instances (e.g. nodes, kclusters). */
function repeatGroup(name, obj, outPath) {
  const box = el("div", "group repeat");
  box.dataset.repeatpath = JSON.stringify(outPath);
  const head = el("div", "group-head", name);
  if (typeof obj.description === "string") head.appendChild(el("span", "gh-desc", obj.description));
  box.appendChild(head);
  const body = el("div", "group-body");
  const list = el("div", "instances");
  body.appendChild(list);
  const fields = collectFields(obj);
  const keyLabel = obj.key_label || "key";
  const add = el("button", "btn add-inst", "+ add " + name);
  add.type = "button";
  add.addEventListener("click", () => list.appendChild(instanceBox(fields, keyLabel)));
  body.appendChild(add);
  box.appendChild(body);
  list.appendChild(instanceBox(fields, keyLabel));   // start with one
  return box;
}

function instanceBox(fields, keyLabel) {
  const inst = el("div", "instance");
  const keyRow = el("div", "field field-required");   // the key itself is always required
  const kl = el("label");
  kl.appendChild(document.createTextNode(keyLabel));
  kl.appendChild(el("span", "req", "*"));
  keyRow.appendChild(kl);
  const ki = el("input", "inst-key");
  ki.type = "text"; ki.placeholder = keyLabel;
  keyRow.appendChild(ki);
  inst.appendChild(keyRow);
  fields.forEach((f) => inst.appendChild(fieldRow(f, [], true)));
  wireDependentFields(inst);
  const rm = el("button", "btn rm-inst", "remove");
  rm.type = "button";
  rm.addEventListener("click", () => inst.remove());
  inst.appendChild(rm);
  return inst;
}

/* An array field whose schema declares "item_fields" (each item a mapping of those fields, e.g. ssh_authorized_keys'
 * {key, user}): one row of inputs per item, side by side, with add/remove buttons. Its value lives in a hidden input
 * as the JSON list of rows, which readWidget() turns back into items. Rendered into `row`; returns the hidden input. */
function itemsWidget(field, row) {
  const subs = field.item_fields;
  const list = el("div", "items-list");
  const input = el("input");
  input.type = "hidden";
  const sync = () => {
    input.value = JSON.stringify(Array.from(list.childNodes).map((r) => {
      const obj = {};
      r.querySelectorAll("input").forEach((i) => { obj[i.dataset.sub] = i.value.trim(); });
      return obj;
    }));
  };
  const addRow = (values) => {
    const r = el("div", "items-row");
    subs.forEach((sub) => {
      const i = el("input");
      i.type = "text";
      i.dataset.sub = sub.name;
      i.placeholder = sub.name + (sub.required ? " *" : "");
      i.title = sub.description || sub.name;
      i.value = (values && values[sub.name]) || "";
      i.addEventListener("input", () => {
        i.classList.toggle("invalid", !!validateFieldValue(sub, i.value.trim()));
        sync();
      });
      r.appendChild(i);
    });
    const rm = el("button", "btn rm-item", "remove");
    rm.type = "button";
    rm.addEventListener("click", () => { r.remove(); sync(); });
    r.appendChild(rm);
    list.appendChild(r);
    sync();
  };
  const add = el("button", "btn add-item", "+ add");
  add.type = "button";
  add.addEventListener("click", () => addRow(null));
  input._setItems = (items) => {
    Array.from(list.childNodes).forEach((r) => r.remove());
    itemsToRows(items, field).forEach(addRow);
    sync();
  };
  row.appendChild(list);
  row.appendChild(add);
  sync();
  return input;
}

/* Items as written in a lab (a string stands for the field's "item_shorthand" sub-field) -> one {sub: value} per row. */
function itemsToRows(items, field) {
  const short = field.item_shorthand;
  return (items || []).map((it) => {
    if (it && typeof it === "object") return Object.assign({}, it);
    return short ? { [short]: String(it) } : {};
  });
}

/* Rows -> items as a lab holds them: empty sub-fields left out, a row without its required sub-fields dropped, and
 * a row holding only the "item_shorthand" sub-field written as that plain string. */
function rowsToItems(rows, field) {
  const short = field.item_shorthand;
  const required = field.item_fields.filter((s) => s.required).map((s) => s.name);
  const out = [];
  (rows || []).forEach((r) => {
    const obj = {};
    Object.keys(r).forEach((k) => { const v = String(r[k] || "").trim(); if (v) obj[k] = v; });
    if (required.some((k) => !obj[k])) return;
    const keys = Object.keys(obj);
    out.push(short && keys.length === 1 && keys[0] === short ? obj[short] : obj);
  });
  return out.length ? out : undefined;
}

// ---- serialize form -> fragment -------------------------------------------
function readWidget(elm) {
  const raw = elm.value.trim();
  if (raw === "") return undefined;
  switch (elm.dataset.ftype) {
    case "boolean": return raw === "true";
    case "integer": case "port": { const n = Number(raw); return Number.isNaN(n) ? raw : n; }
    case "array": return raw.split(",").map((s) => s.trim()).filter(Boolean);
    case "items": return rowsToItems(JSON.parse(raw), elm._field);
    default: return raw;
  }
}
function setPath(obj, path, val) {
  let o = obj;
  for (let i = 0; i < path.length - 1; i++) o = (o[path[i]] ??= {});
  o[path[path.length - 1]] = val;
}
function serializeForm() {
  const frag = {};
  // plain fields (skip those inside repeatable instances)
  $("#schemaForm").querySelectorAll("[data-outpath]").forEach((elm) => {
    if (elm.closest(".instance")) return;
    const val = readWidget(elm);
    if (val === undefined || (Array.isArray(val) && !val.length)) return;
    setPath(frag, JSON.parse(elm.dataset.outpath), val);
  });
  // repeatable groups -> { groupKey: { instanceKey: {…} } }
  $("#schemaForm").querySelectorAll(".repeat").forEach((rep) => {
    const map = {};
    rep.querySelectorAll(".instance").forEach((inst) => {
      const key = inst.querySelector(".inst-key").value.trim();
      if (!key) return;
      const obj = {};
      inst.querySelectorAll("[data-field]").forEach((elm) => {
        const val = readWidget(elm);
        if (val === undefined || (Array.isArray(val) && !val.length)) return;
        obj[elm.dataset.field] = val;
      });
      map[key] = obj;
    });
    if (Object.keys(map).length) setPath(frag, JSON.parse(rep.dataset.repeatpath), map);
  });
  return frag;
}

// ---- architecture diagram ----------------------------------------------------
// A live preview of state.lab's topology (nodes, their kcluster membership,
// addons), rendered with mermaid.js — vendored (webui/htdocs/vendor/), not
// CDN-loaded, so it keeps working on a network-restricted training/demo
// host. Rebuilt from scratch on every refreshLab() call; this renderer knows
// as little about specific field names as the rest of app.js does — it only
// reads the few structural keys (nodes/kclusters/kcluster/addons/existing/
// myip) that every lab.json already shares, the same "no per-script
// knowledge" principle the form renderer above follows.
let mermaidReady = false;
function initMermaid() {
  if (mermaidReady || typeof mermaid === "undefined") return;
  const forced = document.documentElement.getAttribute("data-theme");
  const dark = forced ? forced === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  // lab-in-a-box brand palette
  const themeVariables = dark
    ? { background: "#1b1e23", primaryColor: "#23272d", primaryBorderColor: "#2fd1c2", primaryTextColor: "#f3f4f5", secondaryColor: "#2c3138", tertiaryColor: "#1b1e23", lineColor: "#a9aeb7", clusterBkg: "#23272d", clusterBorder: "#353a42", fontFamily: '"Schibsted Grotesk","Helvetica Neue",Helvetica,Arial,sans-serif' }
    : { background: "#ffffff", primaryColor: "#f3f4f5", primaryBorderColor: "#0f8f86", primaryTextColor: "#23272d", secondaryColor: "#eceef1", tertiaryColor: "#ffffff", lineColor: "#5a606b", clusterBkg: "#ffffff", clusterBorder: "#dfe2e6", fontFamily: '"Schibsted Grotesk","Helvetica Neue",Helvetica,Arial,sans-serif' };
  mermaid.initialize({ startOnLoad: false, theme: "base", themeVariables, securityLevel: "strict" });
  mermaidReady = true;
}

const diagramLabel = (s) => String(s).replace(/["\r\n]/g, "'"); // quotes/newlines would break mermaid's own syntax

/* A plain char-class replace collapses any non-alphanumeric character to
 * "_", so two different raw strings that only differ in punctuation (e.g.
 * "a.b" vs "a-b") sanitize to the exact same id — mermaid then treats them
 * as ONE node/subgraph, silently merging or overwriting one in the
 * diagram. Returns a per-render sanitizer: the same raw string always maps
 * to the same id (stable across the node/cluster/addon calls below, which
 * may re-derive an id for the same owner more than once), but a raw string
 * that collides with a DIFFERENT one already seen gets a disambiguating
 * numeric suffix instead of silently reusing that id. */
function makeIdSanitizer() {
  const idForRaw = new Map();
  const claimed = new Set();
  return function sanitizeId(raw) {
    const key = String(raw);
    if (idForRaw.has(key)) return idForRaw.get(key);
    const base = "n_" + key.replace(/[^A-Za-z0-9_]/g, "_");
    let id = base;
    for (let n = 2; claimed.has(id); n++) id = base + "_" + n;
    claimed.add(id);
    idForRaw.set(key, id);
    return id;
  };
}

/* Build a mermaid `graph TB` definition from the lab assembled so far, or
 * null if there's nothing to draw yet (no nodes). One subgraph per
 * kcluster, its member nodes inside; nodes with no (or an unknown)
 * kcluster stand alone. Addons — both cluster-level and per-node — render
 * as small pill-shaped boxes linked in with a dotted line, since they're
 * attached behavior, not infrastructure. An `existing` node (Phase 5's
 * pre-provisioned-host support) gets a dashed border — it's not a VM this
 * tool creates, worth telling apart from one that is at a glance. */
function buildMermaidDiagram(lab) {
  const nodes = lab.nodes || {};
  const kclusters = lab.kclusters || {};
  const nodeNames = Object.keys(nodes);
  if (!nodeNames.length) return null;

  const sanitizeId = makeIdSanitizer(); // fresh dedup state for this render only
  const lines = ["graph TB"];
  const existingIds = [];
  const addonIds = [];
  const placed = new Set();

  function addonBox(ownerRawName, ownerId, addons) {
    (addons || []).forEach((addon, i) => {
      const aid = sanitizeId(ownerRawName + "_addon_" + i + "_" + addon);
      lines.push(`  ${aid}(["${diagramLabel(addon)}"])`);
      lines.push(`  ${ownerId} -.-> ${aid}`);
      addonIds.push(aid);
    });
  }

  Object.entries(kclusters).forEach(([cluName, cluCfg]) => {
    const cluId = sanitizeId("clu_" + cluName);
    const cluType = (cluCfg && cluCfg.clu_type) || "?";
    lines.push(`  subgraph ${cluId}["${diagramLabel(cluName)} (${diagramLabel(cluType)})"]`);
    nodeNames.forEach((nname) => {
      const ncfg = nodes[nname] || {};
      if (ncfg.kcluster !== cluName) return;
      const nid = sanitizeId(nname);
      placed.add(nname);
      const ip = ncfg.myip ? `<br/>${diagramLabel(ncfg.myip)}` : "";
      lines.push(`    ${nid}["${diagramLabel(nname)}${ip}"]`);
      if (ncfg.existing) existingIds.push(nid);
    });
    lines.push("  end");
    addonBox(cluName, cluId, cluCfg && cluCfg.addons);
  });

  nodeNames.forEach((nname) => {
    if (placed.has(nname)) return;
    const ncfg = nodes[nname] || {};
    const nid = sanitizeId(nname);
    const ip = ncfg.myip ? `<br/>${diagramLabel(ncfg.myip)}` : "";
    lines.push(`  ${nid}["${diagramLabel(nname)}${ip}"]`);
    if (ncfg.existing) existingIds.push(nid);
    addonBox(nname, nid, ncfg.addons);
  });

  if (existingIds.length) {
    lines.push("  classDef existingNode stroke-dasharray: 4 3,stroke-width:2px;");
    lines.push(`  class ${existingIds.join(",")} existingNode;`);
  }
  return lines.join("\n");
}

async function renderDiagram() {
  const canvas = $("#diagramCanvas");
  const empty = $("#diagramEmpty");
  const def = buildMermaidDiagram(state.lab);
  if (!def) {
    canvas.innerHTML = "";
    empty.hidden = false;
    return;
  }
  empty.hidden = true;
  initMermaid();
  try {
    const { svg } = await mermaid.render("archDiagramSvg", def);
    canvas.innerHTML = svg;
  } catch (e) {
    canvas.innerHTML = "";
    empty.hidden = false;
    empty.textContent = "Couldn't render the diagram: " + e.message;
  }
}

function switchLabView(view) {
  const isDiagram = view === "diagram";
  $("#viewTabJson").classList.toggle("active", !isDiagram);
  $("#viewTabJson").setAttribute("aria-selected", String(!isDiagram));
  $("#viewTabDiagram").classList.toggle("active", isDiagram);
  $("#viewTabDiagram").setAttribute("aria-selected", String(isDiagram));
  $("#labPreview").hidden = isDiagram;
  $("#labDiagram").hidden = !isDiagram;
  if (isDiagram) renderDiagram();
}

// ---- assemble lab ----------------------------------------------------------
// state.lab is always compiled from the block model (see compileLab above).
// fromText: the change came from the lab.json text, which is then left as typed.
function refreshLab(fromText) {
  state.lab = compileLab(state.model);
  if (!fromText) { $("#labPreview").value = JSON.stringify(state.lab, null, 2); state.textError = ""; }
  const n = Object.keys(state.lab).length;
  $("#sectionCount").textContent = `${n} section${n === 1 ? "" : "s"}`;
  $("#validateResult").hidden = true;
  renderIssues();
  refreshPreviewAddresses();
  if (!$("#labDiagram").hidden) renderDiagram();
}

// Lists lintLab()'s errors and warnings under lab.json, and greys out the
// actions that write the lab while it has errors.
function renderIssues() {
  const r = lintLab(state.model);
  const errors = state.textError ? ["lab.json does not parse: " + state.textError] : r.errors;
  const box = $("#labIssues");
  box.innerHTML = "";
  errors.forEach((t) => box.appendChild(el("li", "issue err", t)));
  r.warnings.forEach((t) => box.appendChild(el("li", "issue warn", t)));
  box.hidden = !errors.length && !r.warnings.length;
  const lock = serverLock();
  [["#downloadBtn", ""], ["#sendBtn", ""], ["#saveBtn", lock], ["#createBtn", lock]].forEach(([b, why]) => {
    const btn = $(b);
    if (!btn) return;
    btn.disabled = errors.length > 0 || !!why;
    btn.title = why || (errors.length ? "Fix the errors listed above first" : "");
  });
  const saved = $("#savedBtn");
  if (saved) { saved.disabled = !!lock; saved.title = lock || "Open a lab saved on the server"; }
}

// Replaces the canvas with lab definition `lab` and loads its add-ons' schemas,
// so their required fields are checked.
// Schemas for addon components the model now references but hasn't fetched yet — needed so the
// lab.json preview/issues are accurate right after loading a model from somewhere else (a file,
// an example, a restored draft), not only once the user happens to open that addon's editor.
function preloadMissingSchemas() {
  const comps = new Set(state.model.items.filter((i) => i.type === "addon" && i.comp && !state.schemaCache[i.comp]).map((i) => i.comp));
  return Promise.all([...comps].map((c) => loadAddonSchema(c).catch(() => null)))
    .then(() => { if (comps.size) { renderCanvas(); renderIssues(); } });
}

function loadLab(lab, fromText) {
  state.model = decompileLab(lab);
  state.sel = "common";
  state.textError = "";
  renderCanvas();
  refreshLab(fromText);
  preloadMissingSchemas();
}

// The lab.json text was edited: rebuild the canvas once it parses.
function labTextChanged() {
  clearTimeout(labTextChanged._t);
  labTextChanged._t = setTimeout(() => {
    try { loadLab(parseLab($("#labPreview").value), true); }
    catch (e) { state.textError = e.message; renderIssues(); }
  }, 400);
}

// Opens a lab definition file (.json, .yaml, .yml) from this computer.
function openLabFile(file) {
  if (!file) return;
  file.text().then((text) => {
    loadLab(parseLab(text));
    $("#labName").value = file.name.replace(/\.(json|ya?ml)$/i, "");
    toast("Opened " + file.name);
  }).catch((e) => toastError("Cannot open " + file.name + ": " + e.message));
}

// ---- refresh available images without losing the form ---------------------
// Re-selecting the component/base topology would wipe every value already
// typed in. This re-fetches just the "status" snapshot (already used for the
// status panel) and rebuilds ONLY the SOURCE_IMAGE field(s) currently on the
// form — via fieldRow(), so the rebuilt widget gets the exact same wiring
// (cascade/validation/userTouched) a freshly-rendered one would — leaving
// every other field's value untouched. The field's current value is kept
// even if it no longer matches any listed image (added as a synthetic extra
// option) rather than silently dropped.
const IMAGE_FIELDS = new Set(["SOURCE_IMAGE"]);

// The images on each host, as the renderer's enum entries: value is the file name a lab stores, label is
// "<host> - <file name>". Mirrors discovery.image_choices() for the live refresh below.
function imageChoices(s) {
  const byHost = s.images_by_host || {};
  const hosts = Object.keys(byHost).sort();
  if (hosts.length) {
    return hosts.reduce((out, h) => out.concat(
      (byHost[h] || []).slice().sort().map((n) => ({ value: n, label: h + " - " + n }))), []);
  }
  return (s.images || []).slice();
}

async function refreshImages() {
  try {
    const s = await apiGet("status");
    const images = imageChoices(s);
    const targets = Array.from($("#schemaForm").querySelectorAll("[data-outpath],[data-field]"))
      .filter((elm) => elm._field && IMAGE_FIELDS.has(elm._field.name));
    targets.forEach((old) => {
      const outPath = old.dataset.outpath ? JSON.parse(old.dataset.outpath).slice(0, -1) : [];
      const repeatMode = old.dataset.repeat === "1";
      // The product names do not come from the status snapshot, so the ones the field already offers are kept.
      const products = (old._field.enum || []).filter((o) => o && o.group === "products");
      const offered = products.concat(images);
      const field = Object.assign({}, old._field, { enum: offered.length ? offered : undefined });
      const oldValue = old.value;
      const values = offered.map((o) => (o && typeof o === "object") ? o.value : o);
      if (oldValue && !values.includes(oldValue)) field.enum = (field.enum || []).concat(oldValue);
      const newRow = fieldRow(field, outPath, repeatMode);
      const newInput = newRow.querySelector("select,input");
      newInput.value = oldValue;
      if (old.dataset.userTouched) newInput.dataset.userTouched = old.dataset.userTouched;
      old.closest(".field").replaceWith(newRow);
    });
    loadStatus();
    toast(targets.length
      ? `Image list refreshed (${images.length} available).`
      : "Image list refreshed — no source-image field on this form.");
  } catch (e) { toastError("Refresh error: " + e.message); }
}

/* Which address each VM with no myip would be given, asked of the same allocator the run uses, so the canvas shows
   what will actually happen rather than a guess of its own. Silent on failure: it is a label, not a gate. */
async function refreshPreviewAddresses() {
  // The static page has no server to ask (its shim answers GETs only), so the canvas says an address is allocated
  // at creation rather than naming one.
  if (window.LAB_STATIC) { state.previewAddr = {}; renderCanvas(); return; }
  if (!state.model.items.some((i) => i.type === "node" && i.name && !has(i.cfg, "myip"))) {
    state.previewAddr = {};
    return;
  }
  try {
    const r = await apiPost("addresses", { config: state.lab });
    state.previewAddr = (r && r.addresses) || {};
  } catch (e) {
    state.previewAddr = {};
  }
  renderCanvas();
}

// ---- lab actions -----------------------------------------------------------
// How many wrong passphrases a credential Validate accepts before it gives up.
const PASSPHRASE_TRIES = 3;

/* Whether lab definition `lab` names a cloud account, whose credentials only a logged-in Validate can check. */
function usesCloudAccount(lab) {
  return Boolean(((lab || {}).common || {}).cloud_account)
    || Object.values((lab || {}).nodes || {}).some((n) => Boolean((n || {}).cloud_account));
}

/* The logged-in Validate: `call(passphrase)` runs it on the server (lab-builder-helper, as root, the credentials
 * read); `ask(failed)` asks for the passphrase, `failed` being how many were wrong so far, and resolves null when
 * cancelled. A wrong passphrase is asked again, PASSPHRASE_TRIES wrong ones end it. Resolves the server's answer, or
 * {ok: false, output} when it was cancelled or ended. */
async function validateWithCredentials(call, ask) {
  let passphrase = "";
  let failed = 0;
  for (;;) {
    const r = await call(passphrase);
    if (!r.need_passphrase && !r.wrong_passphrase) return r;
    if (r.wrong_passphrase) failed++;
    if (failed >= PASSPHRASE_TRIES) {
      return { ok: false, output: `Validation failed: the credential passphrase was wrong ${failed} times.` };
    }
    passphrase = await ask(failed);
    if (passphrase === null) return { ok: false, output: "Validation cancelled: no credential passphrase given." };
  }
}

/* The passphrase dialog; resolves the passphrase typed, or null when cancelled. */
function askPassphrase(failed) {
  return new Promise((resolve) => {
    const input = $("#passInput");
    const msg = $("#passMsg");
    input.value = "";
    msg.hidden = !failed;
    msg.textContent = failed
      ? `Wrong passphrase (${failed} of ${PASSPHRASE_TRIES} attempts used). Try again.` : "";
    const dlg = $("#passDialog");
    const done = (value) => {
      $("#passOk").onclick = $("#passCancel").onclick = input.onkeydown = dlg.oncancel = null;
      input.value = "";
      closeDialog("#passDialog");
      resolve(value);
    };
    $("#passOk").onclick = () => done(input.value);
    $("#passCancel").onclick = () => done(null);
    input.onkeydown = (e) => { if (e.key === "Enter") done(input.value); };
    dlg.oncancel = (e) => { e.preventDefault(); done(null); };   // Escape closes it as Cancel does
    showDialog("#passDialog");
    input.focus();
  });
}

// The credential kinds validation report `output` says the store lacks: its "[NEED-CREDENTIAL] <kind> ..." lines.
function missingCredentialKinds(output) {
  const kinds = [...String(output || "").matchAll(/\[NEED-CREDENTIAL\] ([a-z][a-z0-9_]*) /g)].map((m) => m[1]);
  return [...new Set(kinds)].sort();
}

// Under the report, a button per credential kind in `kinds` opening Credentials with that kind chosen.
function renderCredentialNeeds(kinds) {
  const box = $("#validateNeeds");
  box.innerHTML = "";
  box.hidden = !kinds.length;
  if (!kinds.length) return;
  box.appendChild(el("span", "", "The credential store holds none of: "));
  const lock = serverLock();
  kinds.forEach((kind) => {
    const b = el("button", "btn", "Add " + kind);
    b.type = "button";
    b.disabled = !!lock;
    b.title = lock || `Opens Credentials with a '${kind}' credential to fill in`;
    b.addEventListener("click", () => openCredentials(kind));
    box.appendChild(b);
  });
}

// Validates the canvas's lab and shows the report; resolves whether it is valid. With `openMissing`, a credential the
// store lacks opens Credentials on the first such kind.
async function validateLab(openMissing) {
  const box = $("#validateResult");
  try {
    // A lab with a cloud account is validated with its credentials when the server actions can be used: through the
    // login, as root. Without a login (cancelled, or none set up), the public Validate checks everything else.
    let r = null;
    if (usesCloudAccount(state.lab) && !serverLock()) {
      try {
        r = await validateWithCredentials(
          (passphrase) => adminCall("validate-credentials", { config: state.lab, passphrase }), askPassphrase);
      } catch (e) {
        if (!/log in/.test(e.message)) throw e;
      }
    }
    if (!r) r = await apiPost("validate", { config: state.lab });
    box.hidden = false;
    box.className = "validate-result " + (r.ok ? "ok" : "err");
    // A valid lab can still carry warnings, so the report is shown either way.
    box.textContent = r.ok
      ? "✓ Valid lab definition." + (r.output ? "\n" + r.output : "")
      : (r.output || "Validation failed.");
    const missing = missingCredentialKinds(r.output);
    renderCredentialNeeds(missing);
    if (openMissing === true && missing.length && !serverLock()) openCredentials(missing[0]);
    return !!r.ok;
  } catch (e) { toastError("Validate error: " + e.message); return false; }
}
// `definition`/`filename` let the step-by-step builder download or save what it just wrote without putting it on
// the canvas first; with neither, this is the canvas's own button and takes the canvas's lab and name.
function downloadLab(definition, filename) {
  if (!definition && $("#downloadBtn").disabled) return;
  if (definition) fillDefaultDomain(definition, filename); else fillCanvasDomain();
  const name = (filename || $("#labName").value.trim() || "lab").replace(/[^A-Za-z0-9._-]/g, "_");
  const blob = new Blob([JSON.stringify(definition || state.lab, null, 2) + "\n"], { type: "application/json" });
  const a = el("a"); a.href = URL.createObjectURL(blob);
  a.download = name.endsWith(".json") ? name : name + ".json";
  a.click(); URL.revokeObjectURL(a.href);
}
async function saveLab(definition, filename) {
  if (!definition && $("#saveBtn").disabled) return;
  if (definition) fillDefaultDomain(definition, filename); else fillCanvasDomain();
  try {
    const r = await adminCall("save", { filename: filename || $("#labName").value.trim() || "lab",
                                        config: definition || state.lab });
    // r.path is the full server-side path (api.py's "save" action already
    // returns it) — show it, not just the basename, so it's actually
    // findable (reported live 2026-09-01: the toast never said where).
    toast("Saved: " + (r.path || r.saved));
  } catch (e) { toastError("Save error: " + e.message); }
}

// ---- URL prefill and embedding (Rodeo Builder hand-off) --------------------
// ?addons=a,b      puts those add-ons on the canvas (install_ prefix optional)
// ?lab=<base64url> opens that lab definition (JSON)
// ?credentials=<type> opens Credentials with that credential type (scc, aws, ...) chosen in the form
// ?embed=1&origin=<origin>  inside an iframe: "Send this lab to <origin>" posts
//   {type: "labinabox:lab", lab} to the parent, with every password field as a
//   "??<field name>" placeholder; {type: "labinabox:load", lab} from that origin
//   opens a lab; login actions are hidden.
const SENT_ORIGINS_KEY = "labbuilder.sendOrigins";

// The parent origin to hand labs to, or "" when not embedded or `origin` is not a plain http(s) origin.
function embedOrigin(search, framed) {
  const q = new URLSearchParams(search);
  if (q.get("embed") !== "1" || !framed) return "";
  try {
    const u = new URL(q.get("origin") || "");
    return (u.protocol === "https:" || u.protocol === "http:") && u.origin === q.get("origin") ? u.origin : "";
  } catch (e) { return ""; }
}

// The lab definition in base64url `text` (JSON).
function decodeLabParam(text) {
  const b64 = text.replace(/-/g, "+").replace(/_/g, "/");
  const bytes = Uint8Array.from(atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4)), (c) => c.charCodeAt(0));
  return parseLab(new TextDecoder().decode(bytes));
}

// Names of every field of type "password" in schema objects `schemas`.
function passwordFields(schemas) {
  const names = new Set();
  const visit = (o) => {
    if (Array.isArray(o)) { o.forEach(visit); return; }
    if (!o || typeof o !== "object") return;
    if (o.type === "password" && typeof o.name === "string") names.add(o.name);
    Object.values(o).forEach(visit);
  };
  schemas.forEach(visit);
  return names;
}

// A copy of `lab` with every non-empty value of a key in `names` replaced by "??<key>".
function withSecretPlaceholders(lab, names) {
  const copy = (o) => {
    if (Array.isArray(o)) return o.map(copy);
    if (!o || typeof o !== "object") return o;
    const out = {};
    Object.entries(o).forEach(([k, v]) => {
      out[k] = names.has(k) && v !== "" && v != null && typeof v !== "object" && !String(v).startsWith("??")
        ? "??" + k : copy(v);
    });
    return out;
  };
  return copy(lab);
}

// Puts add-ons `names` on the canvas; returns the names no add-on matches.
async function prefillAddons(names) {
  const unknown = [];
  for (const raw of names) {
    const comp = state.components.find((c) => c.name === raw || c.name === "install_" + raw);
    if (!comp) { unknown.push(raw); continue; }
    if (state.model.items.some((i) => i.type === "addon" && i.comp === comp.name)) continue;
    const item = await createItem({ type: "addon", comp: comp.name });
    item.parent = null;
    state.model.items.push(item);
  }
  renderCanvas();
  refreshLab();
  return unknown;
}

async function applyUrlParams() {
  const q = new URLSearchParams(location.search);
  if (q.get("credentials") !== null) openCredentials(q.get("credentials"));
  if (q.get("lab")) {
    try { loadLab(decodeLabParam(q.get("lab"))); toast("Opened the lab from the link"); }
    catch (e) { toastError("Cannot open the lab from the link: " + e.message); }
  }
  const names = (q.get("addons") || "").split(",").map((n) => n.trim()).filter(Boolean);
  if (names.length) {
    const unknown = await prefillAddons(names);
    if (unknown.length) toastError("Unknown add-ons, not added: " + unknown.join(", "));
  }
}

async function sendLab(origin) {
  if ($("#sendBtn").disabled) return;
  fillCanvasDomain();
  let sent = [];
  try { sent = JSON.parse(localStorage.getItem(SENT_ORIGINS_KEY) || "[]"); } catch (e) { sent = []; }
  if (!sent.includes(origin)) {
    if (!window.confirm(`Send this lab to ${origin}? Passwords are sent as ??placeholders.`)) return;
    try { localStorage.setItem(SENT_ORIGINS_KEY, JSON.stringify(sent.concat(origin))); } catch (e) { /* ignore */ }
  }
  const comps = new Set(state.model.items.filter((i) => i.type === "addon" && i.comp).map((i) => i.comp));
  await Promise.all([loadBase(), ...[...comps].map((c) => state.schemaCache[c] || loadAddonSchema(c))]);
  const names = passwordFields([state.base, ...Object.values(state.schemaCache)]);
  window.parent.postMessage({ type: "labinabox:lab", lab: withSecretPlaceholders(state.lab, names) }, origin);
  toast("Sent to " + origin);
}

function setupEmbed(origin) {
  ["#saveBtn", "#savedBtn", "#createBtn", "#credBtn"].forEach((b) => { const btn = $(b); if (btn) btn.hidden = true; });
  const btn = el("button", "btn primary", "Send this lab to " + new URL(origin).host);
  btn.id = "sendBtn"; btn.type = "button"; btn.title = "Sends this lab to " + origin;
  btn.addEventListener("click", () => sendLab(origin).catch((e) => toastError("Send error: " + e.message)));
  $("#downloadBtn").after(btn);
  window.addEventListener("message", (ev) => {
    if (ev.origin !== origin || ev.source !== window.parent || !ev.data || ev.data.type !== "labinabox:load") return;
    if (!ev.data.lab || typeof ev.data.lab !== "object") { toastError("The lab sent by " + origin + " is not a lab definition"); return; }
    loadLab(ev.data.lab);
    toast("Opened the lab from " + origin);
  });
}

// ---- saved labs (login) ---------------------------------------------------------
async function openExamplesDialog() {
  const list = $("#examplesList");
  list.innerHTML = "";
  showDialog("#examplesDialog");
  try {
    const r = await apiGet("examples");
    if (!r.examples.length) list.appendChild(el("li", "muted", "No example lab was found."));
    r.examples.forEach((ex) => {
      // An example's own description is a sentence, not a label, so it wraps under the name instead of sharing a
      // line with it: on one line the name was ellipsised away and the button squeezed off the row.
      const li = el("li", "example-row");
      const text = el("div", "example-text");
      text.appendChild(el("div", "saved-name", ex.title || ex.name));
      const parts = [ex.nodes + (ex.nodes === 1 ? " VM" : " VMs")];
      if (ex.kclusters) parts.push(ex.kclusters + (ex.kclusters === 1 ? " Kubernetes cluster" : " Kubernetes clusters"));
      if (ex.addons.length) parts.push(ex.addons.join(", "));
      // Only this operator's own examples are marked: the shipped ones are the norm, and labelling both would
      // put a tag on every row for no information.
      if (ex.source === "operator") parts.push("your own");
      text.appendChild(el("div", "muted", parts.join(" · ")));
      if (ex.description) text.appendChild(el("p", "example-desc", ex.description));
      li.appendChild(text);
      // Launch runs the example as it is, through the server. It needs the login the other server actions need,
      // so it is offered only where those work; Open always works, static build included.
      if (!serverLock() && state.auth && state.auth.user) {
        const run = el("button", "btn", "Launch");
        run.type = "button";
        run.title = "Create this lab on the automation node, without saving a copy of it";
        run.addEventListener("click", async () => {
          closeDialog("#examplesDialog");
          try {
            loadLab(await apiGet("example", { name: ex.name }));
          } catch (e) { /* the canvas is only the summary here — the server builds the example by name */ }
          openCreate(ex.name);
        });
        li.appendChild(run);
        // An example launched this way has no lab file of its own, so this is the only place its VMs can be
        // stopped again without the command line.
        ["Status", "Stop"].forEach((label) => {
          const pb = el("button", "btn", label);
          pb.type = "button";
          pb.title = "The VMs of this example, if it has been launched";
          pb.addEventListener("click", () => labPower({ example: ex.name }, label.toLowerCase(), pb, li));
          li.appendChild(pb);
        });
      }
      const b = el("button", "btn", "Open");
      b.type = "button";
      b.addEventListener("click", async () => {
        try {
          loadLab(await apiGet("example", { name: ex.name }));
          $("#labName").value = (ex.title || ex.name).replace(/\s+/g, "-");
          closeDialog("#examplesDialog");
          toast("Opened the " + (ex.title || ex.name) + " example");
        } catch (e) { toastError("Cannot open " + ex.name + ": " + e.message); }
      });
      li.appendChild(b);
      list.appendChild(li);
    });
  } catch (e) { list.appendChild(el("li", "issue err", e.message)); }
}


async function openSavedDialog() {
  const list = $("#savedList");
  list.innerHTML = "";
  showDialog("#savedDialog");
  try {
    const r = await adminCall("labs");
    if (!r.labs.length) list.appendChild(el("li", "muted", "No lab is saved on the server yet."));
    r.labs.forEach((l) => {
      const li = el("li", "saved-row");
      li.appendChild(el("span", "saved-name", l.name));
      li.appendChild(el("span", "muted", new Date(l.modified * 1000).toLocaleString()));
      const b = el("button", "btn", "Open");
      b.type = "button";
      b.addEventListener("click", async () => {
        try {
          const got = await adminCall("lab", undefined, { name: l.name });
          loadLab(got.lab);
          $("#labName").value = l.name.replace(/\.json$/, "");
          closeDialog("#savedDialog");
          toast("Opened " + l.name);
        } catch (e) { toastError("Cannot open " + l.name + ": " + e.message); }
      });
      li.appendChild(b);
      // Power: a lab on a cloud backend costs money while it runs, and stopping it is not the same as
      // destroying it. The answer (and what each backend says stopping does to the bill) goes under the row.
      ["Status", "Start", "Stop"].forEach((label) => {
        const pb = el("button", "btn", label);
        pb.type = "button";
        pb.addEventListener("click", () => labPower({ filename: l.name }, label.toLowerCase(), pb, li));
        li.appendChild(pb);
      });
      list.appendChild(li);
    });
  } catch (e) { list.appendChild(el("li", "issue err", e.message)); }
}

// One power action on one lab (saved, or an example by name), with its answer written under the row it came
// from. Start and stop walk the whole lab and wait for each VM, so this can take minutes: the button says so
// while it runs rather than looking like nothing happened.
async function labPower(which, action, button, row) {
  const old = button.textContent;
  button.disabled = true;
  button.textContent = action === "status" ? "Reading…" : (action === "start" ? "Starting…" : "Stopping…");
  const answer = row.querySelector(".power-answer") || row.appendChild(el("pre", "power-answer"));
  answer.textContent = "";
  try {
    const r = await adminCall("power", { ...which, action });
    const states = Object.entries(r.result || {}).map(([vm, state]) => vm + ": " + state).join("\n");
    answer.textContent = [states || "This lab has no VM the provider still knows.", r.note].filter(Boolean).join("\n\n");
  } catch (e) {
    answer.textContent = "";
    toastError("Cannot " + action + " this lab: " + e.message);
  } finally {
    button.disabled = false;
    button.textContent = old;
  }
}

function showDialog(sel) {
  const dlg = $(sel);
  if (typeof dlg.showModal === "function") { if (!dlg.open) dlg.showModal(); } else dlg.setAttribute("open", "");
}
function closeDialog(sel) {
  const dlg = $(sel);
  if (typeof dlg.close === "function") dlg.close(); else dlg.removeAttribute("open");
}

// ---- credentials (login, HTTPS) ---------------------------------------------------
// The field tables come from lab-builder-helper (setup_credentials.py's
// PROVIDER_FIELDS / service_kinds()); values are never read back.
// `type`, a credential type such as "scc" or "aws", is preselected in the form, with its kind.
async function openCredentials(type) {
  state.credPreset = typeof type === "string" ? type : "";
  showDialog("#credDialog");
  const lock = serverLock();
  $("#credMsg").textContent = lock;
  $("#credMsg").hidden = !lock;
  $("#credBody").hidden = !!lock;
  if (!lock) await loadCredentials();
}

async function loadCredentials() {
  const tbody = $("#credList");
  tbody.innerHTML = "";
  // What a credential consists of needs no login (names and flags only), so the Provider/Service list is filled first
  // and independently: a failing or unauthorised admin call must not leave the form with nothing to choose from.
  try {
    state.credTypes = await apiGet("credential-types");
  } catch (e) {
    state.credTypes = state.credTypes || {};
  }
  renderCredTypes();
  try {
    state.cred = await adminCall("credentials");
  } catch (e) {
    $("#credMsg").textContent = e.message; $("#credMsg").hidden = false; return;
  }
  $("#credDir").textContent = state.cred.dir;
  if (!state.cred.credentials.length) {
    const tr = el("tr"); const td = el("td", "muted", "No credential is stored yet."); td.colSpan = 4;
    tr.appendChild(td); tbody.appendChild(tr);
  }
  state.cred.credentials.forEach((c) => {
    const tr = el("tr");
    tr.appendChild(el("td", "cred-name", c.file));
    tr.appendChild(el("td", "", (c.kind === "cloud" ? "Cloud account" : c.kind === "service" ? "Service" : "Unknown") + (c.type ? ": " + c.type : "")));
    tr.appendChild(el("td", "", c.encrypted ? "Encrypted" : c.encrypted_fields.length ? "Secrets encrypted"
      : c.plaintext_secrets.length ? "Plaintext secrets" : "No secrets"));
    const act = el("td", "cred-actions");
    if (c.plaintext_secrets.length) {
      const enc = el("button", "btn", "Encrypt…"); enc.type = "button";
      enc.addEventListener("click", () => encryptCredential(c));
      act.appendChild(enc);
    }
    const del = el("button", "btn danger", "Delete"); del.type = "button";
    del.addEventListener("click", () => deleteCredential(c));
    act.appendChild(del);
    tr.appendChild(act);
    tbody.appendChild(tr);
  });
  renderCredTypes();
}

function renderCredTypes() {
  const preset = state.credPreset || "";
  const presetKind = preset && Object.keys(state.credTypes || {}).find((k) => (state.credTypes[k] || {})[preset]);
  if (presetKind) { $("#credKind").value = presetKind; state.credPreset = ""; }
  // A kind no add-on declares: "Other", with its name filled in.
  const newKind = preset && !presetKind && Object.keys(state.credTypes || {}).length ? preset : "";
  if (newKind) { $("#credKind").value = "service"; state.credPreset = ""; }
  const kind = $("#credKind").value;
  const sel = $("#credType");
  const prev = presetKind ? preset : sel.value;
  sel.innerHTML = "";
  Object.keys((state.credTypes || {})[kind] || {}).sort().forEach((t) => sel.appendChild(new Option(t, t)));
  if (kind === "service") sel.appendChild(new Option("Other: a kind no add-on declares", NEW_KIND));
  if (prev && [...sel.options].some((o) => o.value === prev)) sel.value = prev;
  if (newKind) sel.value = NEW_KIND;
  renderCredFields();
  if (newKind) $("#credNewKind").value = newKind;
}

// The #credType value of a service kind no add-on declares; never a kind's name (credential_kinds.new_kind_problems()).
const NEW_KIND = "_new";

// One field row of a new kind: its name and its value, the value never echoed since nothing says which are secret.
function newKindRow() {
  const row = el("div", "cred-grid");
  const name = el("label", "field");
  name.appendChild(el("span", "f-name", "Field name (<kind>_<field>)"));
  const n = el("input");
  n.dataset.credName = "";
  name.appendChild(n);
  const value = el("label", "field");
  value.appendChild(el("span", "f-name", "Value"));
  const v = el("input");
  v.type = "password";
  v.autocomplete = "off";
  value.appendChild(v);
  row.append(name, value);
  return row;
}

function renderNewKind(box) {
  const lab = el("label", "field");
  lab.appendChild(el("span", "f-name", "New kind *"));
  const kind = el("input");
  kind.id = "credNewKind";
  kind.required = true;
  kind.pattern = "[a-z][a-z0-9]*(_[a-z0-9]+)*";
  kind.title = "Lowercase letters and digits, words joined by single underscores";
  lab.appendChild(kind);
  const rows = el("div");
  rows.id = "credNewFields";
  rows.appendChild(newKindRow());
  const more = el("button", "btn", "Add a field");
  more.type = "button";
  more.addEventListener("click", () => rows.appendChild(newKindRow()));
  box.append(lab, rows, more);
}

function renderCredFields() {
  const box = $("#credFields");
  box.innerHTML = "";
  if ($("#credType").value === NEW_KIND) { renderNewKind(box); return; }
  ((((state.credTypes || {})[$("#credKind").value]) || {})[$("#credType").value] || []).forEach((f) => {
    const lab = el("label", "field");
    lab.appendChild(el("span", "f-name", f.name + (f.required ? " *" : "")));
    const inp = el("input");
    inp.type = f.secret ? "password" : "text";
    inp.autocomplete = "off";
    inp.dataset.cred = f.name;
    inp.required = f.required;
    lab.appendChild(inp);
    box.appendChild(lab);
  });
}

// The passphrase in inputs `a` and `b`, or null with a toast when it is too short or they differ.
function passphraseFrom(a, b) {
  const pw = $(a).value;
  if (pw.length < 8) { toast("The passphrase must have at least 8 characters."); return null; }
  if (pw !== $(b).value) { toast("The passphrases differ."); return null; }
  return pw;
}

async function addCredential() {
  const fields = {};
  const custom = $("#credType").value === NEW_KIND;
  document.querySelectorAll("#credFields [data-cred]").forEach((i) => { if (i.value !== "") fields[i.dataset.cred] = i.value; });
  document.querySelectorAll("#credNewFields [data-cred-name]").forEach((n) => {
    const value = n.closest(".cred-grid").querySelector("input[type=password]").value;
    if (n.value.trim() !== "" && value !== "") fields[n.value.trim()] = value;
  });
  const encrypt = $("#credEncrypt").checked;
  const passphrase = encrypt ? passphraseFrom("#credPass", "#credPass2") : null;
  if (encrypt && passphrase === null) return;
  try {
    const r = await adminCall("credentials-add", {
      kind: $("#credKind").value, type: custom ? $("#credNewKind").value.trim() : $("#credType").value,
      account: $("#credAccount").value.trim(), fields, passphrase, custom,
    });
    toast("Saved " + r.file);
    ["#credAccount", "#credPass", "#credPass2"].forEach((s) => { $(s).value = ""; });
    renderCredFields();
    loadCredentials();
  } catch (e) { toastError("Not saved: " + e.message); }
}

async function encryptCredential(c) {
  const pw = window.prompt("Passphrase for " + c.name + ".encrypted.yaml (at least 8 characters). It encrypts "
    + c.plaintext_secrets.join(", ") + "; " + c.file + " is kept until you delete it.");
  if (pw === null) return;
  if (pw.length < 8) { toast("The passphrase must have at least 8 characters."); return; }
  if (window.prompt("Type the passphrase again") !== pw) { toast("The passphrases differ."); return; }
  try {
    const r = await adminCall("credentials-encrypt", { file: c.file, passphrase: pw });
    toast("Wrote " + r.file + ". Delete " + c.file + " once you have checked it.");
    loadCredentials();
  } catch (e) { toastError("Not encrypted: " + e.message); }
}

async function deleteCredential(c) {
  if (!window.confirm("Delete " + c.file + "? Labs that use it stop working.")) return;
  try {
    await adminCall("credentials-delete", { file: c.file });
    toast("Deleted " + c.file);
    loadCredentials();
  } catch (e) { toastError("Not deleted: " + e.message); }
}

// ---- Create lab (login, HTTPS) ----------------------------------------------------
// What the lab creates, for the confirmation.
function labSummary(lab) {
  const nodes = Object.keys(lab.nodes || {});
  const clusters = Object.keys(lab.kclusters || {});
  const backends = new Set(nodes.map((n) => (lab.nodes[n].backend || (lab.common || {}).backend || "libvirt")));
  const lines = [nodes.length + " VM" + (nodes.length === 1 ? "" : "s") + (nodes.length ? ": " + nodes.join(", ") : "")];
  if (clusters.length) lines.push(clusters.length + " Kubernetes cluster" + (clusters.length === 1 ? "" : "s") + ": " + clusters.join(", "));
  if (backends.size) lines.push("On: " + [...backends].join(", "));
  return lines.join("\n");
}

// `example` set (the Examples dialog's Launch) creates that example lab by name, server-side: nothing is saved
// here, and the server materialises it for the run and removes it afterwards.
// Which stored credentials a lab actually names: every value in it that matches a credential the server listed.
// Matching on the listed names rather than on a list of field names here means a cloud_account, an add-on's
// service account (scc_account and the like) and anything added later are all found without this knowing
// which fields those are.
function labCredentials(lab, listed) {
  const names = new Set((listed || []).map((c) => c.name));
  const used = new Set();
  const walk = (value) => {
    if (typeof value === "string") {
      if (names.has(value)) used.add(value);
    } else if (Array.isArray(value)) {
      value.forEach(walk);
    } else if (value && typeof value === "object") {
      Object.keys(value).forEach((k) => walk(value[k]));
    }
  };
  walk(lab);
  return (listed || []).filter((c) => used.has(c.name));
}

// A credential is locked when the whole file is encrypted or any of its fields is: either way the run cannot read
// it without the passphrase.
function credentialLocked(credential) {
  return Boolean(credential.encrypted) || ((credential.encrypted_fields || []).length > 0);
}

// Ask for the passphrase only where it is needed. The credentials list carries each file's encryption flags, so
// whether this lab needs one is a fact to read, not a question to put to the operator. A list that cannot be read
// (no login yet, helper unreachable) falls back to offering the field, since refusing to ask would be the one
// answer that cannot be corrected later.
async function setCreatePassphrase(definition) {
  const row = $("#createPassRow");
  const field = $("#createPass");
  const note = $("#createPassNote");
  const offer = (text) => {
    row.hidden = false;
    field.required = false;
    field.placeholder = "";
    note.textContent = text;
  };
  let listed;
  try {
    listed = (await adminCall("credentials")).credentials || [];
  } catch (e) {
    offer("Type the passphrase if this lab's credentials are encrypted. It is handed to this one run and to "
          + "nothing else: never saved, logged or shown again.");
    return;
  }
  if (!definition) {
    offer("Type the passphrase if this lab's credentials are encrypted. It is handed to this one run and to "
          + "nothing else: never saved, logged or shown again.");
    return;
  }
  const locked = labCredentials(definition, listed).filter(credentialLocked);
  row.hidden = !locked.length;
  field.required = locked.length > 0;
  if (locked.length) {
    field.placeholder = "required";
    note.textContent = "Needed to decrypt " + locked.map((c) => c.name).join(", ")
      + ". It is handed to this one run and to nothing else: never saved, logged or shown again.";
  }
}

// Create lab for the canvas's lab: its Validate first, since a lab the preflight refuses would only fail on the
// server. The report stays on the canvas, and a credential the store lacks opens Credentials.
async function createLab() {
  if ($("#createBtn").disabled) return;
  fillCanvasDomain();
  if (!(await validateLab(true))) return;
  await openCreate();
}

async function openCreate(example) {
  if (!example && $("#createBtn").disabled) return;
  if (!example) fillCanvasDomain();
  state.createExample = example || "";
  const name = example || ($("#labName").value.trim() || "lab").replace(/\.json$/, "");
  $("#createExampleNote").hidden = !example;
  $("#createSaveNote").hidden = !!example;
  $("#createTitle").textContent = name;
  $("#createSummary").textContent = labSummary(state.lab);
  $("#createConfirm").hidden = false;
  $("#createJob").hidden = true;
  $("#createGo").hidden = false;
  $("#createPass").value = "";
  $("#createMsg").hidden = true;
  $("#jobStatusLink").hidden = true;
  $("#jobSecrets").hidden = true;
  $("#createPassRow").hidden = true;
  showDialog("#createDialog");

  // An example is created by name, so its definition is not the one on the canvas: it is read from the public
  // examples API to see which credentials it names.
  let definition = state.lab;
  if (example) {
    try {
      definition = await apiGet("example", { name: example });
    } catch (e) {
      definition = null;
    }
  }
  await setCreatePassphrase(definition);

  // A lab already being created cannot be started again, and the server says so only after the password has been
  // typed and Create pressed. Showing its running job instead is the useful answer to a second Create.
  try {
    const labId = example || name + ".json";
    const running = (await adminCall("jobs")).jobs
      .find((job) => job.lab === labId && job.state === "running");
    if (running) {
      $("#createConfirm").hidden = true;
      $("#createGo").hidden = true;
      $("#createJob").hidden = false;
      // job_state() rebuilds status_url/qr_svg from the job's own stored token whenever one exists, so
      // reopening Create for an already-running job shows the same link/QR as the original create did,
      // not just on that one first call.
      showStatusLink(running.status_url, running.qr_svg);
      watchJob(running.job || running.id);
    }
  } catch (e) { /* the jobs list is a courtesy here: startCreate() reports anything that matters */ }
}

async function startCreate() {
  const example = state.createExample || "";
  const filename = ($("#labName").value.trim() || "lab").replace(/\.json$/, "");
  $("#createMsg").hidden = true;
  try {
    // An example is built by name on the server, so there is nothing to save; a lab of your own is saved first,
    // because that saved file is what the run reads.
    if (!example) await adminCall("save", { filename, config: state.lab });
    // The passphrase goes to this one request and is dropped straight away: it is never kept in state.
    const passphrase = $("#createPass").value;
    $("#createPass").value = "";
    const r = await adminCall("create", example
      ? { example, keep: $("#createKeep").checked, passphrase }
      : { filename: filename + ".json", keep: $("#createKeep").checked, passphrase });
    $("#createConfirm").hidden = true;
    $("#createGo").hidden = true;
    $("#createJob").hidden = false;
    showStatusLink(r.status_url, r.qr_svg);
    watchJob(r.job);
  } catch (e) {
    // In the dialog, where the reader is looking, as well as in a toast: a failure here is the end of what they
    // were trying to do, not a passing note.
    const msg = $("#createMsg");
    msg.textContent = "The lab was not started: " + e.message;
    msg.hidden = false;
    toastError("The lab was not started: " + e.message);
  }
}

// Shows the public status link + QR code: from "create"'s own answer the first time, or rebuilt by
// job_state() from the job's own stored token when openCreate() resumes an already-running job (see
// lab_builder_helper.py's job_state()) — either way just whatever url/qrSvg the caller already has.
function showStatusLink(url, qrSvg) {
  const box = $("#jobStatusLink");
  if (!url) { box.hidden = true; return; }
  $("#jobStatusUrl").href = url;
  $("#jobStatusUrl").textContent = url;
  $("#jobStatusQr").innerHTML = qrSvg || "";
  box.hidden = false;
}

// Polls job `id` every 3 s and shows its state and log until it ends.
async function watchJob(id) {
  clearTimeout(watchJob._t);
  try {
    const j = await adminCall("job", undefined, { id });
    const st = $("#jobState");
    st.textContent = j.state === "running" ? "Creating… (job " + id + ")"
      : j.state === "done" ? "Created. setup_lab.py finished." : "Failed: setup_lab.py exited with " + (j.rc == null ? "no status" : j.rc) + ".";
    st.className = "job-state " + j.state;
    const log = $("#jobLog");
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.innerHTML = ansiToHtml(j.log || "");
    if (atEnd) log.scrollTop = log.scrollHeight;
    if (j.state === "running") watchJob._t = setTimeout(() => watchJob(id), 3000);
    else showJobSecrets(id);
  } catch (e) { $("#jobState").textContent = "Cannot read the job: " + e.message; }
}

// The passwords and keys job `id`'s lab generated, which the server gives only to the user who created it; nothing
// is shown when there are none or the server refuses.
async function showJobSecrets(id) {
  const box = $("#jobSecrets");
  const list = $("#jobSecretList");
  list.innerHTML = "";
  box.hidden = true;
  let secrets = {};
  try { secrets = (await adminCall("lab-secrets", undefined, { id })).secrets || {}; } catch (e) { return; }
  Object.keys(secrets).sort().forEach((label) => {
    list.appendChild(el("dt", "", label));
    list.appendChild(el("dd", "", secrets[label]));
  });
  box.hidden = !list.childElementCount;
}

// ---- wire up ---------------------------------------------------------------
window.addEventListener("DOMContentLoaded", () => {
  // Restore whatever was being edited before the last refresh (see persistDraft()/renderCanvas()).
  const draft = readDraft(DRAFT_KEY);
  let restoredOnLoad = false;
  if (draft && draft.model && !isModelEmpty(draft.model)) {
    try { state.model = Object.assign({}, EMPTY_MODEL, draft.model); restoredOnLoad = true; } catch (e) { /* corrupt draft: start empty */ }
  }
  updateRestoreAvailability();
  const startFreshBtn = $("#startFreshBtn"), restoreBtn = $("#restoreBtn");
  if (startFreshBtn) startFreshBtn.addEventListener("click", startFresh);
  if (restoreBtn) restoreBtn.addEventListener("click", restoreDraft);

  $("#filter").addEventListener("input", (e) => renderPalette(e.target.value));
  $("#facetFilter").addEventListener("change", () => renderPalette($("#filter").value || ""));
  if ($("#simplifyBtn")) $("#simplifyBtn").addEventListener("click", openWizard);
  if ($("#wizardClose")) $("#wizardClose").addEventListener("click", closeWizard);
  if ($("#wizardBack")) $("#wizardBack").addEventListener("click", wizardStepBack);
  if ($("#wizardNext")) $("#wizardNext").addEventListener("click", wizardStepNext);
  if ($("#wizardOpen")) $("#wizardOpen").addEventListener("click", wizardToCanvas);
  if ($("#wizardCreate")) $("#wizardCreate").addEventListener("click", wizardCreate);
  if ($("#wizardDownload")) {
    $("#wizardDownload").addEventListener("click", () => downloadLab(wiz.config, wizardLabName()));
  }
  if ($("#wizardSave")) $("#wizardSave").addEventListener("click", () => saveLab(wiz.config, wizardLabName()));
  $("#validateBtn").addEventListener("click", validateLab);
  $("#downloadBtn").addEventListener("click", () => downloadLab());
  $("#saveBtn").addEventListener("click", () => saveLab());
  $("#examplesBtn").addEventListener("click", openExamplesDialog);
  $("#examplesClose").addEventListener("click", () => closeDialog("#examplesDialog"));
  $("#savedBtn").addEventListener("click", openSavedDialog);
  $("#savedClose").addEventListener("click", () => closeDialog("#savedDialog"));
  $("#credBtn").addEventListener("click", openCredentials);
  $("#credClose").addEventListener("click", () => closeDialog("#credDialog"));
  $("#credKind").addEventListener("change", renderCredTypes);
  $("#credType").addEventListener("change", renderCredFields);
  $("#credEncrypt").addEventListener("change", (e) => { $("#credPassBox").hidden = !e.target.checked; });
  $("#credAddForm").addEventListener("submit", (e) => { e.preventDefault(); addCredential(); });
  $("#createBtn").addEventListener("click", createLab);
  $("#createGo").addEventListener("click", startCreate);
  $("#createClose").addEventListener("click", () => { clearTimeout(watchJob._t); closeDialog("#createDialog"); });
  $("#refreshImagesBtn").addEventListener("click", refreshImages);
  $("#editorImages").addEventListener("click", refreshImages);
  $("#viewTabJson").addEventListener("click", () => switchLabView("json"));
  $("#viewTabDiagram").addEventListener("click", () => switchLabView("diagram"));
  $("#labPreview").addEventListener("input", labTextChanged);
  $("#openBtn").addEventListener("click", () => $("#openFile").click());
  $("#openFile").addEventListener("change", (e) => { openLabFile(e.target.files[0]); e.target.value = ""; });

  // editor dialog
  $("#editorApply").addEventListener("click", applyEditor);
  $("#editorCancel").addEventListener("click", closeEditor);
  $("#editorRemove").addEventListener("click", () => { const id = state.editing; closeEditor(); if (id && id !== "common") removeItem(id); });
  $("#schemaForm").addEventListener("submit", (e) => { e.preventDefault(); applyEditor(); });
  $("#editor").addEventListener("close", () => { state.editing = null; });
  $("#canvas").addEventListener("click", () => selectBlock("common"));

  // "Required only" — hides every non-required field via CSS on the form
  // element itself, so it stays in effect across editor opens. Preference
  // remembered per-browser.
  const requiredOnlyToggle = $("#requiredOnlyToggle");
  let requiredOnly = false;
  try { requiredOnly = localStorage.getItem("labbuilder.requiredOnly") === "1"; } catch (e) { /* ignore */ }
  requiredOnlyToggle.checked = requiredOnly;
  $("#schemaForm").classList.toggle("hide-optional", requiredOnly);
  requiredOnlyToggle.addEventListener("change", (e) => {
    $("#schemaForm").classList.toggle("hide-optional", e.target.checked);
    try { localStorage.setItem("labbuilder.requiredOnly", e.target.checked ? "1" : "0"); } catch (err) { /* ignore */ }
  });

  if (window.LAB_STATIC) { $("#credBtn").disabled = true; $("#credBtn").title = serverLock(); }
  const embed = embedOrigin(location.search, window.parent !== window);
  if (embed) setupEmbed(embed);
  renderCanvas();
  refreshLab();
  if (restoredOnLoad) preloadMissingSchemas();
  if (!window.LAB_STATIC) apiGet("auth").then((a) => { state.auth = a; renderIssues(); }).catch(() => { /* older server */ });
  loadComponents().then(applyUrlParams)
    .catch((e) => { $("#countNum").textContent = "!"; toastError("Load error: " + e.message); });
  loadBase().then(() => { renderCanvas(); renderIssues(); }).catch(() => { /* shown on first edit */ });
  loadStatus();
});

// Re-theme the diagram when the user switches light/dark from the toggle.
document.addEventListener("themechange", () => {
  mermaidReady = false;
  const tab = document.getElementById("viewTabDiagram");
  if (tab && tab.classList.contains("active")) tab.click();
});
