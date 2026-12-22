(() => {
  "use strict";

  const state = {
    apps: [],
    favourites: new Set(),
    view: "repo",
    selected: new Set(),
    expanded: new Set(),
    filter: "all",
    sort: "name_asc",
    search: "",
    adminOn: false,
    authRequired: false,
    adminUnlocked: false,
    backupExists: false,
    obtDefaults: null,
    currentObtModal: null,
    pendingDeleteFolder: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function fmtBytes(n) {
    if (!n || n <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    let v = n;
    while (v >= 1024 && i < units.length - 1) {
      v /= 1024;
      i++;
    }
    return `${v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
  }

  function fmtDate(iso) {
    if (!iso) return "–";
    return iso.replace("T", " ").replace(/\+\d\d:\d\d$/, "");
  }

  function fmtDateParts(iso) {
    if (!iso) return { date: "–", time: "", full: "" };
    const clean = fmtDate(iso);
    const [date, time = ""] = clean.split(" ");
    return { date, time: time.slice(0, 5), full: clean };
  }

  function toast(msg, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("toasts").appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {}
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {}
    ta.remove();
    return ok;
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) {
      let detail = `${res.status} ${res.statusText}`;
      try {
        const j = await res.json();
        if (j.detail) detail = j.detail;
      } catch {}
      throw new Error(detail);
    }
    return res.json();
  }

  // -------------------------------------------------------------------------
  // Status & Admin mode
  // -------------------------------------------------------------------------

  async function loadStatus() {
    const s = await api("/api/status");
    $("stat-apps").textContent = s.counts.apps;
    $("stat-apks").textContent = s.counts.apks;
    $("stat-repo-size").textContent = fmtBytes(s.sizes.repo);
    $("stat-disk-free").textContent = fmtBytes(s.disk.free);
    $("stat-inbox").textContent = s.counts.inbox;
    $("stat-quar").textContent = s.counts.quarantine;
    $("stat-trash").textContent = s.counts.trash;

    $("pill-quar").classList.toggle("hidden", s.counts.quarantine === 0);
    $("pill-trash").classList.toggle("hidden", s.counts.trash === 0);
    $("badge-quar").textContent = s.counts.quarantine;
    $("badge-quar").classList.toggle("hidden", s.counts.quarantine === 0);
    $("badge-trash").textContent = s.counts.trash;
    $("badge-trash").classList.toggle("hidden", s.counts.trash === 0);

    state.backupExists = s.backup_exists;
    $("backup-note").classList.toggle("hidden", !s.backup_exists);
    state.authRequired = s.auth_required;
    state.adminUnlocked = s.admin_unlocked;
    state.favourites = new Set(s.favourites || []);
    updateFavBadge();

    if (!state.obtDefaults) {
      state.obtDefaults = s.obtainium;
      $("obt-base-url").value = s.obtainium.base_url || "";
      populateObtainiumSettingsUI(s.obtainium.additional_settings || {});
      if (s.obtainium.has_env_auth) {
        $("env-auth-row").classList.remove("hidden");
        $("env-auth-user").textContent = s.obtainium.env_auth_user;
        $("obt-use-env-auth").checked = true;
      }
    } else {
      state.obtDefaults = s.obtainium;
    }
    syncAdminUI();
  }

  function isAdminActive() {
    return state.adminOn && (!state.authRequired || state.adminUnlocked);
  }

  function syncObtainiumAdminState() {
    const active = isAdminActive();
    const badge = $("obt-lock-badge");
    badge.textContent = active ? "Editable (Admin ON)" : "Locked";
    badge.classList.toggle("unlocked", active);
    $("obt-lock-note").classList.toggle("hidden", active);
    $("btn-obt-save").disabled = !active;
    $("btn-obt-default").disabled = !active;
    $("btn-obt-preset").disabled = !active;
    $("btn-obt-add-field").disabled = !active;
    document.querySelectorAll(".obt-global-input").forEach((el) => {
      el.disabled = !active;
    });
    $("obt-custom-fields").querySelectorAll("input, select, button").forEach((el) => {
      el.disabled = !active;
    });
    $("obt-settings").readOnly = !active;
  }

  function syncAdminUI() {
    const active = isAdminActive();
    $("btn-admin-toggle").classList.toggle("active", active);
    $("admin-label").textContent = active ? "Admin: ON" : "Admin: OFF";
    $("admin-banner").classList.toggle("hidden", !active);
    $("btn-empty-trash").classList.toggle("hidden", !active);
    syncObtainiumAdminState();
    renderApps();
  }

  async function toggleAdmin() {
    if (state.adminOn) {
      state.adminOn = false;
      if (state.authRequired) {
        await api("/api/admin/lock", { method: "POST" }).catch(() => {});
        state.adminUnlocked = false;
      }
      syncAdminUI();
      toast("Admin Mode turned OFF (read-only)");
      return;
    }
    if (state.authRequired && !state.adminUnlocked) {
      $("admin-password-input").value = "";
      $("modal-password").classList.remove("hidden");
      setTimeout(() => $("admin-password-input").focus(), 50);
      return;
    }
    state.adminOn = true;
    syncAdminUI();
    toast("Admin Mode turned ON — deletions move to Trash", "ok");
  }

  async function submitAdminPassword() {
    const password = $("admin-password-input").value;
    try {
      await api("/api/admin/unlock", {
        method: "POST",
        body: JSON.stringify({ password }),
      });
      state.adminUnlocked = true;
      state.adminOn = true;
      $("modal-password").classList.add("hidden");
      syncAdminUI();
      toast("Admin Mode unlocked", "ok");
    } catch (e) {
      toast(e.message, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Repo list, filter, sort & selection
  // -------------------------------------------------------------------------

  async function loadApps() {
    const data = await api("/api/apps");
    state.apps = data.apps || [];
    const existing = new Set(state.apps.map((a) => a.folder));
    for (const f of [...state.selected]) {
      if (!existing.has(f)) state.selected.delete(f);
    }
    updateFavBadge();
    renderApps();
    updateSelectionUI();
  }

  function updateFavBadge() {
    const count = state.apps.length
      ? state.apps.filter((a) => state.favourites.has(a.folder)).length
      : state.favourites.size;
    $("badge-favs").textContent = count;
    $("badge-favs").classList.toggle("hidden", count === 0);
  }

  function filteredApps() {
    const q = state.search.trim().toLowerCase();
    let list = state.apps.filter((a) => {
      if (state.view === "favourites" && !state.favourites.has(a.folder)) return false;
      if (state.filter === "selected" && !state.selected.has(a.folder)) return false;
      if (state.filter === "multi" && a.version_count < 2) return false;
      if (state.filter === "unmapped" && a.mapped) return false;
      if (!q) return true;
      const hay = [
        a.name,
        a.folder,
        a.folder_display_name || "",
        a.package,
        a.latest_version,
        ...(a.latest_tags || []),
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });

    list.sort((a, b) => {
      switch (state.sort) {
        case "name_desc":
          return b.name.localeCompare(a.name);
        case "mtime_desc":
          return (b.latest_mtime || 0) - (a.latest_mtime || 0);
        case "size_desc":
          return (b.total_size || 0) - (a.total_size || 0);
        case "versions_desc":
          return b.version_count - a.version_count || a.name.localeCompare(b.name);
        default:
          return a.name.localeCompare(b.name);
      }
    });
    return list;
  }

  function renderApps() {
    const tbody = $("apps-tbody");
    const list = filteredApps();
    $("visible-count").textContent = list.length;

    const allVisSelected = list.length > 0 && list.every((a) => state.selected.has(a.folder));
    $("select-visible").checked = allVisSelected;

    if (!list.length) {
      const msg =
        state.view === "favourites" && state.favourites.size === 0
          ? "No favourites yet. Select apps in the Repo tab and click Add to Favourites."
          : "No matching apps found.";
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">${msg}</td></tr>`;
      return;
    }

    const admin = state.adminOn && (!state.authRequired || state.adminUnlocked);
    const rows = [];
    for (const a of list) {
      const checked = state.selected.has(a.folder) ? "checked" : "";
      const isExp = state.expanded.has(a.folder);
      const tagsHtml = (a.latest_tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
      const extTag =
        a.latest_ext && a.latest_ext !== ".apk"
          ? `<span class="tag type-apk">${esc(a.latest_ext.slice(1).toUpperCase())}</span>`
          : "";
      const unmappedTag = a.mapped ? "" : `<span class="tag unmapped">unmapped</span>`;
      const verText = a.latest_version
        ? `<div class="ver-wrap"><span class="mono">${esc(a.latest_version)}</span><span class="muted-text" style="margin:0;font-size:12px;">b${a.latest_code}</span>${extTag}${tagsHtml}</div>`
        : `<span class="muted-text">none</span>`;
      const dp = fmtDateParts(a.latest_mtime_iso);

      rows.push(`
        <tr data-folder="${esc(a.folder)}">
          <td class="col-check cell-check">
            <input type="checkbox" class="row-check" data-folder="${esc(a.folder)}" ${checked} />
          </td>
          <td class="cell-app">
            <div class="app-name toggle-expand" data-folder="${esc(a.folder)}" title="${esc(a.name)} (${esc(a.folder)})">${esc(a.name)} ${unmappedTag}</div>
          </td>
          <td class="pkg-cell mono muted-text cell-pkg" data-pkg="${esc(a.package || "")}" title="${esc(a.package ? `${a.package} (click to copy)` : "Unmapped")}">${esc(a.package || "—")}</td>
          <td class="cell-ver">${verText}</td>
          <td class="col-num cell-files" data-label="Files">${a.version_count}</td>
          <td class="col-num cell-size" data-label="Size">${fmtBytes(a.total_size)}</td>
          <td class="cell-date" title="${esc(dp.full)}">
            <div class="date-main">${esc(dp.date)}</div>
            ${dp.time ? `<div class="date-time">${esc(dp.time)}</div>` : ""}
          </td>
          <td class="col-actions sticky-actions cell-actions">
            <div class="btn-row" style="justify-content:flex-end;flex-wrap:nowrap;">
              <button class="btn btn-ghost btn-xs btn-app-obt" data-folder="${esc(a.folder)}">Obtainium</button>
              ${
                admin
                  ? `<button class="btn btn-danger btn-xs btn-app-del" data-folder="${esc(a.folder)}" data-count="${a.version_count}">Delete</button>`
                  : ""
              }
            </div>
          </td>
        </tr>
      `);

      if (isExp) {
        const base = $("obt-base-url").value.trim().replace(/\/+$/, "");
        const folderUrl = base ? `${base}/${encodeURIComponent(a.folder)}/` : "";
        const verItems = a.versions
          .map((v) => {
            const href = base
              ? `${folderUrl}${encodeURIComponent(v.filename)}`
              : `/dl/${encodeURIComponent(a.folder)}/${encodeURIComponent(v.filename)}`;
            return `
            <div class="version-item">
              <div>
                <a class="apk-link mono" href="${esc(href)}" target="_blank" rel="noopener">${esc(v.filename)}</a>
                <div class="version-meta">
                  <span>v${esc(v.version_name)} (build ${v.version_code})</span>
                  <span>${fmtBytes(v.size)}</span>
                  <span>${fmtDate(v.mtime_iso)}</span>
                  ${v.min_sdk || v.target_sdk ? `<span class="tag">SDK ${esc(v.min_sdk || "?")}→${esc(v.target_sdk || "?")}</span>` : ""}
                  ${(v.abis || []).length ? `<span class="tag">${esc(v.abis.join(", "))}</span>` : ""}
                  ${v.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join("")}
                </div>
              </div>
              ${
                admin
                  ? `<button class="btn btn-danger btn-xs btn-ver-del" data-folder="${esc(a.folder)}" data-file="${esc(v.filename)}">Delete APK</button>`
                  : ""
              }
            </div>`;
          })
          .join("");
        const folderHtml = folderUrl
          ? `<a class="apk-link" href="${esc(folderUrl)}" target="_blank" rel="noopener">${esc(a.folder)}</a>`
          : `<strong>${esc(a.folder)}</strong>`;
        rows.push(`
          <tr class="detail-row">
            <td colspan="8">
              <div class="detail-pkg mono">Package: <strong>${esc(a.package || "unmapped")}</strong> &nbsp;|&nbsp; Folder: ${folderHtml}</div>
              <div class="version-list">${verItems || '<span class="muted-text">No APK files.</span>'}</div>
            </td>
          </tr>
        `);
      }
    }
    tbody.innerHTML = rows.join("");
  }

  function updateSelectionUI() {
    const n = state.selected.size;
    $("selected-count").textContent = n;
    $("bar-fav-action").disabled = n === 0;
    $("bar-fav-action").textContent =
      state.view === "favourites" ? "Remove from Favourites" : "Add to Favourites";
    $("bar-export-combined").disabled = n === 0;
    $("bar-export-zip").disabled = n === 0;
    $("bar-clear-sel").disabled = n === 0;
    $("obt-export-summary").textContent = n === 0 ? `ALL (${state.apps.length} apps)` : `${n} selected app${n === 1 ? "" : "s"}`;
  }

  async function applyFavouriteAction() {
    const folders = [...state.selected];
    if (!folders.length) return;
    const action = state.view === "favourites" ? "remove" : "add";
    try {
      const res = await api("/api/favourites", {
        method: "POST",
        body: JSON.stringify({ folders, action }),
      });
      state.favourites = new Set(res.favourites || []);
      if (action === "remove") {
        folders.forEach((f) => state.selected.delete(f));
        toast(`Removed ${folders.length} from Favourites`, "ok");
      } else {
        toast(`Added ${folders.length} to Favourites`, "ok");
      }
      updateFavBadge();
      renderApps();
      updateSelectionUI();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Obtainium exports & modal
  // -------------------------------------------------------------------------

  function detectCustomType(val) {
    if (typeof val === "boolean") return "boolean";
    if (typeof val === "number") return "number";
    if (typeof val === "string") return "string";
    return "json";
  }

  function createCustomValueControl(type, value) {
    if (type === "boolean") {
      const sel = document.createElement("select");
      sel.className = "input custom-val";
      sel.innerHTML = `<option value="true">true</option><option value="false">false</option>`;
      sel.value = value === false || value === "false" ? "false" : "true";
      return sel;
    }
    const inp = document.createElement("input");
    inp.type = type === "number" ? "number" : "text";
    if (type === "number") inp.step = "any";
    inp.className = "input mono custom-val";
    inp.placeholder = type === "json" ? "JSON value" : type === "number" ? "0" : "value";
    inp.autocomplete = "off";
    inp.spellcheck = false;
    inp.value =
      type === "json"
        ? typeof value === "string"
          ? value
          : JSON.stringify(value)
        : value === undefined || value === null
        ? ""
        : String(value);
    return inp;
  }

  function syncCustomEmptyHint() {
    const hasRows = $("obt-custom-fields").children.length > 0;
    $("obt-custom-empty").classList.toggle("hidden", hasRows);
  }

  function addCustomFieldRow(key = "", value = "", forcedType = null) {
    const type = forcedType || detectCustomType(value);
    const row = document.createElement("div");
    row.className = "obt-custom-row";

    const keyInput = document.createElement("input");
    keyInput.type = "text";
    keyInput.className = "input mono custom-key";
    keyInput.placeholder = "key (e.g. useVersionCodeAsOSVersion)";
    keyInput.autocomplete = "off";
    keyInput.spellcheck = false;
    keyInput.value = key;

    const typeSel = document.createElement("select");
    typeSel.className = "input custom-type";
    typeSel.innerHTML =
      `<option value="string">string</option>` +
      `<option value="boolean">boolean</option>` +
      `<option value="number">number</option>` +
      `<option value="json">json</option>`;
    typeSel.value = type;

    const valCtrl = createCustomValueControl(type, value);

    const rmBtn = document.createElement("button");
    rmBtn.type = "button";
    rmBtn.className = "btn btn-ghost btn-xs btn-remove-field";
    rmBtn.title = "Remove field";
    rmBtn.setAttribute("aria-label", "Remove field");
    rmBtn.textContent = "Remove";

    row.append(keyInput, typeSel, valCtrl, rmBtn);
    $("obt-custom-fields").appendChild(row);
    syncCustomEmptyHint();
    syncObtainiumAdminState();
    return row;
  }

  function validateRegexField() {
    const val = $("obt-field-regex").value;
    const errEl = $("obt-regex-error");
    if (!val) {
      errEl.textContent = "";
      errEl.classList.add("hidden");
      return true;
    }
    try {
      new RegExp(val);
      errEl.textContent = "";
      errEl.classList.add("hidden");
      return true;
    } catch (e) {
      errEl.textContent = `Invalid regex: ${e.message}`;
      errEl.classList.remove("hidden");
      return false;
    }
  }

  function populateObtainiumSettingsUI(settingsObj, opts = {}) {
    const updateRaw = opts.updateRaw !== false;
    const src = settingsObj && typeof settingsObj === "object" && !Array.isArray(settingsObj) ? settingsObj : {};

    $("obt-field-regex").value = "";
    $("obt-field-group").value = "";
    $("obt-field-vss").value = "";
    $("obt-field-vdet").value = "";
    $("obt-field-samever").value = "";
    $("obt-field-sort").value = "";
    $("obt-custom-fields").innerHTML = "";

    const customEntries = [];
    for (const [k, v] of Object.entries(src)) {
      if (k === "requestHeader") continue;
      if (k === "versionExtractionRegEx" && typeof v === "string") {
        $("obt-field-regex").value = v;
      } else if (k === "matchGroupToUse" && typeof v === "string") {
        $("obt-field-group").value = v;
      } else if (k === "versionStringSource" && typeof v === "string") {
        $("obt-field-vss").value = v;
      } else if (k === "versionDetection") {
        if (v === "auto") $("obt-field-vdet").value = "str:auto";
        else if (v === true) $("obt-field-vdet").value = "bool:true";
        else if (v === false) $("obt-field-vdet").value = "bool:false";
        else customEntries.push([k, v]);
      } else if (k === "treatNewAssetSameVersionAsUpdate" && (v === "on" || v === "off")) {
        $("obt-field-samever").value = v;
      } else if (k === "sortByLastLinkSegment" && typeof v === "boolean") {
        $("obt-field-sort").value = v ? "true" : "false";
      } else {
        customEntries.push([k, v]);
      }
    }

    for (const [k, v] of customEntries) {
      addCustomFieldRow(k, v);
    }
    syncCustomEmptyHint();
    validateRegexField();
    $("obt-raw-error").textContent = "";
    $("obt-raw-error").classList.add("hidden");

    if (updateRaw) {
      const clean = { ...src };
      delete clean.requestHeader;
      $("obt-settings").value = JSON.stringify(clean, null, 2);
    }
    syncObtainiumAdminState();
  }

  function buildAdditionalSettingsFromUI() {
    const out = {};
    const regex = $("obt-field-regex").value;
    const group = $("obt-field-group").value;
    const vss = $("obt-field-vss").value.trim();
    const vdet = $("obt-field-vdet").value;
    const samever = $("obt-field-samever").value;
    const sort = $("obt-field-sort").value;

    if (sort === "true") out.sortByLastLinkSegment = true;
    else if (sort === "false") out.sortByLastLinkSegment = false;
    if (vss) out.versionStringSource = vss;
    if (regex) out.versionExtractionRegEx = regex;
    if (group) out.matchGroupToUse = group;
    if (vdet === "str:auto") out.versionDetection = "auto";
    else if (vdet === "bool:true") out.versionDetection = true;
    else if (vdet === "bool:false") out.versionDetection = false;
    if (samever) out.treatNewAssetSameVersionAsUpdate = samever;

    const rows = $("obt-custom-fields").querySelectorAll(".obt-custom-row");
    for (const row of rows) {
      const key = row.querySelector(".custom-key").value.trim();
      if (!key) continue;
      if (key === "requestHeader") continue;
      const type = row.querySelector(".custom-type").value;
      const rawVal = row.querySelector(".custom-val").value;
      if (Object.prototype.hasOwnProperty.call(out, key)) {
        throw new Error(`Duplicate field key "${key}"`);
      }
      if (type === "boolean") {
        out[key] = rawVal === "true";
      } else if (type === "number") {
        if (rawVal.trim() === "" || Number.isNaN(Number(rawVal))) {
          throw new Error(`Field "${key}" must be a valid number`);
        }
        out[key] = Number(rawVal);
      } else if (type === "json") {
        try {
          out[key] = JSON.parse(rawVal);
        } catch (e) {
          throw new Error(`Field "${key}" has invalid JSON: ${e.message}`);
        }
      } else {
        out[key] = rawVal;
      }
    }
    return out;
  }

  function syncRawFromStructured() {
    validateRegexField();
    const errEl = $("obt-raw-error");
    try {
      const obj = buildAdditionalSettingsFromUI();
      $("obt-settings").value = JSON.stringify(obj, null, 2);
      errEl.textContent = "";
      errEl.classList.add("hidden");
    } catch (e) {
      errEl.textContent = e.message;
      errEl.classList.remove("hidden");
    }
  }

  function syncStructuredFromRaw() {
    const errEl = $("obt-raw-error");
    try {
      const parsed = parseAdditionalSettingsFromUI();
      errEl.textContent = "";
      errEl.classList.add("hidden");
      populateObtainiumSettingsUI(parsed, { updateRaw: false });
    } catch (e) {
      errEl.textContent = `Invalid JSON: ${e.message}`;
      errEl.classList.remove("hidden");
    }
  }

  function parseAdditionalSettingsFromUI() {
    const raw = $("obt-settings").value.trim();
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("additionalSettings must be a JSON object");
    }
    return parsed;
  }

  async function downloadObtainiumExport(mode, foldersOverride = null) {
    let additionalSettings;
    try {
      additionalSettings = parseAdditionalSettingsFromUI();
    } catch (e) {
      toast(`Invalid additionalSettings JSON: ${e.message}`, "error");
      return;
    }

    const folders = foldersOverride !== null ? foldersOverride : [...state.selected];
    const payload = {
      folders,
      base_url: $("obt-base-url").value.trim(),
      auth_user: $("obt-auth-user").value,
      auth_pass: $("obt-auth-pass").value,
      use_env_auth: $("obt-use-env-auth").checked,
      additional_settings: additionalSettings,
      mode,
    };

    try {
      const res = await fetch("/api/obtainium/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        let msg = `${res.status} ${res.statusText}`;
        try {
          const j = await res.json();
          if (j.detail) msg = j.detail;
        } catch {}
        throw new Error(msg);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = mode === "zip" ? "obtainium-apps.zip" : "obtainium.json";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast(`Downloaded ${a.download}`, "ok");
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function openObtainiumModal(folder) {
    try {
      const params = new URLSearchParams({
        base_url: $("obt-base-url").value.trim(),
        use_env_auth: $("obt-use-env-auth").checked ? "true" : "false",
      });
      const data = await api(`/api/apps/${encodeURIComponent(folder)}/obtainium?${params}`);
      state.currentObtModal = data;
      $("modal-obt-title").textContent = `Obtainium — ${data.name}`;
      $("modal-obt-json").textContent = JSON.stringify(data.payload, null, 2);
      $("btn-add-to-obtainium").setAttribute("href", data.link);
      $("modal-obt-qr").classList.remove("mobile-open");
      $("btn-toggle-qr").textContent = "Show QR code";
      if (data.qr_svg) {
        $("modal-obt-qr").innerHTML = data.qr_svg;
        $("modal-obt-link-info").textContent = `Opens Obtainium confirmation dialog directly (${data.link_length} chars, QR ready).`;
      } else {
        $("modal-obt-qr").innerHTML = `<div>Link too long for QR code (${data.link_length} chars &gt; 2000).<br/>Use Add to Obtainium or Copy/Download JSON.</div>`;
        $("modal-obt-link-info").textContent = `Direct obtainium:// link (${data.link_length} chars; too long for QR only).`;
      }
      $("modal-obt").classList.remove("hidden");
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function saveObtainiumDefaults() {
    if (!isAdminActive()) {
      toast("Unlock Admin Mode to save global defaults", "error");
      return;
    }
    if (!validateRegexField()) {
      toast("Fix the versionExtractionRegEx error before saving", "error");
      return;
    }
    let additionalSettings;
    try {
      additionalSettings = $("obt-raw-details").open
        ? parseAdditionalSettingsFromUI()
        : buildAdditionalSettingsFromUI();
    } catch (e) {
      toast(`Invalid settings: ${e.message}`, "error");
      return;
    }
    try {
      const res = await api("/api/obtainium/settings", {
        method: "POST",
        body: JSON.stringify({
          base_url: $("obt-base-url").value.trim(),
          additional_settings: additionalSettings,
        }),
      });
      state.obtDefaults = res.obtainium;
      populateObtainiumSettingsUI(res.obtainium.additional_settings || {});
      toast("Saved global Obtainium defaults to state/dashboard.json", "ok");
    } catch (e) {
      toast(e.message, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Delete modals & actions
  // -------------------------------------------------------------------------

  function openDeleteAppModal(folder, count) {
    state.pendingDeleteFolder = folder;
    $("del-app-folder").textContent = folder;
    $("del-app-count").textContent = count;
    $("del-confirm-expected").textContent = folder;
    $("del-confirm-input").value = "";
    $("btn-confirm-delete").disabled = true;
    $("del-backup-warn").textContent = state.backupExists
      ? "Note: backup/ still exists with hard links. Moving this app to Trash removes it from the repo immediately, but disk space is only freed after backup/ is removed."
      : "";
    $("modal-delete").classList.remove("hidden");
    setTimeout(() => $("del-confirm-input").focus(), 50);
  }

  async function confirmDeleteApp() {
    const folder = state.pendingDeleteFolder;
    if (!folder) return;
    try {
      await api(`/api/apps/${encodeURIComponent(folder)}`, {
        method: "DELETE",
        body: JSON.stringify({ confirm: $("del-confirm-input").value }),
      });
      $("modal-delete").classList.add("hidden");
      state.selected.delete(folder);
      toast(`Moved ${folder} to Trash`, "ok");
      await refreshAll();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function deleteSingleVersion(folder, filename) {
    if (!confirm(`Move single APK to Trash?\n\n${folder}/${filename}`)) return;
    try {
      const res = await api(
        `/api/apps/${encodeURIComponent(folder)}/versions/${encodeURIComponent(filename)}`,
        { method: "DELETE" }
      );
      toast(
        res.removed_folder
          ? `Moved ${filename} to Trash (empty app folder also removed)`
          : `Moved ${filename} to Trash`,
        "ok"
      );
      await refreshAll();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Quarantine, Trash & Audit tabs
  // -------------------------------------------------------------------------

  async function loadQuarantine() {
    const data = await api("/api/quarantine");
    const tbody = $("quar-tbody");
    const admin = state.adminOn && (!state.authRequired || state.adminUnlocked);
    if (!data.items.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">No files in quarantine.</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items
      .map(
        (it) => `
      <tr>
        <td class="mono" data-label="Filename">${esc(it.filename)}</td>
        <td class="muted-text" data-label="Reason">${esc(it.reason || "—")}</td>
        <td class="col-num" data-label="Size">${fmtBytes(it.size)}</td>
        <td class="muted-text" data-label="Quarantined">${fmtDate(it.quarantined_at || it.mtime_iso)}</td>
        <td class="col-actions" data-label="Actions">
          ${
            admin
              ? `<div class="btn-row" style="justify-content:flex-end;">
                  <button class="btn btn-secondary btn-xs btn-quar-retry" data-file="${esc(it.filename)}">Retry → inbox</button>
                  <button class="btn btn-danger btn-xs btn-quar-del" data-file="${esc(it.filename)}">Trash</button>
                </div>`
              : `<span class="muted-text">Unlock Admin</span>`
          }
        </td>
      </tr>`
      )
      .join("");
  }

  async function loadTrash() {
    const data = await api("/api/trash");
    const tbody = $("trash-tbody");
    const admin = state.adminOn && (!state.authRequired || state.adminUnlocked);
    if (!data.items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">Trash is empty.</td></tr>`;
      return;
    }
    tbody.innerHTML = data.items
      .map((it) => {
        const label =
          it.type === "app"
            ? `${it.folder} (${(it.files || []).length} APK)`
            : it.type === "apk"
            ? `${it.folder}/${it.filename}`
            : it.filename || it.id;
        const pkgs = (it.packages || []).join(", ") || "—";
        const typeTag = `<span class="tag type-${esc(it.type)}">${esc(it.type)}</span>`;
        return `
      <tr>
        <td data-label="Type">${typeTag}</td>
        <td class="mono" data-label="Item">${esc(label)}</td>
        <td class="mono muted-text" data-label="Package(s)">${esc(pkgs)}</td>
        <td class="col-num" data-label="Size">${fmtBytes(it.size)}</td>
        <td class="muted-text" data-label="Deleted">${fmtDate(it.deleted_at)}</td>
        <td class="col-actions" data-label="Actions">
          ${
            admin
              ? `<div class="btn-row" style="justify-content:flex-end;">
                  <button class="btn btn-secondary btn-xs btn-trash-restore" data-id="${esc(it.id)}">Restore</button>
                  <button class="btn btn-danger btn-xs btn-trash-purge" data-id="${esc(it.id)}">Purge</button>
                </div>`
              : `<span class="muted-text">Unlock Admin</span>`
          }
        </td>
      </tr>`;
      })
      .join("");
  }

  async function loadAudit() {
    const data = await api("/api/audit?limit=150");
    const tbody = $("audit-tbody");
    if (!data.entries.length) {
      tbody.innerHTML = `<tr><td colspan="4" class="empty-cell">No audit entries yet.</td></tr>`;
      return;
    }
    tbody.innerHTML = data.entries
      .map(
        (e) => `
      <tr>
        <td class="muted-text mono" data-label="Time">${fmtDate(e.ts)}</td>
        <td data-label="Action"><span class="tag">${esc(e.action)}</span></td>
        <td class="mono" data-label="Target">${esc(e.target)}</td>
        <td class="muted-text mono" data-label="Detail">${esc(e.detail)}</td>
      </tr>`
      )
      .join("");
  }

  async function refreshAll() {
    try {
      await Promise.all([loadStatus(), loadApps()]);
      const activeTab = document.querySelector(".tab.active")?.dataset.tab;
      if (activeTab === "quarantine") await loadQuarantine();
      if (activeTab === "trash") await loadTrash();
      if (activeTab === "audit") await loadAudit();
    } catch (e) {
      toast(`Refresh error: ${e.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Event wiring
  // -------------------------------------------------------------------------

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      if (tab === "repo" || tab === "favourites") {
        if (state.view !== tab) state.selected.clear();
        state.view = tab;
        $("tab-repo").classList.add("active");
        renderApps();
        updateSelectionUI();
        return;
      }
      $(`tab-${tab}`).classList.add("active");
      if (tab === "quarantine") await loadQuarantine();
      if (tab === "trash") await loadTrash();
      if (tab === "audit") await loadAudit();
    });
  });

  function applyTheme(theme) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    try {
      localStorage.setItem("apk-shelf-theme", t);
    } catch {}
    const meta = $("meta-theme-color");
    if (meta) meta.setAttribute("content", t === "light" ? "#ffffff" : "#161b24");
  }

  function toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
    applyTheme(cur === "light" ? "dark" : "light");
  }

  $("btn-theme-toggle").addEventListener("click", toggleTheme);
  $("btn-refresh").addEventListener("click", () => refreshAll());
  $("btn-refresh-audit").addEventListener("click", () => loadAudit());
  $("btn-admin-toggle").addEventListener("click", toggleAdmin);
  $("btn-submit-password").addEventListener("click", submitAdminPassword);
  $("admin-password-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") submitAdminPassword();
  });

  $("search-input").addEventListener("input", (e) => {
    state.search = e.target.value;
    renderApps();
  });
  $("obt-base-url").addEventListener("input", () => {
    if (state.expanded.size > 0) renderApps();
  });
  $("sort-select").addEventListener("change", (e) => {
    state.sort = e.target.value;
    renderApps();
  });
  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.filter = chip.dataset.filter;
      renderApps();
    });
  });

  $("select-visible").addEventListener("change", (e) => {
    const list = filteredApps();
    for (const a of list) {
      if (e.target.checked) state.selected.add(a.folder);
      else state.selected.delete(a.folder);
    }
    renderApps();
    updateSelectionUI();
  });

  $("bar-clear-sel").addEventListener("click", () => {
    state.selected.clear();
    renderApps();
    updateSelectionUI();
  });
  $("bar-fav-action").addEventListener("click", applyFavouriteAction);
  $("bar-export-combined").addEventListener("click", () => downloadObtainiumExport("combined"));
  $("bar-export-zip").addEventListener("click", () => downloadObtainiumExport("zip"));

  $("obt-select-all").addEventListener("click", () => {
    state.apps.forEach((a) => state.selected.add(a.folder));
    renderApps();
    updateSelectionUI();
  });
  $("obt-select-none").addEventListener("click", () => {
    state.selected.clear();
    renderApps();
    updateSelectionUI();
  });
  $("btn-obt-default").addEventListener("click", () => {
    if (state.obtDefaults && isAdminActive()) {
      populateObtainiumSettingsUI(state.obtDefaults.default_settings || {});
      toast("Reset fields to default — click Save global defaults to apply");
    }
  });
  $("btn-obt-preset").addEventListener("click", () => {
    if (state.obtDefaults && isAdminActive()) {
      populateObtainiumSettingsUI(state.obtDefaults.preset_regex_settings || {});
      toast("Applied APK Shelf regex preset — click Save global defaults to apply");
    }
  });
  $("btn-obt-add-field").addEventListener("click", () => {
    if (!isAdminActive()) return;
    const row = addCustomFieldRow("", "", "string");
    row.querySelector(".custom-key").focus();
  });
  document.querySelectorAll(".obt-global-input").forEach((el) => {
    el.addEventListener("input", syncRawFromStructured);
    el.addEventListener("change", syncRawFromStructured);
  });
  $("obt-custom-fields").addEventListener("change", (e) => {
    if (e.target.classList.contains("custom-type")) {
      const row = e.target.closest(".obt-custom-row");
      const oldVal = row.querySelector(".custom-val");
      const newCtrl = createCustomValueControl(e.target.value, e.target.value === "boolean" ? true : "");
      oldVal.replaceWith(newCtrl);
      syncObtainiumAdminState();
    }
    syncRawFromStructured();
  });
  $("obt-custom-fields").addEventListener("input", syncRawFromStructured);
  $("obt-custom-fields").addEventListener("click", (e) => {
    const rm = e.target.closest(".btn-remove-field");
    if (rm && isAdminActive()) {
      rm.closest(".obt-custom-row").remove();
      syncCustomEmptyHint();
      syncRawFromStructured();
    }
  });
  $("obt-settings").addEventListener("input", () => {
    if (!isAdminActive()) return;
    syncStructuredFromRaw();
  });
  $("btn-obt-save").addEventListener("click", saveObtainiumDefaults);
  $("btn-obt-combined").addEventListener("click", () => downloadObtainiumExport("combined"));
  $("btn-obt-zip").addEventListener("click", () => downloadObtainiumExport("zip"));

  $("apps-tbody").addEventListener("change", (e) => {
    if (e.target.classList.contains("row-check")) {
      const f = e.target.dataset.folder;
      if (e.target.checked) state.selected.add(f);
      else state.selected.delete(f);
      updateSelectionUI();
      if (state.filter === "selected") renderApps();
    }
  });

  $("apps-tbody").addEventListener("click", async (e) => {
    const pkgCell = e.target.closest(".pkg-cell");
    if (pkgCell && pkgCell.dataset.pkg) {
      const ok = await copyText(pkgCell.dataset.pkg);
      toast(ok ? `Copied ${pkgCell.dataset.pkg}` : "Copy failed", ok ? "ok" : "error");
      return;
    }
    const exp = e.target.closest(".toggle-expand");
    if (exp) {
      const f = exp.dataset.folder;
      if (state.expanded.has(f)) state.expanded.delete(f);
      else state.expanded.add(f);
      renderApps();
      return;
    }
    const obtBtn = e.target.closest(".btn-app-obt");
    if (obtBtn) {
      openObtainiumModal(obtBtn.dataset.folder);
      return;
    }
    const delBtn = e.target.closest(".btn-app-del");
    if (delBtn) {
      openDeleteAppModal(delBtn.dataset.folder, delBtn.dataset.count);
      return;
    }
    const verDelBtn = e.target.closest(".btn-ver-del");
    if (verDelBtn) {
      deleteSingleVersion(verDelBtn.dataset.folder, verDelBtn.dataset.file);
    }
  });

  $("del-confirm-input").addEventListener("input", (e) => {
    $("btn-confirm-delete").disabled = e.target.value !== state.pendingDeleteFolder;
  });
  $("btn-confirm-delete").addEventListener("click", confirmDeleteApp);

  $("btn-copy-obt-json").addEventListener("click", async () => {
    if (!state.currentObtModal) return;
    const ok = await copyText(JSON.stringify(state.currentObtModal.payload, null, 2));
    toast(ok ? "Copied JSON to clipboard" : "Copy failed", ok ? "ok" : "error");
  });
  $("btn-copy-obt-link").addEventListener("click", async () => {
    if (!state.currentObtModal) return;
    const ok = await copyText(state.currentObtModal.link);
    toast(ok ? "Copied obtainium:// link" : "Copy failed", ok ? "ok" : "error");
  });
  $("btn-dl-obt-json").addEventListener("click", () => {
    if (!state.currentObtModal) return;
    const d = state.currentObtModal;
    const blob = new Blob([JSON.stringify(d.payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${d.folder}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });

  $("quar-tbody").addEventListener("click", async (e) => {
    const retry = e.target.closest(".btn-quar-retry");
    if (retry) {
      try {
        await api(`/api/quarantine/${encodeURIComponent(retry.dataset.file)}/retry`, { method: "POST" });
        toast(`Moved ${retry.dataset.file} back to inbox/`, "ok");
        await refreshAll();
        await loadQuarantine();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }
    const del = e.target.closest(".btn-quar-del");
    if (del) {
      try {
        await api(`/api/quarantine/${encodeURIComponent(del.dataset.file)}`, { method: "DELETE" });
        toast(`Moved ${del.dataset.file} to Trash`, "ok");
        await refreshAll();
        await loadQuarantine();
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  $("trash-tbody").addEventListener("click", async (e) => {
    const restore = e.target.closest(".btn-trash-restore");
    if (restore) {
      try {
        const res = await api(`/api/trash/${encodeURIComponent(restore.dataset.id)}/restore`, { method: "POST" });
        toast(`Restored ${res.restored}`, "ok");
        await refreshAll();
        await loadTrash();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }
    const purge = e.target.closest(".btn-trash-purge");
    if (purge) {
      if (!confirm(`Permanently delete this Trash entry?\n\n${purge.dataset.id}`)) return;
      try {
        await api(`/api/trash/${encodeURIComponent(purge.dataset.id)}`, { method: "DELETE" });
        toast("Permanently purged", "ok");
        await refreshAll();
        await loadTrash();
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  $("btn-empty-trash").addEventListener("click", async () => {
    if (!confirm("Permanently delete ALL entries in Trash? This cannot be undone.")) return;
    try {
      const res = await api("/api/trash/empty", { method: "POST" });
      toast(`Purged ${res.purged} trash entries`, "ok");
      await refreshAll();
      await loadTrash();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("btn-toggle-qr").addEventListener("click", () => {
    const open = $("modal-obt-qr").classList.toggle("mobile-open");
    $("btn-toggle-qr").textContent = open ? "Hide QR code" : "Show QR code";
  });

  document.querySelectorAll(".modal-close").forEach((btn) => {
    btn.addEventListener("click", () => {
      $(btn.dataset.close).classList.add("hidden");
    });
  });
  document.querySelectorAll(".modal-backdrop").forEach((bd) => {
    bd.addEventListener("click", (e) => {
      if (e.target === bd) bd.classList.add("hidden");
    });
  });

  if (document.documentElement.getAttribute("data-theme") === "light") {
    const meta = $("meta-theme-color");
    if (meta) meta.setAttribute("content", "#ffffff");
  }
  refreshAll();
})();
