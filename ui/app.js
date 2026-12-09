let state = null;
let cleanerFilter24h = false;
let cleanerCategory = "All";
let cleanerPage = 1;
const CLEANER_PAGE_SIZE = 100;
let inspectedCleanerId = null;
let pollInFlight = false;
let pollTimerId = null;
let uiPaused = Boolean(window.__initialUiPaused);
let cleanerRenderedOnce = false;
let batchDeleteRunning = false;
let cleanerViewAllSelected = false;
const selectedCleanerMap = new Map();

let usageViewMode = "week";
let usageWeekOffset = 0;
let usageSelectedDate = null;
let cachedWeekView = null;
let cachedDayView = null;
let usageLastAutoRefresh = 0;

let activeModalId = null;
let lastFocusedBeforeModal = null;

function getFocusableInModal(modalEl) {
  if (!modalEl) return [];
  const selectors = [
    "button:not(:disabled)",
    "input:not(:disabled)",
    "select:not(:disabled)",
    "[href]",
    '[tabindex]:not([tabindex="-1"])',
  ].join(",");
  return Array.from(modalEl.querySelectorAll(selectors)).filter(
    (el) => el.offsetParent !== null || el.getClientRects().length > 0
  );
}

function openModal(modalId, preferredSelector = null) {
  const modalEl = document.getElementById(modalId);
  if (!modalEl) return;
  if (!activeModalId) {
    lastFocusedBeforeModal = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  activeModalId = modalId;
  modalEl.classList.remove("hidden");
  const target =
    (preferredSelector ? modalEl.querySelector(preferredSelector) : null) ||
    getFocusableInModal(modalEl)[0];
  if (target instanceof HTMLElement) {
    requestAnimationFrame(() => target.focus());
  }
}

function closeModal(modalId) {
  const modalEl = document.getElementById(modalId);
  if (!modalEl) return;
  modalEl.classList.add("hidden");
  if (activeModalId === modalId) {
    activeModalId = null;
    const prev = lastFocusedBeforeModal;
    lastFocusedBeforeModal = null;
    if (prev && prev.isConnected) {
      requestAnimationFrame(() => prev.focus());
    }
  }
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(1)} MB`;
  return `${(mb / 1024).toFixed(2)} GB`;
}

function formatBarValue(seconds) {
  const s = Math.max(0, Math.round(seconds || 0));
  if (s === 0) return "0m";
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  return `${(s / 3600).toFixed(1)}h`;
}

function renderAppsCollection(container, apps) {
  if (!container) return;
  if (!apps || !apps.length) {
    container.innerHTML = `<div class="muted small">No foreground app usage recorded for this selection.</div>`;
    return;
  }
  const maxAppSec = Math.max(1, ...apps.map((a) => a.seconds ?? (a.minutes || 0) * 60));
  container.innerHTML = apps
    .map((a) => {
      const secs = a.seconds ?? (a.minutes || 0) * 60;
      const pct = Math.round((secs / maxAppSec) * 100);
      const shareText = a.share_pct !== undefined ? `${a.share_pct}%` : "";
      if (a.is_unattributed || a.exe === "Unattributed") {
        const noteText = a.note || "Time recorded while no app could be identified";
        return `
          <div class="app-row app-row-unattributed">
            <div class="app-row-top">
              <span class="app-unattributed-head">Unattributed <span class="muted small">· ${escapeHtml(noteText)}</span></span>
              <span class="app-row-metrics">
                ${shareText ? `<span class="app-share">${shareText}</span>` : ""}
                <strong>${formatDuration(a.seconds, a.minutes)}</strong>
              </span>
            </div>
            <div class="progress-bar"><div class="progress-fill progress-fill-muted" style="width:${pct}%"></div></div>
          </div>
        `;
      }
      const vidTag =
        a.video_seconds !== null && a.video_seconds !== undefined && a.video_seconds > 0
          ? `<span class="app-share">(${formatDuration(a.video_seconds)} video)</span>`
          : "";
      const exeSuffix = a.exe === "Unknown" ? "" : `<span class="app-exe">(${escapeHtml(a.exe)})</span>`;
      return `
        <button type="button" class="app-row app-row-clickable" data-app-exe="${escapeHtml(a.exe)}" title="Click to view daily history">
          <div class="app-row-top">
            <span>${escapeHtml(a.name)}${exeSuffix}</span>
            <span class="app-row-metrics">
              ${vidTag}
              ${shareText ? `<span class="app-share">${shareText}</span>` : ""}
              <strong>${formatDuration(a.seconds, a.minutes)}</strong>
            </span>
          </div>
          <div class="progress-bar"><div class="progress-fill" style="width:${pct}%"></div></div>
        </button>
      `;
    })
    .join("");
}

function setUsageMode(mode) {
  usageViewMode = mode === "day" ? "day" : "week";
  const isDay = usageViewMode === "day";
  const weekBtn = document.getElementById("btn-usage-week");
  const dayBtn = document.getElementById("btn-usage-day");
  weekBtn?.classList.toggle("active", !isDay);
  weekBtn?.setAttribute("aria-selected", String(!isDay));
  dayBtn?.classList.toggle("active", isDay);
  dayBtn?.setAttribute("aria-selected", String(isDay));
  document.getElementById("usage-week-nav")?.classList.toggle("hidden", isDay);
  document.getElementById("usage-day-nav")?.classList.toggle("hidden", !isDay);
  document.getElementById("usage-week-panel")?.classList.toggle("hidden", isDay);
  document.getElementById("usage-day-panel")?.classList.toggle("hidden", !isDay);
}

function renderWeekPanel(weekData) {
  if (!weekData) return;
  cachedWeekView = weekData;
  const days = weekData.days || [];

  const lblEl = document.getElementById("usg-week-label");
  if (lblEl) lblEl.textContent = weekData.label || "--";
  const prevBtn = document.getElementById("btn-week-prev");
  const nextBtn = document.getElementById("btn-week-next");
  if (prevBtn) prevBtn.disabled = !weekData.can_go_prev;
  if (nextBtn) nextBtn.disabled = !weekData.can_go_next;

  const metaEl = document.getElementById("week-meta-strip");
  if (metaEl) {
    const totalStr =
      weekData.tracked_days_count > 0
        ? `${weekData.has_at_least ? "At least " : ""}${formatDuration(weekData.total_seconds)}`
        : "No data";
    const avgStr =
      weekData.completed_avg_seconds !== null && weekData.completed_avg_seconds !== undefined
        ? `${weekData.completed_has_at_least ? "At least " : ""}${formatDuration(weekData.completed_avg_seconds)} (${weekData.completed_days_count} completed)`
        : "Not enough data";

    let compHtml = "";
    const comp = weekData.comparison;
    if (comp && comp.available) {
      const sign = comp.delta_avg_seconds > 0 ? "+" : comp.delta_avg_seconds < 0 ? "-" : "";
      const absDelta = formatDuration(Math.abs(comp.delta_avg_seconds));
      const pctText =
        comp.delta_pct !== null && comp.delta_pct !== undefined
          ? ` (${comp.delta_pct > 0 ? "+" : ""}${comp.delta_pct}%)`
          : "";
      const cls = comp.delta_avg_seconds > 0 ? "delta-up" : comp.delta_avg_seconds < 0 ? "delta-down" : "";
      compHtml = `<span class="usage-meta-item">vs Prev (${escapeHtml(comp.basis)}): <span class="${cls}">${sign}${absDelta}${pctText}</span> · ${escapeHtml(comp.note)}</span>`;
    } else if (comp && comp.not_comparable) {
      compHtml = `<span class="usage-meta-item">vs Prev: <strong>${escapeHtml(comp.label || "Not comparable")}</strong> · ${escapeHtml(comp.reason)}</span>`;
    } else {
      compHtml = `<span class="usage-meta-item">${escapeHtml(comp?.reason || "Previous week has no tracked data")}</span>`;
    }

    metaEl.innerHTML = `
      <span class="usage-meta-item">Week total: <strong>${escapeHtml(totalStr)}</strong> (${weekData.tracked_days_count} tracked days)</span>
      <span class="usage-meta-item">Completed avg: <strong>${escapeHtml(avgStr)}</strong></span>
      ${compHtml}
    `;
  }

  const maxSec = Math.max(
    60,
    ...days.map((d) => Math.max(d.uptime_seconds || 0, d.active_seconds || 0))
  );
  const barsEl = document.getElementById("weekly-bars");
  if (barsEl) {
    barsEl.innerHTML = days
      .map((d) => {
        if (!d.tracked) {
          return `
            <div class="day-col nodata-col">
              <div class="day-tooltip">${escapeHtml(d.full_label)}<br/>No data</div>
              <div class="day-val-nodata">No data</div>
              <div class="day-bar-wrap nodata"></div>
              <div class="day-label">${escapeHtml(d.day)}</div>
              <div class="day-status">&nbsp;</div>
            </div>
          `;
        }
        const upSec = d.uptime_seconds || 0;
        const actSec = d.active_seconds || 0;
        const vidSec = d.video_recorded ? (d.video_seconds || 0) : 0;
        const activeOnlySec = Math.max(0, actSec - vidSec);

        const upPct = upSec > 0 ? Math.min(100, (upSec / maxSec) * 100) : 0;
        const totalPct = actSec > 0 ? Math.min(100, (actSec / maxSec) * 100) : 0;
        const vidFrac = actSec > 0 ? (vidSec / actSec) * 100 : 0;
        const actOnlyFrac = Math.max(0, 100 - vidFrac);

        const upStyle = upSec > 0 ? `height:${upPct.toFixed(4)}%; min-height:2px;` : "height:0; min-height:0;";
        const stackStyle = actSec > 0 ? `height:${totalPct.toFixed(4)}%; min-height:2px;` : "height:0; min-height:0;";
        const vidStyle = vidSec > 0 ? `height:${vidFrac.toFixed(4)}%;` : "height:0;";
        const actOnlyStyle = activeOnlySec > 0 ? `height:${actOnlyFrac.toFixed(4)}%;` : "height:0;";

        const activeText = formatDuration(actSec, d.active_minutes);
        const uptimeText = formatDuration(upSec, d.uptime_minutes);
        const videoText = d.video_recorded ? formatDuration(vidSec) : "Not recorded";
        const statusText = d.status_label || "";
        const statusLine = `<div class="day-status">${statusText ? escapeHtml(statusText) : "&nbsp;"}</div>`;
        const tipHead = statusText ? `${escapeHtml(d.full_label)} · ${escapeHtml(statusText)}` : escapeHtml(d.full_label);
        const selectedCls = usageViewMode === "day" && usageSelectedDate === d.date ? "selected-day" : "";

        return `
          <button type="button" class="day-col ${selectedCls}" data-day-date="${escapeHtml(d.date)}" aria-label="${tipHead}: ${d.at_least ? "At least " : ""}${activeText}">
            <div class="day-tooltip">${tipHead}<br/>Total: ${d.at_least ? "At least " : ""}${activeText} · Video: ${videoText} · Awake time: ${uptimeText}</div>
            <div class="day-val">${formatBarValue(actSec)}</div>
            <div class="day-bar-wrap">
              <div class="day-bar-uptime" style="${upStyle}"></div>
              <div class="day-bar-stack" style="${stackStyle}">
                <div class="day-bar-video-seg" style="${vidStyle}"></div>
                <div class="day-bar-active-seg" style="${actOnlyStyle}"></div>
              </div>
            </div>
            <div class="day-label">${escapeHtml(d.day)}</div>
            ${statusLine}
          </button>
        `;
      })
      .join("");
  }

  const weekAppsTitle = document.getElementById("week-apps-title");
  if (weekAppsTitle) {
    const cnt = (weekData.top_apps || []).length;
    weekAppsTitle.textContent = cnt > 0 ? `Top Apps (${cnt})` : "Top Apps";
  }
  renderAppsCollection(document.getElementById("top-apps-list"), weekData.top_apps || []);
}

function syncDaySelectOptions(recordedDates, selectedDate) {
  const sel = document.getElementById("usg-day-select");
  if (!sel) return;
  const datesDesc = [...(recordedDates || [])].sort().reverse();
  if (selectedDate && !datesDesc.includes(selectedDate)) {
    datesDesc.unshift(selectedDate);
  }
  const todayStr = state?.usage?.today_date || "";
  sel.innerHTML = datesDesc
    .map((d) => {
      const label = d === todayStr ? `${d} (Today)` : d;
      return `<option value="${escapeHtml(d)}"${d === selectedDate ? " selected" : ""}>${escapeHtml(label)}</option>`;
    })
    .join("");

  const idx = datesDesc.indexOf(selectedDate);
  const prevBtn = document.getElementById("btn-day-prev");
  const nextBtn = document.getElementById("btn-day-next");
  if (prevBtn) prevBtn.disabled = idx < 0 || idx >= datesDesc.length - 1;
  if (nextBtn) nextBtn.disabled = idx <= 0;
}

function renderDayPanel(dayData) {
  if (!dayData) return;
  cachedDayView = dayData;
  usageSelectedDate = dayData.date;

  syncDaySelectOptions(state?.usage?.recorded_dates || [], dayData.date);

  document.getElementById("day-view-date").textContent = dayData.full_label || dayData.date;
  const pill = document.getElementById("day-status-badge");
  if (pill) {
    if (dayData.status_label) {
      pill.textContent = dayData.status_label;
      pill.classList.remove("hidden");
      pill.classList.toggle("live", Boolean(dayData.is_today));
    } else {
      pill.classList.add("hidden");
    }
  }

  const subEl = document.getElementById("day-view-sub");
  if (subEl) {
    if (!dayData.tracked) {
      subEl.textContent = "No usage data recorded for this date.";
    } else if (dayData.partial) {
      subEl.textContent = `Stored total includes earlier usage (${formatDuration(dayData.post_upgrade_seconds)} recorded in sessions after upgrade).`;
    } else if (dayData.at_least) {
      subEl.textContent = "Marked 'At least' from combined earlier logs.";
    } else if (dayData.is_pre_upgrade) {
      subEl.textContent = "Recorded before hourly and video session tracking.";
    } else {
      subEl.textContent = "Exact session-backed total (active + confirmed video).";
    }
  }

  document.getElementById("day-total-val").textContent = dayData.tracked
    ? `${dayData.at_least ? "At least " : ""}${formatDuration(dayData.total_seconds)}`
    : "No data";

  let videoVal = "Not recorded";
  if (!dayData.tracked) {
    videoVal = "No data";
  } else if (!dayData.video_recorded) {
    videoVal = "Not recorded";
  } else if (dayData.video_note) {
    videoVal = dayData.video_note;
  } else {
    const vSec = dayData.video_seconds || 0;
    const pct = dayData.total_seconds > 0 ? Math.round((vSec / dayData.total_seconds) * 100) : 0;
    videoVal = `${formatDuration(vSec)} (${pct}%)`;
  }
  document.getElementById("day-video-val").textContent = videoVal;

  const noteEl = document.getElementById("day-hourly-note");
  if (noteEl) {
    if (dayData.hourly_note && dayData.has_hourly) {
      noteEl.textContent = dayData.hourly_note;
      noteEl.classList.remove("hidden");
    } else {
      noteEl.classList.add("hidden");
    }
  }

  const chartEl = document.getElementById("day-hourly-chart");
  if (chartEl) {
    if (!dayData.tracked) {
      chartEl.innerHTML = `<div class="hourly-empty-state">No usage recorded on this date.</div>`;
    } else if (!dayData.has_hourly) {
      chartEl.innerHTML = `<div class="hourly-empty-state">Hourly detail not recorded</div>`;
    } else {
      const hours = dayData.hours || [];
      const maxH = Math.max(60, ...hours.map((h) => h.total_seconds || 0));
      const tickSet = new Set([0, 6, 12, 18, 23]);
      chartEl.innerHTML = `
        <div class="hour-bars-grid">
          ${hours
            .map((h) => {
              const tot = h.total_seconds || 0;
              const act = h.active_seconds || 0;
              const vid = h.video_seconds || 0;
              const totPct = tot > 0 ? Math.min(100, (tot / maxH) * 100) : 0;
              const vidFrac = tot > 0 ? (vid / tot) * 100 : 0;
              const actFrac = Math.max(0, 100 - vidFrac);
              const stackStyle = tot > 0 ? `height:${totPct.toFixed(4)}%; min-height:2px;` : "height:0;";
              const vidStyle = vid > 0 ? `height:${vidFrac.toFixed(4)}%;` : "height:0;";
              const actStyle = act > 0 ? `height:${actFrac.toFixed(4)}%;` : "height:0;";
              const tip = `${h.label} · Total: ${formatDuration(tot)} (Active: ${formatDuration(act)}, Video: ${formatDuration(vid)})`;
              return `
                <div class="hour-col">
                  <div class="hour-tooltip">${escapeHtml(tip)}</div>
                  <div class="hour-bar-wrap">
                    <div class="day-bar-stack" style="${stackStyle}">
                      <div class="day-bar-video-seg" style="${vidStyle}"></div>
                      <div class="day-bar-active-seg" style="${actStyle}"></div>
                    </div>
                  </div>
                  <div class="hour-label">${tickSet.has(h.hour) ? h.short_label : "&nbsp;"}</div>
                </div>
              `;
            })
            .join("")}
        </div>
      `;
    }
  }

  const dayApps = dayData.apps || [];
  document.getElementById("day-apps-title").textContent = `All Apps (${dayApps.length})`;
  const metaEl = document.getElementById("day-apps-meta");
  if (metaEl) {
    metaEl.textContent =
      dayData.tracked && dayData.app_sum_seconds !== dayData.total_seconds
        ? `App sum ${formatDuration(dayData.app_sum_seconds)} · Click app`
        : "Click app for daily history";
  }
  renderAppsCollection(document.getElementById("day-apps-list"), dayApps);
}

async function loadWeekView(offset) {
  usageWeekOffset = Math.min(0, Number(offset) || 0);
  if (!window.pywebview?.api) return;
  const data = await window.pywebview.api.get_usage_week(usageWeekOffset);
  renderWeekPanel(data);
}

async function loadDayView(dateStr) {
  if (!dateStr || !window.pywebview?.api) return;
  usageSelectedDate = dateStr;
  const data = await window.pywebview.api.get_usage_day(dateStr);
  renderDayPanel(data);
}

async function openAppHistory(exeName) {
  if (!exeName || !window.pywebview?.api) return;
  const hist = await window.pywebview.api.get_app_history(exeName);
  document.getElementById("app-modal-title").textContent = `${hist.name} (${hist.exe})`;
  document.getElementById("app-modal-sub").textContent =
    `Total: ${hist.has_at_least ? "At least " : ""}${formatDuration(hist.total_seconds)} across ${hist.days_used} recorded day${hist.days_used === 1 ? "" : "s"}`;

  const listEl = document.getElementById("app-modal-list");
  const rows = hist.history || [];
  if (!rows.length) {
    listEl.innerHTML = `<div class="muted small">No recorded usage for this app.</div>`;
  } else {
    const maxSec = Math.max(1, ...rows.map((r) => r.seconds || 0));
    listEl.innerHTML = rows
      .map((r) => {
        const pct = Math.round(((r.seconds || 0) / maxSec) * 100);
        const badge = r.status_label ? `<span class="day-status-pill${r.is_today ? " live" : ""}">${escapeHtml(r.status_label)}</span>` : "";
        let vidLabel;
        if (r.video_seconds === null || r.video_seconds === undefined) {
          vidLabel = "Video: Not recorded";
        } else if (r.partial) {
          vidLabel = `Video: ${formatDuration(r.video_seconds)} (after upgrade)`;
        } else {
          vidLabel = `Video: ${formatDuration(r.video_seconds)}`;
        }
        return `
          <div class="app-history-row">
            <div class="app-history-top">
              <span><strong>${escapeHtml(r.full_label)}</strong> ${badge}</span>
              <span><span class="muted small">${escapeHtml(vidLabel)}</span> &nbsp; <strong>${r.at_least ? "At least " : ""}${formatDuration(r.seconds)}</strong></span>
            </div>
            <div class="progress-bar"><div class="progress-fill" style="width:${pct}%"></div></div>
          </div>
        `;
      })
      .join("");
  }
  openModal("app-history-modal", "#btn-ok-app-modal");
}

function formatMinutes(totalMin) {
  const rounded = Math.round(totalMin);
  const h = Math.floor(rounded / 60);
  const m = rounded % 60;
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

function formatDuration(seconds, fallbackMinutes = 0) {
  if (seconds !== undefined && seconds !== null) {
    const s = Math.max(0, Math.round(seconds));
    if (s > 0 && s < 60) return `${s}s`;
    return formatMinutes(s / 60);
  }
  return formatMinutes(fallbackMinutes);
}

function showToast(message) {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.classList.remove("hidden");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => toast.classList.add("hidden"), 2600);
}

function buildChartGridLines(w, h) {
  return `
    <line x1="0" y1="0" x2="${w}" y2="0" stroke="#2C2E33" stroke-dasharray="3 3" stroke-width="1" vector-effect="non-scaling-stroke" />
    <line x1="0" y1="${h / 2}" x2="${w}" y2="${h / 2}" stroke="#2C2E33" stroke-dasharray="3 3" stroke-width="1" vector-effect="non-scaling-stroke" />
    <line x1="0" y1="${h}" x2="${w}" y2="${h}" stroke="#2C2E33" stroke-width="1" vector-effect="non-scaling-stroke" />
  `;
}

function valuesToPoints(values, w, h, windowSeconds = 60) {
  const maxVal = 100;
  const series = values.length === 1 ? [values[0], values[0]] : values;
  const maxIndex = Math.max(series.length - 1, windowSeconds - 1);
  return series.map((v, i) => {
    const offsetFromRight = series.length - 1 - i;
    const x = w - (offsetFromRight / maxIndex) * w;
    const clamped = Math.max(0, Math.min(maxVal, v));
    const y = h - (clamped / maxVal) * h;
    return [x, y];
  });
}

function renderSparkline(svgId, values) {
  const svg = document.getElementById(svgId);
  if (!svg || !values || values.length === 0) return;
  const w = 300;
  const h = 100;

  const pts = valuesToPoints(values, w, h);
  const startX = pts[0][0].toFixed(1);
  const linePath = pts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPath = `${linePath} L${w},${h} L${startX},${h} Z`;
  const gradId = `${svgId}-grad`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#FF3B52" stop-opacity="0.30" />
        <stop offset="100%" stop-color="#FF3B52" stop-opacity="0.02" />
      </linearGradient>
    </defs>
    ${buildChartGridLines(w, h)}
    <path d="${areaPath}" fill="url(#${gradId})" />
    <path d="${linePath}" fill="none" stroke="#FF3B52" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linecap="round" stroke-linejoin="round" />
  `;
}

function renderOverviewDualChart(cpuValues, ramValues) {
  const svg = document.getElementById("chart-overview-dual");
  if (!svg || !cpuValues?.length || !ramValues?.length) return;
  const w = 360;
  const h = 100;

  const cpuPts = valuesToPoints(cpuValues, w, h);
  const ramPts = valuesToPoints(ramValues, w, h);

  const startX = cpuPts[0][0].toFixed(1);
  const cpuLine = cpuPts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const ramLine = ramPts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const cpuArea = `${cpuLine} L${w},${h} L${startX},${h} Z`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="ov-cpu-grad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#FF3B52" stop-opacity="0.32" />
        <stop offset="100%" stop-color="#FF3B52" stop-opacity="0.02" />
      </linearGradient>
    </defs>
    ${buildChartGridLines(w, h)}
    <path d="${cpuArea}" fill="url(#ov-cpu-grad)" />
    <path d="${ramLine}" fill="none" stroke="#A6A8AD" stroke-width="1.8" vector-effect="non-scaling-stroke" stroke-dasharray="4 3" stroke-linecap="round" />
    <path d="${cpuLine}" fill="none" stroke="#FF3B52" stroke-width="2.2" vector-effect="non-scaling-stroke" stroke-linecap="round" stroke-linejoin="round" />
  `;
}

function setRingGauge(arcId, pct) {
  const arc = document.getElementById(arcId);
  if (!arc) return;
  const circumference = 2 * Math.PI * 27;
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  const offset = circumference * (1 - clamped / 100);
  arc.style.strokeDasharray = circumference.toFixed(2);
  arc.style.strokeDashoffset = offset.toFixed(2);
}

function getVisibleProcessRowLimit(listEl) {
  const h = listEl?.clientHeight || 0;
  if (h <= 0) return window.innerWidth >= 960 && window.innerHeight >= 660 ? 10 : 5;
  return Math.max(4, Math.min(10, Math.floor(h / 20)));
}

function renderTopProcesses(procs) {
  const cpuEl = document.getElementById("ov-procs-cpu");
  const memEl = document.getElementById("ov-procs-mem");
  if (!cpuEl || !memEl) return;

  const cpuLimit = getVisibleProcessRowLimit(cpuEl);
  const memLimit = getVisibleProcessRowLimit(memEl);
  const byCpu = (procs?.by_cpu || []).slice(0, cpuLimit);
  const byMem = (procs?.by_memory || []).slice(0, memLimit);

  cpuEl.innerHTML = byCpu.length
    ? byCpu
        .map(
          (p) => `
          <div class="proc-row" title="${escapeHtml(p.name)}">
            <span class="proc-name">${escapeHtml(p.name)}</span>
            <span class="proc-val">${Number(p.cpu_pct).toFixed(1)}%</span>
          </div>`
        )
        .join("")
    : `<div class="muted small">Sampling...</div>`;

  memEl.innerHTML = byMem.length
    ? byMem
        .map(
          (p) => `
          <div class="proc-row" title="${escapeHtml(p.name)}">
            <span class="proc-name">${escapeHtml(p.name)}</span>
            <span class="proc-val">${Math.round(p.mem_mb)} MB</span>
          </div>`
        )
        .join("")
    : `<div class="muted small">Sampling...</div>`;
}

function renderOverview(data) {
  const ov = data.overview;
  const perf = data.performance;
  document.getElementById("stage-badge").textContent = data.stage;
  const devModelEl = document.getElementById("dev-model");
  const devSpecsEl = document.getElementById("dev-specs");
  const specsStr = `${data.device.cpu} · ${data.device.gpu} · ${data.device.ram} · ${data.device.os}`;
  devModelEl.textContent = data.device.model;
  devModelEl.title = data.device.model;
  devSpecsEl.textContent = specsStr;
  devSpecsEl.title = specsStr;

  document.getElementById("toggle-startup").checked = Boolean(data.settings?.start_with_windows);

  document.getElementById("ov-cpu-pct").textContent = `${ov.cpu_pct}%`;
  setRingGauge("ring-cpu", ov.cpu_pct);
  document.getElementById("ov-cpu-temp").textContent = `Temp: ${ov.cpu_temp}`;

  document.getElementById("ov-ram-pct").textContent = `${ov.ram_pct}%`;
  setRingGauge("ring-ram", ov.ram_pct);
  document.getElementById("ov-ram-sub").textContent = `${ov.ram_used_gb} / ${ov.ram_total_gb} GB`;

  const gpuAvailable = ov.gpu_available !== false;
  const ovGpuTitleEl = document.getElementById("ov-gpu-title");
  ovGpuTitleEl.textContent = "GPU";
  ovGpuTitleEl.title = data.device.gpu || "GPU";
  const ovGpuValEl = document.getElementById("ov-gpu-pct");
  const gpuTooltip =
    ov.gpu_pct_tooltip ||
    (ov.gpu_pct_source === "pdh"
      ? "Busiest GPU engine, like Task Manager"
      : "NVML fallback (Windows GPU counters unavailable)");
  if (gpuAvailable) {
    ovGpuValEl.textContent = `${ov.gpu_pct}%`;
    ovGpuValEl.title = gpuTooltip;
    ovGpuValEl.classList.remove("value-na");
    setRingGauge("ring-gpu", ov.gpu_pct);
    document.getElementById("ov-gpu-temp").textContent = `Temp: ${ov.gpu_temp}`;
  } else {
    ovGpuValEl.textContent = "Not available";
    ovGpuValEl.title = "No NVIDIA GPU";
    ovGpuValEl.classList.add("value-na");
    setRingGauge("ring-gpu", 0);
    document.getElementById("ov-gpu-temp").textContent = "No NVIDIA GPU";
  }

  document.getElementById("ov-disk-sub").textContent = `${ov.disk_type || "Disk"} activity`;
  document.getElementById("ov-disk-pct").textContent = `${ov.disk_pct}%`;
  setRingGauge("ring-disk", ov.disk_pct);

  const hasBat = ov.battery_pct !== null && ov.battery_pct !== undefined;
  const ovBatEl = document.getElementById("ov-battery-pct");
  ovBatEl.textContent = hasBat ? `${ov.battery_pct}%` : "Not available";
  ovBatEl.classList.toggle("value-na", !hasBat);
  document.getElementById("ov-battery-state").textContent = ov.battery_state || "No battery detected";
  document.getElementById("ov-battery-health").textContent = `Health: ${ov.battery_health}`;

  document.getElementById("ov-screen-time").textContent =
    formatDuration(ov.screen_time_today_sec, ov.screen_time_today_min);
  document.getElementById("ov-uptime").textContent = `Windows uptime: ${formatMinutes(ov.uptime_today_min)}`;

  const drv = ov.primary_drive;
  document.getElementById("ov-drive-label").textContent = `Primary Drive (${drv.letter})`;
  document.getElementById("ov-drive-free").textContent = `${drv.free_gb} GB free`;
  document.getElementById("ov-drive-used").textContent = `${drv.used_gb} GB used of ${drv.total_gb} GB`;
  document.getElementById("ov-drive-bar").style.width = `${drv.used_pct}%`;

  document.getElementById("ov-chart-window").textContent = perf.window_label || "Last 60 seconds";
  document.getElementById("ov-chart-cpu-now").textContent = `${ov.cpu_pct}%`;
  document.getElementById("ov-chart-ram-now").textContent = `${ov.ram_pct}%`;
  renderOverviewDualChart(perf.cpu_history, perf.ram_history);
  renderTopProcesses(ov.top_processes);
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

  const gpuAvailable = ov.gpu_available !== false;
  const gpuLabelName = perf.gpu_name || data.device.gpu;
  document.getElementById("perf-gpu-label").textContent =
    gpuLabelName && gpuLabelName !== "GPU" ? `GPU · ${gpuLabelName}` : "GPU";
  const perfGpuValEl = document.getElementById("perf-gpu-val");
  perfGpuValEl.textContent = gpuAvailable ? `${ov.gpu_pct}%` : "Not available";
  perfGpuValEl.title = gpuAvailable
    ? ov.gpu_pct_tooltip ||
      (ov.gpu_pct_source === "pdh"
        ? "Busiest GPU engine, like Task Manager"
        : "NVML fallback (Windows GPU counters unavailable)")
    : "No NVIDIA GPU";
  perfGpuValEl.classList.toggle("value-na", !gpuAvailable);
  const clockPart = perf.gpu_clock_mhz !== null && perf.gpu_clock_mhz !== undefined
    ? ` · ${perf.gpu_clock_mhz} MHz`
    : "";
  document.getElementById("perf-gpu-meta").textContent = gpuAvailable
    ? `${ov.gpu_vram_gb} / ${ov.gpu_vram_total_gb} GB VRAM${clockPart}`
    : "NVIDIA GPU telemetry not available";
  document.getElementById("perf-gpu-temp").textContent = gpuAvailable ? ov.gpu_temp : "Not available";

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
  const todayRow = history.find((d) => d.is_today) || history[history.length - 1] || { active_seconds: 0, active_minutes: 0, uptime_minutes: 0 };
  const completedDays = history.filter((d, idx) => d.tracked && (d.is_today !== undefined ? !d.is_today : idx < history.length - 1));
  const avgActiveSec =
    completedDays.length > 0
      ? completedDays.reduce((sum, d) => sum + (d.active_seconds || 0), 0) / completedDays.length
      : 0;

  const liveUptimeMin =
    usg.live_uptime_min !== undefined && usg.live_uptime_min !== null
      ? usg.live_uptime_min
      : data.overview.uptime_today_min;

  document.getElementById("usg-today").textContent =
    formatDuration(todayRow.active_seconds, todayRow.active_minutes);
  const todayStatusEl = document.getElementById("usg-today-status");
  if (todayStatusEl) {
    todayStatusEl.textContent = todayRow.status_label || "In progress";
  }
  document.getElementById("usg-uptime").textContent = formatMinutes(liveUptimeMin);
  const hasAtLeast = completedDays.some((d) => Boolean(d.at_least));
  if (completedDays.length > 0) {
    const avgLabel = formatDuration(avgActiveSec, 0);
    document.getElementById("usg-avg").textContent = hasAtLeast ? `At least ${avgLabel}` : avgLabel;
    document.getElementById("usg-avg-days").textContent =
      (completedDays.length === 1 ? "From 1 completed day" : `From ${completedDays.length} completed days`) +
      (hasAtLeast ? " (includes 'At least' days)" : "");
  } else {
    document.getElementById("usg-avg").textContent = "Not enough data";
    document.getElementById("usg-avg-days").textContent = "Needs 1 completed day";
  }

  if (!usageSelectedDate && usg.today_date) {
    usageSelectedDate = usg.today_date;
  }

  const nowMs = Date.now();
  const isUsageActive = document.getElementById("tab-usage")?.classList.contains("active");
  if (!cachedWeekView || (isUsageActive && usageViewMode === "week" && usageWeekOffset === 0 && nowMs - usageLastAutoRefresh >= 2000)) {
    usageLastAutoRefresh = nowMs;
    loadWeekView(usageWeekOffset);
  } else if (isUsageActive && usageViewMode === "day" && usageSelectedDate === usg.today_date && nowMs - usageLastAutoRefresh >= 2000) {
    usageLastAutoRefresh = nowMs;
    loadDayView(usageSelectedDate);
  }
}

function buildDonutSvg(usedPct) {
  const r = 27;
  const circ = 2 * Math.PI * r;
  const clamped = Math.max(0, Math.min(100, Number(usedPct) || 0));
  const offset = circ * (1 - clamped / 100);
  return `
    <div class="drive-donut-wrap">
      <svg class="ring-svg" viewBox="0 0 68 68" aria-hidden="true">
        <circle class="ring-track" cx="34" cy="34" r="${r}" />
        <circle class="ring-arc" cx="34" cy="34" r="${r}" style="stroke-dasharray:${circ.toFixed(2)}; stroke-dashoffset:${offset.toFixed(2)};" />
      </svg>
    </div>
  `;
}

function renderStorage(data) {
  const drives = data.storage.drives || [];
  const totalUsed = drives.reduce((s, d) => s + d.used_gb, 0);
  const totalFree = drives.reduce((s, d) => s + d.free_gb, 0);
  const totalCap = drives.reduce((s, d) => s + d.total_gb, 0);
  const totalPct = totalCap > 0 ? (totalUsed / totalCap) * 100 : 0;
  const totalFreePct = Math.max(0, 100 - totalPct);

  document.getElementById("storage-total-pct").textContent = `${totalPct.toFixed(0)}% used`;
  document.getElementById("storage-total-bar").style.width = `${totalPct.toFixed(1)}%`;
  setRingGauge("ring-storage-total", totalPct);
  document.getElementById("storage-total-used").textContent = `${totalUsed.toFixed(0)} GB used`;
  document.getElementById("storage-total-free").textContent = `${totalFree.toFixed(0)} GB free`;
  document.getElementById("storage-total-cap").textContent =
    `${totalCap.toLocaleString(undefined, { maximumFractionDigits: 0 })} GB total`;
  document.getElementById("storage-total-used-legend").textContent = `Used (${totalPct.toFixed(1)}%)`;
  document.getElementById("storage-total-free-legend").textContent = `Free (${totalFreePct.toFixed(1)}%)`;

  const container = document.getElementById("drives-container");
  container.innerHTML = drives
    .map(
      (d) => {
        const freePct = Math.max(0, 100 - (Number(d.used_pct) || 0));
        return `
      <div class="card drive-card">
        <div class="drive-top">
          <div>
            <div class="drive-title">${escapeHtml(d.letter)} ${escapeHtml(d.label)}</div>
            <div class="muted small">${escapeHtml(d.fs)} Volume</div>
          </div>
          <span class="badge-accent">${d.used_pct.toFixed(0)}% used</span>
        </div>
        <div class="drive-visual-row">
          ${buildDonutSvg(d.used_pct)}
          <div class="drive-metrics-col">
            <div class="drive-big-nums">${d.used_gb} GB used <span class="muted">·</span> ${d.free_gb} GB free <span class="muted">·</span> ${d.total_gb} GB total</div>
            <div class="progress-bar"><div class="progress-fill" style="width:${d.used_pct}%"></div></div>
            <div class="drive-legend-row">
              <span class="legend-item"><span class="legend-swatch legend-cpu"></span>Used (${d.used_pct.toFixed(1)}%)</span>
              <span class="legend-item"><span class="legend-swatch legend-uptime"></span>Free (${freePct.toFixed(1)}%)</span>
            </div>
          </div>
        </div>
      </div>
    `;
      }
    )
    .join("");
}

function getVisibleCleanerItems() {
  return state?.cleaner?.items || [];
}

function renderCleanerDetails() {
  const metaEl = document.getElementById("detail-meta");
  const pathEl = document.getElementById("detail-path");
  const item =
    getVisibleCleanerItems().find((i) => i.id === inspectedCleanerId) ||
    selectedCleanerMap.get(inspectedCleanerId);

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
  const eligible = visibleItems.filter((i) => !i.temp_protected_recent);
  if (!eligible.length) {
    chkAll.checked = false;
    chkAll.indeterminate = false;
    return;
  }
  const checkedCount = eligible.filter((i) => selectedCleanerMap.has(i.id)).length;
  chkAll.checked = checkedCount === eligible.length;
  chkAll.indeterminate = checkedCount > 0 && checkedCount < eligible.length;
}

function getSelectedSummaryStats() {
  let totalBytes = 0;
  const byCat = new Map();
  for (const item of selectedCleanerMap.values()) {
    const sz = item.size_bytes || 0;
    totalBytes += sz;
    const cat = item.category || "Other";
    const entry = byCat.get(cat) || { category: cat, count: 0, bytes: 0 };
    entry.count += 1;
    entry.bytes += sz;
    byCat.set(cat, entry);
  }
  return {
    count: selectedCleanerMap.size,
    totalBytes,
    categories: Array.from(byCat.values()).sort((a, b) => b.bytes - a.bytes),
  };
}

function updateSelectViewBanner(cleaner) {
  const bannerEl = document.getElementById("cleaner-select-view-banner");
  const textEl = document.getElementById("cleaner-select-view-text");
  const btnEl = document.getElementById("btn-select-all-in-view");
  if (!bannerEl || !textEl || !btnEl) return;

  const visibleItems = getVisibleCleanerItems();
  const pageEligible = visibleItems.filter((i) => !i.temp_protected_recent);
  const pageEligibleCount = pageEligible.length;
  const allPageChecked =
    pageEligibleCount > 0 && pageEligible.every((i) => selectedCleanerMap.has(i.id));
  const totalEligibleInView = cleaner?.eligible_matching_count ?? pageEligibleCount;
  const totalEligibleBytes = cleaner?.eligible_matching_bytes ?? 0;

  if (!cleaner?.scanned || !allPageChecked || totalEligibleInView <= pageEligibleCount) {
    bannerEl.classList.add("hidden");
    return;
  }

  if (cleanerViewAllSelected && selectedCleanerMap.size >= totalEligibleInView) {
    textEl.textContent = `All ${totalEligibleInView.toLocaleString()} eligible files in this view (${formatBytes(totalEligibleBytes)}) are selected.`;
    btnEl.classList.add("hidden");
  } else {
    textEl.textContent = `${pageEligibleCount.toLocaleString()} ${pageEligibleCount === 1 ? "file" : "files"} on this page selected. Select all ${totalEligibleInView.toLocaleString()} eligible files in this view (${formatBytes(totalEligibleBytes)})?`;
    btnEl.classList.remove("hidden");
  }
  bannerEl.classList.remove("hidden");
}

function updateSelectionSummary() {
  let totalBytes = 0;
  for (const item of selectedCleanerMap.values()) {
    totalBytes += item.size_bytes || 0;
  }
  const count = selectedCleanerMap.size;

  document.getElementById("cleaner-selected-summary").textContent =
    `Selected: ${count.toLocaleString()} ${count === 1 ? "file" : "files"} (${formatBytes(totalBytes)})`;

  const clearBtn = document.getElementById("btn-clear-selection");
  if (clearBtn) clearBtn.classList.toggle("hidden", count === 0 || batchDeleteRunning);

  const btn = document.getElementById("btn-delete-selected");
  const btnLbl = document.getElementById("btn-delete-label");
  if (btnLbl) btnLbl.textContent = `Move to Bin (${count.toLocaleString()})`;
  else btn.textContent = `Move to Bin (${count.toLocaleString()})`;
  btn.disabled = count === 0 || !state?.cleaner?.deletion_enabled || batchDeleteRunning;

  syncSelectAllCheckbox(getVisibleCleanerItems());
  updateSelectViewBanner(state?.cleaner);
}

function renderCategoryPills(cleaner) {
  const pillsEl = document.getElementById("cleaner-category-pills");
  const totals = cleaner.category_totals || [];
  if (!cleaner.scanned || !totals.length) {
    pillsEl.classList.add("hidden");
    pillsEl.innerHTML = "";
    return;
  }

  pillsEl.classList.remove("hidden");
  pillsEl.innerHTML = totals
    .map((c) => {
      const activeCls = c.category === cleanerCategory ? "active" : "";
      const label = c.category === "All" ? "All categories" : c.category;
      return `<button type="button" class="cat-pill ${activeCls}" data-cat="${escapeHtml(c.category)}">${escapeHtml(label)} (${c.count.toLocaleString()} · ${formatBytes(c.bytes)})</button>`;
    })
    .join("");

  pillsEl.querySelectorAll(".cat-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      cleanerCategory = btn.dataset.cat;
      cleanerViewAllSelected = false;
      loadCleanerPage(1);
    });
  });
}

function formatReasonSummary(reasonsObj) {
  const entries = Object.entries(reasonsObj || {});
  if (!entries.length) return "";
  return " (" + entries.map(([reason, count]) => `${reason}: ${count}`).join(", ") + ")";
}

function renderCleanerResultBanner(res) {
  const el = document.getElementById("cleaner-result-banner");
  if (!el) return;
  if (!res) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  if (res.blocked_by_capacity || (res.ok === false && res.error)) {
    el.textContent = res.error;
    el.classList.remove("hidden");
    return;
  }
  const moved = res.moved_count ?? res.deleted_count ?? 0;
  const movedBytes = res.moved_bytes ?? res.deleted_bytes ?? 0;
  const skipped = res.skipped_count ?? res.skipped_in_use ?? 0;
  const failed = res.failed_count ?? res.errors ?? 0;
  const skipText = `${skipped.toLocaleString()}${formatReasonSummary(res.skipped_reasons)}`;
  const failText = `${failed.toLocaleString()}${formatReasonSummary(res.failed_reasons)}`;
  const extra = [];
  if (res.cancelled && (res.cancelled_remaining ?? 0) > 0) {
    extra.push(`Cancelled: ${res.cancelled_remaining.toLocaleString()} not processed`);
  }
  if (res.systemic_stopped && res.systemic_error) {
    extra.push(`Stopped: ${res.systemic_error}`);
  }
  const extraStr = extra.length ? ` · ${extra.join(" · ")}` : "";
  el.textContent = `Moved: ${moved.toLocaleString()} (${formatBytes(movedBytes)}) · Skipped: ${skipText} · Failed: ${failText}${extraStr}`;
  el.classList.remove("hidden");
}

function renderBrowserWarning(cleaner) {
  const warnEl = document.getElementById("cleaner-browser-warn");
  const running = cleaner.running_browsers || [];
  if (!running.length) {
    warnEl.classList.add("hidden");
    warnEl.textContent = "";
    return;
  }
  warnEl.classList.remove("hidden");
  warnEl.textContent =
    `Running browser warning: ${running.join(", ")} ${running.length === 1 ? "is" : "are"} currently open — active cache files may be in use until closed.`;
}

function renderInstallerWarning(cleaner) {
  const warnEl = document.getElementById("cleaner-installer-warn");
  if (!warnEl) return;
  const running = cleaner.running_installers || [];
  if (!running.length) {
    warnEl.classList.add("hidden");
    warnEl.textContent = "";
    return;
  }
  warnEl.classList.remove("hidden");
  warnEl.textContent =
    `Installer or setup process running (${running.join(", ")}) — Temp files from the last 24 hours are protected, and it is safest to finish setup before cleaning.`;
}

function renderScannedFoldersModal(cleaner) {
  const folders = cleaner.scanned_folders || [];
  const btnFolders = document.getElementById("btn-view-folders");
  btnFolders.textContent = `Scanned Folders (${folders.length})`;
  btnFolders.disabled = !cleaner.scanned || folders.length === 0;

  const listEl = document.getElementById("folders-modal-list");
  if (!folders.length) {
    listEl.innerHTML = `<div class="muted small">Run a scan to view the exact scanned folders.</div>`;
    return;
  }
  listEl.innerHTML = folders
    .map(
      (f) => `
      <div class="bin-item">
        <div class="min-w-0">
          <div><span class="badge-muted">${escapeHtml(f.category)}</span></div>
          <div class="muted small" style="word-break: break-all; margin-top: 3px; user-select: text;">${escapeHtml(f.path)}</div>
        </div>
      </div>
    `
    )
    .join("");
}

function renderCleaner(data) {
  const cleaner = data.cleaner;
  cleanerPage = cleaner.page || 1;

  const labelEl = document.getElementById("cleaner-mode-label");
  const breakdownEl = document.getElementById("cleaner-breakdown");
  if (cleaner.scanned) {
    const total = cleaner.total_files ?? 0;
    const eligibleTotal = cleaner.eligible_total ?? total;
    const protectedTotal = cleaner.protected_recent_total ?? Math.max(0, total - eligibleTotal);
    const reparseTotal = cleaner.skipped_reparse ?? 0;
    const sizeText = formatBytes(cleaner.total_bytes || 0);
    const skipNote = reparseTotal
      ? ` · Skipped ${reparseTotal} links/junctions`
      : "";
    const sandboxPrefix = cleaner.sandbox_mode ? "Sandbox Mode · " : "";
    labelEl.textContent = `${sandboxPrefix}Found ${total.toLocaleString()} files (${sizeText})${skipNote}`;
    if (breakdownEl) {
      breakdownEl.textContent =
        `Found ${total.toLocaleString()} · Eligible ${eligibleTotal.toLocaleString()} · ` +
        `Protected or too recent ${protectedTotal.toLocaleString()} · Links/junctions skipped ${reparseTotal.toLocaleString()}`;
      breakdownEl.classList.remove("hidden");
    }
  } else {
    labelEl.textContent = cleaner.mode;
    if (breakdownEl) {
      breakdownEl.classList.add("hidden");
      breakdownEl.textContent = "";
    }
  }

  renderBrowserWarning(cleaner);
  renderInstallerWarning(cleaner);
  renderCategoryPills(cleaner);
  renderScannedFoldersModal(cleaner);

  const visibleItems = getVisibleCleanerItems();
  const tbody = document.getElementById("cleaner-tbody");
  if (!visibleItems.length) {
    const emptyMsg = cleaner.scanned
      ? "No files match this filter."
      : "Click Scan to inspect %LOCALAPPDATA%\\Temp and Browser Cache folders (nothing is pre-selected).";
    tbody.innerHTML = `
      <tr>
        <td colspan="5" style="text-align:center; padding: 24px 12px; color: var(--text-muted);">
          ${emptyMsg}
        </td>
      </tr>
    `;
  } else {
    tbody.innerHTML = visibleItems
      .map((item) => {
        const checked = selectedCleanerMap.has(item.id) ? "checked" : "";
        const disabledAttr = item.temp_protected_recent
          ? 'disabled title="Protected: Temp file created or modified within 24 hours"'
          : "";
        const rowCls = item.id === inspectedCleanerId ? "row-inspected" : "";
        const catLabel = item.temp_protected_recent
          ? `${escapeHtml(item.category)} · &lt;24h`
          : escapeHtml(item.category);
        return `
          <tr class="${rowCls}" data-id="${escapeHtml(item.id)}">
            <td><input type="checkbox" class="cleaner-chk" data-id="${escapeHtml(item.id)}" aria-label="Select ${escapeHtml(item.path)}" ${checked} ${disabledAttr} /></td>
            <td><span class="badge-muted">${catLabel}</span></td>
            <td class="path-cell" title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</td>
            <td style="text-align:right;">${formatBytes(item.size_bytes)}</td>
            <td class="date-cell" style="text-align:right; color: var(--text-secondary);">${escapeHtml(item.modified)}</td>
          </tr>
        `;
      })
      .join("");
  }

  tbody.querySelectorAll("tr[data-id]").forEach((row) => {
    row.addEventListener("click", (e) => {
      if (e.target.closest("input[type='checkbox']")) return;
      inspectedCleanerId = row.dataset.id;
      tbody.querySelectorAll("tr[data-id]").forEach((r) => {
        r.classList.toggle("row-inspected", r.dataset.id === inspectedCleanerId);
      });
      renderCleanerDetails();
    });
  });

  tbody.querySelectorAll(".cleaner-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      const itemObj = visibleItems.find((x) => x.id === id);
      if (itemObj?.temp_protected_recent) {
        e.target.checked = false;
        return;
      }
      inspectedCleanerId = id;
      if (e.target.checked && itemObj) {
        selectedCleanerMap.set(id, itemObj);
      } else {
        selectedCleanerMap.delete(id);
        cleanerViewAllSelected = false;
      }
      tbody.querySelectorAll("tr[data-id]").forEach((r) => {
        r.classList.toggle("row-inspected", r.dataset.id === inspectedCleanerId);
      });
      renderCleanerDetails();
      updateSelectionSummary();
    });
  });

  const totalPages = cleaner.total_pages || 1;
  const totalMatching = cleaner.total_matching ?? visibleItems.length;
  const startIdx = totalMatching === 0 ? 0 : (cleanerPage - 1) * (cleaner.page_size || CLEANER_PAGE_SIZE) + 1;
  const endIdx = totalMatching === 0 ? 0 : startIdx + visibleItems.length - 1;
  document.getElementById("cleaner-page-info").textContent = cleaner.scanned
    ? `Page ${cleanerPage} of ${totalPages} · Showing ${startIdx.toLocaleString()}–${endIdx.toLocaleString()} of ${totalMatching.toLocaleString()}`
    : "Page 1 of 1";
  document.getElementById("btn-page-prev").disabled = !cleaner.scanned || cleanerPage <= 1;
  document.getElementById("btn-page-next").disabled = !cleaner.scanned || cleanerPage >= totalPages;

  renderCleanerDetails();
  updateSelectionSummary();
}

async function loadCleanerPage(page) {
  if (!window.pywebview?.api || !state?.cleaner?.scanned) return;
  const paged = await window.pywebview.api.get_cleaner_page(
    page,
    CLEANER_PAGE_SIZE,
    cleanerCategory,
    cleanerFilter24h
  );
  state.cleaner = paged;
  renderCleaner(state);
}

function applyMaximizeUI(maximized) {
  const shell = document.getElementById("app-shell");
  const btn = document.getElementById("btn-maximize");
  const iconMax = document.getElementById("icon-maximize");
  const iconRes = document.getElementById("icon-restore");
  if (!shell || !btn || !iconMax || !iconRes) return;

  shell.classList.toggle("maximized", Boolean(maximized));
  iconMax.classList.toggle("hidden", Boolean(maximized));
  iconRes.classList.toggle("hidden", !maximized);
  btn.title = maximized ? "Restore" : "Maximise";
  btn.setAttribute("aria-label", maximized ? "Restore" : "Maximise");
}

function getActiveTabName() {
  return document.querySelector(".tab-btn.active")?.dataset.tab || "overview";
}

function renderVisibleTab(data, tabName = getActiveTabName()) {
  if (!data) return;
  if (tabName === "overview") {
    renderOverview(data);
  } else if (tabName === "performance") {
    renderPerformance(data);
  } else if (tabName === "usage") {
    renderUsage(data);
  } else if (tabName === "storage") {
    renderStorage(data);
  } else if (tabName === "cleaner") {
    if (!cleanerRenderedOnce) {
      cleanerRenderedOnce = true;
      renderCleaner(data);
    } else {
      renderBrowserWarning(data.cleaner);
      renderInstallerWarning(data.cleaner);
    }
  }
}

function stopPollTimer() {
  if (pollTimerId !== null) {
    clearInterval(pollTimerId);
    pollTimerId = null;
  }
}

function startPollTimer() {
  if (uiPaused || document.hidden || pollTimerId !== null) return;
  pollTimerId = setInterval(refreshLiveSections, 1000);
}

window.setUiPaused = function setUiPaused(paused) {
  const next = Boolean(paused);
  window.__initialUiPaused = next;
  if (uiPaused === next && ((next && pollTimerId === null) || (!next && pollTimerId !== null))) {
    return;
  }
  uiPaused = next;
  if (uiPaused) {
    stopPollTimer();
  } else if (!document.hidden) {
    startPollTimer();
    refreshLiveSections();
  }
};

function activateTab(btn) {
  if (!btn) return;
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.remove("active");
    b.setAttribute("aria-selected", "false");
  });
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  btn.classList.add("active");
  btn.setAttribute("aria-selected", "true");
  const tabName = btn.dataset.tab || "overview";
  document.getElementById(`tab-${tabName}`)?.classList.add("active");
  btn.scrollIntoView({ block: "nearest", inline: "nearest" });
  if (state) {
    renderVisibleTab(state, tabName);
  }
  if (tabName === "usage") {
    if (usageViewMode === "day" && usageSelectedDate) {
      loadDayView(usageSelectedDate);
    } else {
      loadWeekView(usageWeekOffset);
    }
  } else if (!uiPaused && !document.hidden) {
    refreshLiveSections();
  }
}

function wireEvents() {
  const tabButtons = Array.from(document.querySelectorAll(".tab-btn"));
  tabButtons.forEach((btn, idx) => {
    btn.addEventListener("click", () => activateTab(btn));
    btn.addEventListener("focus", () => {
      btn.scrollIntoView({ block: "nearest", inline: "nearest" });
    });
    btn.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") {
        e.preventDefault();
        const next = tabButtons[(idx + 1) % tabButtons.length];
        next.focus();
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        const prev = tabButtons[(idx - 1 + tabButtons.length) % tabButtons.length];
        prev.focus();
      } else if (e.key === "Home") {
        e.preventDefault();
        tabButtons[0].focus();
      } else if (e.key === "End") {
        e.preventDefault();
        tabButtons[tabButtons.length - 1].focus();
      }
    });
  });

  document.addEventListener("keydown", (e) => {
    if (!activeModalId) return;
    const modalEl = document.getElementById(activeModalId);
    if (!modalEl || modalEl.classList.contains("hidden")) {
      activeModalId = null;
      return;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      closeModal(activeModalId);
      return;
    }
    if (e.key === "Tab") {
      const focusable = getFocusableInModal(modalEl);
      if (!focusable.length) {
        e.preventDefault();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (e.shiftKey && (document.activeElement === first || !modalEl.contains(document.activeElement))) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (document.activeElement === last || !modalEl.contains(document.activeElement))) {
        e.preventDefault();
        first.focus();
      }
    }
  });

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop && backdrop.id) {
        closeModal(backdrop.id);
      }
    });
  });

  document.getElementById("btn-usage-week")?.addEventListener("click", () => {
    setUsageMode("week");
    loadWeekView(usageWeekOffset);
  });

  document.getElementById("btn-usage-day")?.addEventListener("click", () => {
    setUsageMode("day");
    const target = usageSelectedDate || state?.usage?.today_date || (state?.usage?.recorded_dates || []).slice(-1)[0];
    if (target) loadDayView(target);
  });

  document.getElementById("btn-week-prev")?.addEventListener("click", () => {
    loadWeekView(usageWeekOffset - 1);
  });

  document.getElementById("btn-week-next")?.addEventListener("click", () => {
    loadWeekView(usageWeekOffset + 1);
  });

  document.getElementById("usg-day-select")?.addEventListener("change", (e) => {
    if (e.target.value) loadDayView(e.target.value);
  });

  document.getElementById("btn-day-prev")?.addEventListener("click", () => {
    const datesDesc = [...(state?.usage?.recorded_dates || [])].sort().reverse();
    const idx = datesDesc.indexOf(usageSelectedDate);
    if (idx >= 0 && idx + 1 < datesDesc.length) loadDayView(datesDesc[idx + 1]);
  });

  document.getElementById("btn-day-next")?.addEventListener("click", () => {
    const datesDesc = [...(state?.usage?.recorded_dates || [])].sort().reverse();
    const idx = datesDesc.indexOf(usageSelectedDate);
    if (idx > 0) loadDayView(datesDesc[idx - 1]);
  });

  document.getElementById("weekly-bars")?.addEventListener("click", (e) => {
    const col = e.target.closest(".day-col[data-day-date]");
    if (!col) return;
    const dStr = col.getAttribute("data-day-date");
    if (dStr) {
      setUsageMode("day");
      loadDayView(dStr);
    }
  });

  ["top-apps-list", "day-apps-list"].forEach((listId) => {
    document.getElementById(listId)?.addEventListener("click", (e) => {
      const row = e.target.closest(".app-row-clickable[data-app-exe]");
      if (!row) return;
      openAppHistory(row.getAttribute("data-app-exe"));
    });
  });

  document.getElementById("btn-close-app-modal")?.addEventListener("click", () => {
    closeModal("app-history-modal");
  });

  document.getElementById("btn-ok-app-modal")?.addEventListener("click", () => {
    closeModal("app-history-modal");
  });

  document.getElementById("btn-minimize").addEventListener("click", () => {
    window.pywebview?.api.minimize_window();
  });

  async function handleToggleMaximize() {
    if (!window.pywebview?.api) return;
    const res = await window.pywebview.api.toggle_maximize();
    applyMaximizeUI(res?.maximized);
  }

  document.getElementById("btn-maximize").addEventListener("click", handleToggleMaximize);

  let resizeSyncTimer = null;
  window.addEventListener("resize", () => {
    if (getActiveTabName() === "overview" && state?.overview?.top_processes) {
      renderTopProcesses(state.overview.top_processes);
    }
    clearTimeout(resizeSyncTimer);
    resizeSyncTimer = setTimeout(async () => {
      if (!window.pywebview?.api) return;
      const res = await window.pywebview.api.get_window_state();
      applyMaximizeUI(res?.maximized);
    }, 120);
  });

  const EDGE_PX = 6;
  const CORNER_PX = 12;
  function getResizeHitTest(e) {
    const shell = document.getElementById("app-shell");
    if (shell?.classList.contains("maximized")) return null;
    const w = window.innerWidth;
    const h = window.innerHeight;
    const x = e.clientX;
    const y = e.clientY;
    const nearLeft = x <= CORNER_PX;
    const nearRight = x >= w - CORNER_PX;
    const nearTop = y <= CORNER_PX;
    const nearBottom = y >= h - CORNER_PX;

    if (nearTop && nearLeft) return { ht: 13, cursor: "nwse-resize" };
    if (nearTop && nearRight) return { ht: 14, cursor: "nesw-resize" };
    if (nearBottom && nearLeft) return { ht: 16, cursor: "nesw-resize" };
    if (nearBottom && nearRight) return { ht: 17, cursor: "nwse-resize" };

    if (x <= EDGE_PX) return { ht: 10, cursor: "ew-resize" };
    if (x >= w - EDGE_PX) return { ht: 11, cursor: "ew-resize" };
    if (y <= EDGE_PX) return { ht: 12, cursor: "ns-resize" };
    if (y >= h - EDGE_PX) return { ht: 15, cursor: "ns-resize" };
    return null;
  }

  let lastResizeCursor = "";
  window.addEventListener("mousemove", (e) => {
    const hit = getResizeHitTest(e);
    const nextCursor = hit ? hit.cursor : "";
    if (nextCursor !== lastResizeCursor) {
      lastResizeCursor = nextCursor;
      document.documentElement.style.cursor = nextCursor;
    }
  });

  window.addEventListener(
    "mousedown",
    (e) => {
      if (e.button !== 0) return;
      const hit = getResizeHitTest(e);
      if (hit && window.pywebview?.api) {
        e.preventDefault();
        e.stopPropagation();
        window.pywebview.api.start_resize(hit.ht);
      }
    },
    true
  );

  document.getElementById("titlebar-drag").addEventListener("mousedown", (e) => {
    if (e.button !== 0 || getResizeHitTest(e)) return;
    e.preventDefault();
    if (e.detail === 2) {
      handleToggleMaximize();
      return;
    }
    if (e.detail === 1 && window.pywebview?.api) {
      window.pywebview.api.start_drag();
    }
  });

  document.getElementById("btn-close").addEventListener("click", () => {
    window.pywebview?.api.close_to_tray();
  });

  document.getElementById("toggle-startup").addEventListener("change", async (e) => {
    if (!window.pywebview?.api) return;
    const res = await window.pywebview.api.set_start_with_windows(e.target.checked);
    e.target.checked = Boolean(res.start_with_windows);
    showToast(res.note);
  });

  document.getElementById("btn-filter-all").addEventListener("click", () => {
    cleanerFilter24h = false;
    cleanerViewAllSelected = false;
    document.getElementById("btn-filter-all").classList.add("active");
    document.getElementById("btn-filter-24h").classList.remove("active");
    loadCleanerPage(1);
  });

  document.getElementById("btn-filter-24h").addEventListener("click", () => {
    cleanerFilter24h = true;
    cleanerViewAllSelected = false;
    document.getElementById("btn-filter-24h").classList.add("active");
    document.getElementById("btn-filter-all").classList.remove("active");
    loadCleanerPage(1);
  });

  document.getElementById("chk-select-all").addEventListener("change", (e) => {
    if (!state) return;
    const pageItems = getVisibleCleanerItems();
    if (!e.target.checked) cleanerViewAllSelected = false;
    pageItems.forEach((i) => {
      if (e.target.checked && !i.temp_protected_recent) selectedCleanerMap.set(i.id, i);
      else selectedCleanerMap.delete(i.id);
    });
    renderCleaner(state);
  });

  document.getElementById("btn-select-all-in-view")?.addEventListener("click", async () => {
    if (!window.pywebview?.api || !state?.cleaner?.scanned) return;
    const res = await window.pywebview.api.select_cleaner_view(cleanerCategory, cleanerFilter24h);
    if (!res?.ok) return;
    (res.items || []).forEach((it) => selectedCleanerMap.set(it.id, it));
    cleanerViewAllSelected = true;
    renderCleaner(state);
    showToast(`Selected ${res.count.toLocaleString()} eligible files (${formatBytes(res.bytes || 0)}) in this view.`);
  });

  document.getElementById("btn-clear-selection")?.addEventListener("click", () => {
    selectedCleanerMap.clear();
    cleanerViewAllSelected = false;
    if (state) renderCleaner(state);
    else updateSelectionSummary();
  });

  document.getElementById("btn-page-prev").addEventListener("click", () => {
    if (cleanerPage > 1) loadCleanerPage(cleanerPage - 1);
  });

  document.getElementById("btn-page-next").addEventListener("click", () => {
    if (state?.cleaner && cleanerPage < state.cleaner.total_pages) {
      loadCleanerPage(cleanerPage + 1);
    }
  });

  document.getElementById("btn-view-folders").addEventListener("click", () => {
    openModal("folders-modal", "#btn-ok-folders");
  });

  document.getElementById("btn-close-folders").addEventListener("click", () => {
    closeModal("folders-modal");
  });

  document.getElementById("btn-ok-folders").addEventListener("click", () => {
    closeModal("folders-modal");
  });

  document.getElementById("btn-scan-cleaner").addEventListener("click", async () => {
    if (!window.pywebview?.api) return;
    const btn = document.getElementById("btn-scan-cleaner");
    btn.disabled = true;
    btn.textContent = "Scanning...";
    try {
      const cleanerResult = await window.pywebview.api.scan_cleaner(CLEANER_PAGE_SIZE);
      selectedCleanerMap.clear();
      cleanerViewAllSelected = false;
      inspectedCleanerId = null;
      cleanerCategory = "All";
      cleanerFilter24h = false;
      cleanerPage = 1;
      document.getElementById("btn-filter-all").classList.add("active");
      document.getElementById("btn-filter-24h").classList.remove("active");
      const chkAll = document.getElementById("chk-select-all");
      chkAll.checked = false;
      chkAll.indeterminate = false;
      renderCleanerResultBanner(null);
      if (state) {
        state.cleaner = cleanerResult;
        renderCleaner(state);
      }
      showToast(`Scan complete: ${cleanerResult.total_files.toLocaleString()} files found (none pre-selected).`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Scan";
    }
  });

  async function runBatchMoveToBin() {
    if (!window.pywebview?.api || !selectedCleanerMap.size) return;
    const ids = Array.from(selectedCleanerMap.keys());
    const progWrap = document.getElementById("cleaner-batch-progress");
    const progText = document.getElementById("cleaner-batch-text");
    const progBar = document.getElementById("cleaner-batch-bar");
    const cancelBtn = document.getElementById("btn-cancel-batch");

    batchDeleteRunning = true;
    updateSelectionSummary();

    try {
      let res = null;
      if (typeof window.pywebview.api.start_delete_selected === "function") {
        const startRes = await window.pywebview.api.start_delete_selected(
          ids,
          cleanerPage,
          CLEANER_PAGE_SIZE,
          cleanerCategory,
          cleanerFilter24h
        );
        if (!startRes?.ok) {
          renderCleanerResultBanner(startRes || { ok: false, error: "Could not start Move to Bin." });
          showToast(startRes?.error || "Move to Bin stopped.");
          return;
        }
        if (progWrap && progText && progBar) {
          progText.textContent = `Batch 1 / ${startRes.total_batches || 1} · 0 / ${ids.length.toLocaleString()} files`;
          progBar.style.width = "0%";
          if (cancelBtn) cancelBtn.disabled = false;
          progWrap.classList.remove("hidden");
        }
        while (true) {
          await new Promise((r) => setTimeout(r, 90));
          const prog = await window.pywebview.api.get_delete_progress(
            cleanerPage,
            CLEANER_PAGE_SIZE,
            cleanerCategory,
            cleanerFilter24h
          );
          if (progText && progBar) {
            const proc = prog.processed ?? 0;
            const tot = prog.total ?? ids.length;
            const pct = prog.pct ?? 0;
            progText.textContent =
              `Batch ${prog.current_batch || 1} / ${prog.total_batches || 1} · ` +
              `${proc.toLocaleString()} / ${tot.toLocaleString()} (${pct}%) · ` +
              `Moved ${(prog.moved_count || 0).toLocaleString()} · Skipped ${(prog.skipped_count || 0).toLocaleString()} · Failed ${(prog.failed_count || 0).toLocaleString()}`;
            progBar.style.width = `${pct}%`;
          }
          if (prog.done) {
            res = prog.result;
            break;
          }
        }
      } else {
        res = await window.pywebview.api.delete_selected(
          ids,
          cleanerPage,
          CLEANER_PAGE_SIZE,
          cleanerCategory,
          cleanerFilter24h
        );
      }

      if (res) {
        if (res.blocked_by_capacity) {
          renderCleanerResultBanner(res);
          showToast(res.error || "Insufficient Recycle Bin capacity.");
          return;
        }
        selectedCleanerMap.clear();
        cleanerViewAllSelected = false;
        inspectedCleanerId = null;
        if (state && res.cleaner) {
          state.cleaner = res.cleaner;
          renderCleaner(state);
        }
        renderCleanerResultBanner(res);
        const moved = res.moved_count ?? res.deleted_count ?? 0;
        const skipped = res.skipped_count ?? res.skipped_in_use ?? 0;
        const failed = res.failed_count ?? res.errors ?? 0;
        showToast(
          `Moved ${moved.toLocaleString()} (${formatBytes(res.moved_bytes ?? res.deleted_bytes ?? 0)}) · Skipped ${skipped.toLocaleString()} · Failed ${failed.toLocaleString()}`
        );
      }
    } finally {
      batchDeleteRunning = false;
      progWrap?.classList.add("hidden");
      updateSelectionSummary();
    }
  }

  document.getElementById("btn-cancel-batch")?.addEventListener("click", async () => {
    const cancelBtn = document.getElementById("btn-cancel-batch");
    if (cancelBtn) cancelBtn.disabled = true;
    await window.pywebview?.api?.cancel_delete_job?.();
  });

  document.getElementById("btn-delete-selected").addEventListener("click", () => {
    if (!selectedCleanerMap.size || batchDeleteRunning) return;
    const stats = getSelectedSummaryStats();
    document.getElementById("confirm-delete-summary").textContent =
      `Move ${stats.count.toLocaleString()} ${stats.count === 1 ? "file" : "files"} (${formatBytes(stats.totalBytes)}) to the ${state?.cleaner?.sandbox_mode ? "Mocked Recycle Bin" : "Recycle Bin"}?`;
    openModal("confirm-delete-modal", "#btn-cancel-delete");
  });

  document.getElementById("btn-close-delete-modal").addEventListener("click", () => {
    closeModal("confirm-delete-modal");
  });

  document.getElementById("btn-cancel-delete").addEventListener("click", () => {
    closeModal("confirm-delete-modal");
  });

  document.getElementById("btn-confirm-delete").addEventListener("click", async () => {
    if (!window.pywebview?.api || !selectedCleanerMap.size) return;
    const stats = getSelectedSummaryStats();
    const isLarge = stats.count > 500 || stats.totalBytes > 500 * 1024 * 1024;
    if (isLarge) {
      closeModal("confirm-delete-modal");
      document.getElementById("confirm-large-summary").textContent =
        `Large selection: ${stats.count.toLocaleString()} files (${formatBytes(stats.totalBytes)})`;
      const breakdownEl = document.getElementById("confirm-large-breakdown");
      if (breakdownEl) {
        breakdownEl.innerHTML = stats.categories
          .map(
            (c) => `
              <div class="bin-item">
                <span>${escapeHtml(c.category)}</span>
                <span><strong>${c.count.toLocaleString()}</strong> files · ${formatBytes(c.bytes)}</span>
              </div>
            `
          )
          .join("");
      }
      const warnEl = document.getElementById("confirm-large-browser-warn");
      const running = state?.cleaner?.running_browsers || [];
      if (warnEl) {
        if (running.length) {
          warnEl.textContent = `Running browser warning: ${running.join(", ")} ${running.length === 1 ? "is" : "are"} currently open — active cache files may be skipped.`;
          warnEl.classList.remove("hidden");
        } else {
          warnEl.classList.add("hidden");
        }
      }
      openModal("confirm-large-delete-modal", "#btn-cancel-large-delete");
      return;
    }

    const btn = document.getElementById("btn-confirm-delete");
    btn.disabled = true;
    btn.textContent = "Moving...";
    try {
      closeModal("confirm-delete-modal");
      await runBatchMoveToBin();
    } finally {
      btn.disabled = false;
      btn.textContent = "Move to Recycle Bin";
    }
  });

  document.getElementById("btn-close-large-delete-modal")?.addEventListener("click", () => {
    closeModal("confirm-large-delete-modal");
  });

  document.getElementById("btn-cancel-large-delete")?.addEventListener("click", () => {
    closeModal("confirm-large-delete-modal");
  });

  document.getElementById("btn-confirm-large-delete")?.addEventListener("click", async () => {
    if (!window.pywebview?.api || !selectedCleanerMap.size) return;
    closeModal("confirm-large-delete-modal");
    await runBatchMoveToBin();
  });

  document.getElementById("btn-view-log").addEventListener("click", async () => {
    if (window.pywebview?.api) {
      const logData = await window.pywebview.api.get_cleaner_log();
      document.getElementById("log-modal-path").textContent = logData.path || "";
      document.getElementById("log-modal-lines").textContent =
        logData.lines && logData.lines.length ? logData.lines.join("\n") : "No cleaner actions logged yet.";
    }
    openModal("log-modal", "#btn-ok-log");
  });

  document.getElementById("btn-close-log").addEventListener("click", () => {
    closeModal("log-modal");
  });

  document.getElementById("btn-ok-log").addEventListener("click", () => {
    closeModal("log-modal");
  });
}

async function refreshLiveSections() {
  if (!window.pywebview?.api || pollInFlight || document.hidden || uiPaused) return;
  pollInFlight = true;
  try {
    const fresh = await window.pywebview.api.get_dashboard_state();
    if (!fresh) return;
    const prevCleaner = state?.cleaner;
    state = fresh;
    if (prevCleaner && prevCleaner.scanned) {
      state.cleaner = {
        ...prevCleaner,
        running_browsers: fresh.cleaner?.running_browsers || prevCleaner.running_browsers,
        running_installers: fresh.cleaner?.running_installers || prevCleaner.running_installers,
      };
    }
    renderVisibleTab(state);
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
    renderVisibleTab(state);
  }

  if (!uiPaused && !document.hidden) {
    startPollTimer();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopPollTimer();
    } else if (!uiPaused) {
      startPollTimer();
      refreshLiveSections();
    }
  });
}

window.addEventListener("pywebviewready", init);
