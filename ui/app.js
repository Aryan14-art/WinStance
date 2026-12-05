let state = null;
let cleanerFilter24h = false;
let inspectedCleanerId = null;
let pollInFlight = false;
let pollTimerId = null;
const selectedCleanerIds = new Set();

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(1)} MB`;
  return `${(mb / 1024).toFixed(2)} GB`;
}

function formatMinutes(totalMin) {
  const rounded = Math.round(totalMin);
  const h = Math.floor(rounded / 60);
  const m = rounded % 60;
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

function showToast(message) {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.classList.remove("hidden");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => toast.classList.add("hidden"), 2600);
}

function buildChartGridLines(w, h, padY) {
  const top = padY;
  const mid = h / 2;
  const bot = h - padY;
  return `
    <line x1="0" y1="${top}" x2="${w}" y2="${top}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3 3" stroke-width="1" />
    <line x1="0" y1="${mid}" x2="${w}" y2="${mid}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3 3" stroke-width="1" />
    <line x1="0" y1="${bot}" x2="${w}" y2="${bot}" stroke="rgba(255,255,255,0.10)" stroke-width="1" />
  `;
}

function valuesToPoints(values, w, h, padY, windowSeconds = 60) {
  const maxVal = 100;
  const series = values.length === 1 ? [values[0], values[0]] : values;
  const maxIndex = Math.max(series.length - 1, windowSeconds - 1);
  return series.map((v, i) => {
    const offsetFromRight = series.length - 1 - i;
    const x = w - (offsetFromRight / maxIndex) * w;
    const clamped = Math.max(0, Math.min(maxVal, v));
    const y = h - padY - (clamped / maxVal) * (h - padY * 2);
    return [x, y];
  });
}

function renderSparkline(svgId, values) {
  const svg = document.getElementById(svgId);
  if (!svg || !values || values.length === 0) return;
  const w = 300;
  const h = 76;
  const padY = 5;

  const pts = valuesToPoints(values, w, h, padY);
  const startX = pts[0][0].toFixed(1);
  const linePath = pts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPath = `${linePath} L${w},${h - padY} L${startX},${h - padY} Z`;
  const gradId = `${svgId}-grad`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#60CDFF" stop-opacity="0.35" />
        <stop offset="100%" stop-color="#60CDFF" stop-opacity="0.03" />
      </linearGradient>
    </defs>
    ${buildChartGridLines(w, h, padY)}
    <path d="${areaPath}" fill="url(#${gradId})" />
    <path d="${linePath}" fill="none" stroke="#60CDFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
  `;
}

function renderOverviewDualChart(cpuValues, ramValues) {
  const svg = document.getElementById("chart-overview-dual");
  if (!svg || !cpuValues?.length || !ramValues?.length) return;
  const w = 360;
  const h = 72;
  const padY = 5;

  const cpuPts = valuesToPoints(cpuValues, w, h, padY);
  const ramPts = valuesToPoints(ramValues, w, h, padY);

  const startX = cpuPts[0][0].toFixed(1);
  const cpuLine = cpuPts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const ramLine = ramPts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const cpuArea = `${cpuLine} L${w},${h - padY} L${startX},${h - padY} Z`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="ov-cpu-grad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#60CDFF" stop-opacity="0.32" />
        <stop offset="100%" stop-color="#60CDFF" stop-opacity="0.02" />
      </linearGradient>
    </defs>
    ${buildChartGridLines(w, h, padY)}
    <path d="${cpuArea}" fill="url(#ov-cpu-grad)" />
    <path d="${ramLine}" fill="none" stroke="rgba(226, 232, 240, 0.78)" stroke-width="1.8" stroke-dasharray="4 3" stroke-linecap="round" />
    <path d="${cpuLine}" fill="none" stroke="#60CDFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
  `;
}

function renderOverview(data) {
  const ov = data.overview;
  const perf = data.performance;
  document.getElementById("stage-badge").textContent = data.stage;
  document.getElementById("dev-model").textContent = data.device.model;
  document.getElementById("dev-specs").textContent =
    `${data.device.cpu} · ${data.device.gpu} · ${data.device.ram} · ${data.device.os}`;

  document.getElementById("toggle-startup").checked = Boolean(data.settings?.start_with_windows);

  document.getElementById("ov-cpu-pct").textContent = `${ov.cpu_pct}%`;
  document.getElementById("ov-cpu-bar").style.width = `${ov.cpu_pct}%`;
  document.getElementById("ov-cpu-temp").textContent = `Temp: ${ov.cpu_temp}`;

  document.getElementById("ov-ram-pct").textContent = `${ov.ram_pct}%`;
  document.getElementById("ov-ram-bar").style.width = `${ov.ram_pct}%`;
  document.getElementById("ov-ram-sub").textContent = `${ov.ram_used_gb} / ${ov.ram_total_gb} GB`;

  document.getElementById("ov-gpu-title").textContent = data.device.gpu || "GPU";
  document.getElementById("ov-gpu-pct").textContent = `${ov.gpu_pct}%`;
  document.getElementById("ov-gpu-bar").style.width = `${ov.gpu_pct}%`;
  document.getElementById("ov-gpu-temp").textContent = `Temp: ${ov.gpu_temp}`;

  document.getElementById("ov-disk-sub").textContent = `${ov.disk_type || "Disk"} activity`;
  document.getElementById("ov-disk-pct").textContent = `${ov.disk_pct}%`;
  document.getElementById("ov-disk-bar").style.width = `${ov.disk_pct}%`;

  document.getElementById("ov-battery-pct").textContent =
    ov.battery_pct !== null && ov.battery_pct !== undefined ? `${ov.battery_pct}%` : "Not available";
  document.getElementById("ov-battery-state").textContent = ov.battery_state;
  document.getElementById("ov-battery-health").textContent = `Health: ${ov.battery_health}`;

  document.getElementById("ov-screen-time").textContent = formatMinutes(ov.screen_time_today_min);
  document.getElementById("ov-uptime").textContent = `Session uptime: ${formatMinutes(ov.uptime_today_min)}`;

  const drv = ov.primary_drive;
  document.getElementById("ov-drive-label").textContent = `Primary Drive (${drv.letter})`;
  document.getElementById("ov-drive-free").textContent = `${drv.free_gb} GB free`;
  document.getElementById("ov-drive-used").textContent = `${drv.used_gb} GB used of ${drv.total_gb} GB`;
  document.getElementById("ov-drive-bar").style.width = `${drv.used_pct}%`;

  document.getElementById("ov-chart-window").textContent = perf.window_label || "Last 60 seconds";
  document.getElementById("ov-chart-cpu-now").textContent = `${ov.cpu_pct}%`;
  document.getElementById("ov-chart-ram-now").textContent = `${ov.ram_pct}%`;
  renderOverviewDualChart(perf.cpu_history, perf.ram_history);
}

function renderPerformance(data) {
  const perf = data.performance;
  const ov = data.overview;

  document.getElementById("perf-cpu-label").textContent = `CPU · ${data.device.cpu}`;
  document.getElementById("perf-cpu-val").textContent = `${ov.cpu_pct}%`;
  document.getElementById("perf-cpu-meta").textContent = `${perf.cpu_clock_label} · ${perf.cpu_cores}`;
  document.getElementById("perf-cpu-temp").textContent = `Temp: ${ov.cpu_temp}`;

  document.getElementById("perf-ram-label").textContent = `Memory · ${data.device.ram}`;
  document.getElementById("perf-ram-val").textContent = `${ov.ram_pct}%`;
  document.getElementById("perf-ram-meta").textContent = `${ov.ram_used_gb} / ${ov.ram_total_gb} GB`;

  document.getElementById("perf-gpu-label").textContent = `GPU · ${perf.gpu_name || data.device.gpu}`;
  document.getElementById("perf-gpu-val").textContent = `${ov.gpu_pct}%`;
  const clockPart = perf.gpu_clock_mhz !== null && perf.gpu_clock_mhz !== undefined
    ? ` · ${perf.gpu_clock_mhz} MHz`
    : "";
  document.getElementById("perf-gpu-meta").textContent =
    `${ov.gpu_vram_gb} / ${ov.gpu_vram_total_gb} GB VRAM${clockPart}`;
  document.getElementById("perf-gpu-temp").textContent = ov.gpu_temp;

  document.getElementById("perf-disk-val").textContent = `${ov.disk_pct}%`;
  document.getElementById("perf-disk-meta").textContent =
    `R ${perf.disk_read_mbps} MB/s · W ${perf.disk_write_mbps} MB/s`;
  document.getElementById("perf-disk-badge").textContent = `${perf.disk_type || "Disk"} · Active time`;

  document.querySelectorAll(".perf-window-label").forEach((el) => {
    el.textContent = perf.window_label || "Last 60 seconds";
  });

  renderSparkline("chart-cpu", perf.cpu_history);
  renderSparkline("chart-ram", perf.ram_history);
  renderSparkline("chart-gpu", perf.gpu_history);
  renderSparkline("chart-disk", perf.disk_history);
}

function renderUsage(data) {
  const usg = data.usage;
  const history = usg.weekly_history || [];
  const todayRow = history[history.length - 1] || { active_minutes: 0, uptime_minutes: 0 };
  const avgActiveMin =
    history.length > 0
      ? history.reduce((sum, d) => sum + (d.active_minutes || 0), 0) / history.length
      : 0;

  const liveUptimeMin =
    usg.live_uptime_min !== undefined && usg.live_uptime_min !== null
      ? usg.live_uptime_min
      : data.overview.uptime_today_min;

  document.getElementById("usg-today").textContent = formatMinutes(todayRow.active_minutes);
  document.getElementById("usg-uptime").textContent = formatMinutes(liveUptimeMin);
  document.getElementById("usg-avg").textContent = formatMinutes(avgActiveMin);

  const maxH = Math.max(1, ...history.map((d) => Math.max(d.uptime_hours, d.active_hours)));
  const barsEl = document.getElementById("weekly-bars");
  barsEl.innerHTML = history
    .map((d) => {
      const upPct = Math.round((d.uptime_hours / maxH) * 100);
      const actPct = Math.round((d.active_hours / maxH) * 100);
      const activeText = formatMinutes(d.active_minutes);
      const uptimeText = formatMinutes(d.uptime_minutes);
      const tip = `${d.full_label}: Active ${activeText} · Uptime ${uptimeText}`;
      return `
        <div class="day-col" title="${tip}">
          <div class="day-tooltip">${d.full_label}<br/>Active: ${activeText} · Uptime: ${uptimeText}</div>
          <div class="day-val">${d.active_hours}h</div>
          <div class="day-bar-wrap">
            <div class="day-bar-uptime" style="height:${upPct}%"></div>
            <div class="day-bar-active" style="height:${actPct}%"></div>
          </div>
          <div class="day-label">${d.day}</div>
        </div>
      `;
    })
    .join("");

  const maxApp = Math.max(1, ...usg.top_apps.map((a) => a.minutes));
  const appsEl = document.getElementById("top-apps-list");
  appsEl.innerHTML = usg.top_apps
    .map((a) => {
      const pct = Math.round((a.minutes / maxApp) * 100);
      return `
        <div class="app-row">
          <div class="app-row-top">
            <span>${a.name}<span class="app-exe">(${a.exe})</span></span>
            <span>${formatMinutes(a.minutes)}</span>
          </div>
          <div class="progress-bar"><div class="progress-fill" style="width:${pct}%"></div></div>
        </div>
      `;
    })
    .join("");
}

function renderStorage(data) {
  const drives = data.storage.drives || [];
  const totalUsed = drives.reduce((s, d) => s + d.used_gb, 0);
  const totalFree = drives.reduce((s, d) => s + d.free_gb, 0);
  const totalCap = drives.reduce((s, d) => s + d.total_gb, 0);
  const totalPct = totalCap > 0 ? (totalUsed / totalCap) * 100 : 0;

  document.getElementById("storage-total-pct").textContent = `${totalPct.toFixed(0)}% used`;
  document.getElementById("storage-total-bar").style.width = `${totalPct.toFixed(1)}%`;
  document.getElementById("storage-total-used").textContent = `${totalUsed.toFixed(0)} GB used`;
  document.getElementById("storage-total-free").textContent =
    `${totalFree.toFixed(0)} GB free of ${totalCap.toLocaleString(undefined, { maximumFractionDigits: 0 })} GB`;

  const container = document.getElementById("drives-container");
  container.innerHTML = drives
    .map(
      (d) => `
      <div class="glass-card drive-card">
        <div class="drive-top">
          <div class="drive-title">${d.letter} ${d.label}</div>
          <span class="badge-muted">${d.fs} · ${d.used_pct.toFixed(0)}% used</span>
        </div>
        <div class="progress-bar"><div class="progress-fill" style="width:${d.used_pct}%"></div></div>
        <div class="drive-stats">
          <span>${d.used_gb} GB used</span>
          <span>${d.free_gb} GB free of ${d.total_gb} GB</span>
        </div>
      </div>
    `
    )
    .join("");
}

function getVisibleCleanerItems() {
  if (!state?.cleaner?.items) return [];
  return cleanerFilter24h
    ? state.cleaner.items.filter((item) => item.older_than_24h)
    : state.cleaner.items;
}

function renderCleanerDetails() {
  const metaEl = document.getElementById("detail-meta");
  const pathEl = document.getElementById("detail-path");
  const item = state?.cleaner?.items?.find((i) => i.id === inspectedCleanerId);

  if (!item) {
    metaEl.textContent = "Click any row to inspect its full path";
    pathEl.textContent = "No file selected for inspection.";
    return;
  }

  metaEl.textContent = `${item.category} · ${formatBytes(item.size_bytes)} · Modified ${item.modified}`;
  pathEl.textContent = item.path;
}

function syncSelectAllCheckbox(visibleItems) {
  const chkAll = document.getElementById("chk-select-all");
  if (!visibleItems.length) {
    chkAll.checked = false;
    chkAll.indeterminate = false;
    return;
  }
  const checkedCount = visibleItems.filter((i) => selectedCleanerIds.has(i.id)).length;
  chkAll.checked = checkedCount === visibleItems.length;
  chkAll.indeterminate = checkedCount > 0 && checkedCount < visibleItems.length;
}

function updateSelectionSummary() {
  const allItems = state?.cleaner?.items || [];
  const selectedItems = allItems.filter((i) => selectedCleanerIds.has(i.id));
  const totalBytes = selectedItems.reduce((sum, i) => sum + i.size_bytes, 0);

  document.getElementById("cleaner-selected-summary").textContent =
    `Selected: ${selectedItems.length} ${selectedItems.length === 1 ? "file" : "files"} (${formatBytes(totalBytes)})`;

  const btn = document.getElementById("btn-delete-selected");
  btn.textContent = `Move to Bin (${selectedItems.length})`;
  btn.disabled = selectedItems.length === 0;

  syncSelectAllCheckbox(getVisibleCleanerItems());
}

function renderCleaner(data) {
  const cleaner = data.cleaner;
  document.getElementById("cleaner-mode-label").textContent = cleaner.mode;
  document.getElementById("btn-empty-bin").textContent = `View Recycle Bin (${cleaner.recycle_bin_count})`;

  const visibleItems = getVisibleCleanerItems();
  const tbody = document.getElementById("cleaner-tbody");
  tbody.innerHTML = visibleItems
    .map((item) => {
      const checked = selectedCleanerIds.has(item.id) ? "checked" : "";
      const rowCls = item.id === inspectedCleanerId ? "row-inspected" : "";
      return `
        <tr class="${rowCls}" data-id="${item.id}">
          <td><input type="checkbox" class="cleaner-chk" data-id="${item.id}" ${checked} /></td>
          <td><span class="badge-muted">${item.category}</span></td>
          <td class="path-cell" title="${item.path}">${item.path}</td>
          <td style="text-align:right;">${formatBytes(item.size_bytes)}</td>
          <td style="text-align:right; color: var(--text-secondary);">${item.modified}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr[data-id]").forEach((row) => {
    row.addEventListener("click", (e) => {
      if (e.target.closest("input[type='checkbox']")) return;
      inspectedCleanerId = row.dataset.id;
      renderCleaner(state);
    });
  });

  tbody.querySelectorAll(".cleaner-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      inspectedCleanerId = id;
      if (e.target.checked) selectedCleanerIds.add(id);
      else selectedCleanerIds.delete(id);
      updateSelectionSummary();
      renderCleaner(state);
    });
  });

  const binList = document.getElementById("bin-modal-list");
  binList.innerHTML = cleaner.recycle_bin_items
    .map(
      (b) => `
      <div class="bin-item">
        <div>
          <div>${b.name}</div>
          <div class="muted small">${b.original_path}</div>
        </div>
        <div style="text-align:right; flex-shrink:0;">
          <div>${formatBytes(b.size_bytes)}</div>
          <div class="muted small">${b.deleted_at}</div>
        </div>
      </div>
    `
    )
    .join("");

  renderCleanerDetails();
  updateSelectionSummary();
}

function wireEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  document.getElementById("btn-minimize").addEventListener("click", () => {
    window.pywebview?.api.minimize_window();
  });

  document.getElementById("btn-close").addEventListener("click", () => {
    window.pywebview?.api.close_to_tray();
  });

  document.getElementById("toggle-startup").addEventListener("change", async (e) => {
    if (!window.pywebview?.api) return;
    const res = await window.pywebview.api.set_start_with_windows(e.target.checked);
    showToast(res.note);
  });

  document.getElementById("btn-filter-all").addEventListener("click", () => {
    cleanerFilter24h = false;
    document.getElementById("btn-filter-all").classList.add("active");
    document.getElementById("btn-filter-24h").classList.remove("active");
    if (state) renderCleaner(state);
  });

  document.getElementById("btn-filter-24h").addEventListener("click", () => {
    cleanerFilter24h = true;
    document.getElementById("btn-filter-24h").classList.add("active");
    document.getElementById("btn-filter-all").classList.remove("active");
    if (state) renderCleaner(state);
  });

  document.getElementById("chk-select-all").addEventListener("change", (e) => {
    if (!state) return;
    const visible = getVisibleCleanerItems();
    visible.forEach((i) => {
      if (e.target.checked) selectedCleanerIds.add(i.id);
      else selectedCleanerIds.delete(i.id);
    });
    renderCleaner(state);
  });

  document.getElementById("btn-scan-preview").addEventListener("click", () => {
    showToast("Sample preview only — real scanning activates in Stage 4.");
  });

  document.getElementById("btn-delete-selected").addEventListener("click", () => {
    showToast("Sample preview only — no files deleted. Deletion activates in Stage 5.");
  });

  document.getElementById("btn-empty-bin").addEventListener("click", () => {
    document.getElementById("bin-modal").classList.remove("hidden");
  });

  document.getElementById("btn-close-modal").addEventListener("click", () => {
    document.getElementById("bin-modal").classList.add("hidden");
  });

  document.getElementById("btn-cancel-bin").addEventListener("click", () => {
    document.getElementById("bin-modal").classList.add("hidden");
  });
}

async function refreshLiveSections() {
  if (!window.pywebview?.api || pollInFlight || document.hidden) return;
  pollInFlight = true;
  try {
    const fresh = await window.pywebview.api.get_dashboard_state();
    if (!fresh) return;
    state = fresh;
    renderOverview(state);
    renderPerformance(state);
    renderStorage(state);
    const usgUptimeEl = document.getElementById("usg-uptime");
    if (usgUptimeEl && state.usage?.live_uptime_min !== undefined) {
      usgUptimeEl.textContent = formatMinutes(state.usage.live_uptime_min);
    }
  } finally {
    pollInFlight = false;
  }
}

async function init() {
  wireEvents();
  if (window.pywebview?.api) {
    state = await window.pywebview.api.get_dashboard_state();
  }
  if (state) {
    renderOverview(state);
    renderPerformance(state);
    renderUsage(state);
    renderStorage(state);
    renderCleaner(state);
  }

  pollTimerId = setInterval(refreshLiveSections, 1000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshLiveSections();
  });
}

window.addEventListener("pywebviewready", init);
