let state = null;
let cleanerCategory = "All";
let advisorSearch = "";
let advisorMinAgeDays = 0;
let advisorMinSizeMb = 0;
let advisorSortBy = "size_desc";
let cleanerPage = 1;
const CLEANER_PAGE_SIZE = 50;
let inspectedCleanerId = null;
let pollInFlight = false;
let pollTimerId = null;
let uiPaused = Boolean(window.__initialUiPaused);
let cleanerRenderedOnce = false;
let advisorSearchTimer = null;
let renderedCleanerFingerprint = "";
let cleanerSyncInFlight = false;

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
  try {
    const data = await window.pywebview.api.get_usage_week(usageWeekOffset);
    renderWeekPanel(data);
  } catch (err) {
    showErrorToast("Could not load weekly usage history.", err);
  }
}

async function loadDayView(dateStr) {
  if (!dateStr || !window.pywebview?.api) return;
  usageSelectedDate = dateStr;
  try {
    const data = await window.pywebview.api.get_usage_day(dateStr);
    renderDayPanel(data);
  } catch (err) {
    showErrorToast("Could not load daily usage breakdown.", err);
  }
}

async function openAppHistory(exeName) {
  if (!exeName || !window.pywebview?.api) return;
  let hist;
  try {
    hist = await window.pywebview.api.get_app_history(exeName);
  } catch (err) {
    showErrorToast("Could not load app usage history.", err);
    return;
  }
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

function showToast(message, isError = false) {
  const toast = document.getElementById("toast");
  if (!toast) return;
  toast.textContent = message;
  toast.classList.toggle("toast-error", Boolean(isError));
  toast.classList.remove("hidden");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => toast.classList.add("hidden"), isError ? 4200 : 2600);
}

function showErrorToast(fallbackMessage, err) {
  const detail = err && typeof err === "object" ? err.message : typeof err === "string" ? err : "";
  const msg = detail && detail.trim() ? `${fallbackMessage} (${detail.trim()})` : fallbackMessage;
  showToast(msg, true);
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

const THEME_ORDER = ["dark", "light", "high_contrast"];
const THEME_LABELS = {
  dark: "Dark",
  light: "Light",
  high_contrast: "High Contrast",
};
let currentTheme = "dark";

function applyTheme(themeName) {
  const chosen = THEME_ORDER.includes(themeName) ? themeName : "dark";
  currentTheme = chosen;
  if (chosen === "dark") {
    delete document.documentElement.dataset.theme;
  } else {
    document.documentElement.dataset.theme = chosen;
  }
  const btn = document.getElementById("btn-theme-cycle");
  if (btn) {
    const lbl = THEME_LABELS[chosen] || "Dark";
    btn.title = `Theme: ${lbl} (click to switch Dark / Light / High Contrast)`;
    btn.setAttribute("aria-label", `Switch theme (current: ${lbl})`);
  }
}

function renderNetworkDualChart(downValues, upValues) {
  const svg = document.getElementById("chart-net");
  if (!svg) return;
  const downs = Array.isArray(downValues) && downValues.length ? downValues : [0];
  const ups = Array.isArray(upValues) && upValues.length ? upValues : [0];
  const peak = Math.max(10, ...downs.map(Number), ...ups.map(Number));
  const niceMax = peak <= 10 ? 10 : peak <= 50 ? 50 : peak <= 100 ? 100 : Math.ceil(peak / 50) * 50;
  const ymaxEl = document.getElementById("perf-net-ymax");
  const ymidEl = document.getElementById("perf-net-ymid");
  if (ymaxEl) ymaxEl.textContent = `${niceMax}M`;
  if (ymidEl) ymidEl.textContent = `${Math.round(niceMax / 2)}M`;

  const w = 300;
  const h = 100;
  const toPts = (arr) => {
    const s = arr.length === 1 ? [arr[0], arr[0]] : arr;
    const maxIdx = Math.max(s.length - 1, 59);
    return s.map((v, i) => {
      const x = w - ((s.length - 1 - i) / maxIdx) * w;
      const y = h - (Math.max(0, Math.min(niceMax, Number(v) || 0)) / niceMax) * h;
      return [x, y];
    });
  };
  const dPts = toPts(downs);
  const uPts = toPts(ups);
  const startX = dPts[0][0].toFixed(1);
  const dLine = dPts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const uLine = uPts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const dArea = `${dLine} L${w},${h} L${startX},${h} Z`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="net-down-grad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#FF3B52" stop-opacity="0.30" />
        <stop offset="100%" stop-color="#FF3B52" stop-opacity="0.02" />
      </linearGradient>
    </defs>
    ${buildChartGridLines(w, h)}
    <path d="${dArea}" fill="url(#net-down-grad)" />
    <path d="${uLine}" fill="none" stroke="#A6A8AD" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-dasharray="4 3" stroke-linecap="round" />
    <path d="${dLine}" fill="none" stroke="#FF3B52" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linecap="round" stroke-linejoin="round" />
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

  if (data.settings?.theme && data.settings.theme !== currentTheme) {
    applyTheme(data.settings.theme);
  }
  document.getElementById("toggle-startup").checked = Boolean(data.settings?.start_with_windows);
  const idleSel = document.getElementById("usg-idle-select");
  if (idleSel && data.usage?.idle_threshold_min) {
    idleSel.value = String(data.usage.idle_threshold_min);
  }
  const threshSel = document.getElementById("advisor-threshold-select");
  if (threshSel && data.settings?.advisor_large_file_mb) {
    threshSel.value = String(data.settings.advisor_large_file_mb);
  }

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
  const gpuPctAvailable = gpuAvailable && ov.gpu_pct !== null && ov.gpu_pct !== undefined;
  const gpuTooltip =
    ov.gpu_pct_tooltip ||
    (ov.gpu_pct_source === "pdh"
      ? "Busiest GPU engine, like Task Manager"
      : ov.gpu_pct_source === "dxgi"
        ? "Windows GPU performance counters unavailable"
        : "NVML fallback (Windows GPU counters unavailable)");
  if (gpuPctAvailable) {
    ovGpuValEl.textContent = `${ov.gpu_pct}%`;
    ovGpuValEl.title = gpuTooltip;
    ovGpuValEl.classList.remove("value-na");
    setRingGauge("ring-gpu", ov.gpu_pct);
    document.getElementById("ov-gpu-temp").textContent = `Temp: ${ov.gpu_temp}`;
  } else if (gpuAvailable) {
    ovGpuValEl.textContent = "Not available";
    ovGpuValEl.title = gpuTooltip;
    ovGpuValEl.classList.add("value-na");
    setRingGauge("ring-gpu", 0);
    document.getElementById("ov-gpu-temp").textContent = `Temp: ${ov.gpu_temp}`;
  } else {
    ovGpuValEl.textContent = "Not available";
    ovGpuValEl.title = "No hardware GPU detected";
    ovGpuValEl.classList.add("value-na");
    setRingGauge("ring-gpu", 0);
    document.getElementById("ov-gpu-temp").textContent = "No hardware GPU";
  }

  document.getElementById("ov-disk-sub").textContent = `${ov.disk_type || "Disk"} activity`;
  document.getElementById("ov-disk-pct").textContent = `${ov.disk_pct}%`;
  setRingGauge("ring-disk", ov.disk_pct);

  const hasBat = ov.battery_pct !== null && ov.battery_pct !== undefined;
  const batNetLabel = document.getElementById("ov-bat-or-net-label");
  const ovBatEl = document.getElementById("ov-battery-pct");
  const ovBatStateEl = document.getElementById("ov-battery-state");
  const ovBatHealthEl = document.getElementById("ov-battery-health");
  if (hasBat) {
    if (batNetLabel) batNetLabel.textContent = "Battery";
    ovBatEl.textContent = `${ov.battery_pct}%`;
    ovBatEl.classList.remove("value-na");
    ovBatStateEl.textContent = ov.battery_state || "Plugged in";
    ovBatHealthEl.textContent = `Health: ${ov.battery_health}`;
  } else {
    if (batNetLabel) batNetLabel.textContent = "Network";
    const downMbps = Number(ov.net_down_mbps ?? 0).toFixed(1);
    const upMbps = Number(ov.net_up_mbps ?? 0).toFixed(1);
    ovBatEl.textContent = `↓ ${downMbps} Mbps`;
    ovBatEl.classList.remove("value-na");
    ovBatStateEl.textContent = `Upload: ↑ ${upMbps} Mbps`;
    ovBatHealthEl.textContent = `Adapter: ${ov.net_adapter || "Network"}`;
  }

  document.getElementById("ov-screen-time").textContent =
    formatDuration(ov.screen_time_today_sec, ov.screen_time_today_min);
  document.getElementById("ov-uptime").textContent = `Windows uptime: ${formatMinutes(ov.uptime_today_min)}`;
  const screenMetaEl = document.getElementById("ov-screen-meta");
  if (screenMetaEl && data.usage?.idle_threshold_min) {
    screenMetaEl.textContent = `Excludes idle (≥${data.usage.idle_threshold_min}m), locked & sleep`;
  }

  const drv = ov.primary_drive;
  document.getElementById("ov-drive-label").textContent = `Primary Drive (${drv.letter})`;
  document.getElementById("ov-drive-free").textContent = `${drv.free_gb} GB free`;
  document.getElementById("ov-drive-used").textContent = `${drv.used_gb} GB used of ${drv.total_gb} GB`;
  document.getElementById("ov-drive-bar").style.width = `${drv.used_pct}%`;
  const drvAlertEl = document.getElementById("ov-drive-alert");
  if (drvAlertEl) {
    const usedP = Number(drv.used_pct || 0);
    if (usedP >= 95) {
      drvAlertEl.textContent = "Critical (<5% free)";
      drvAlertEl.classList.add("critical");
      drvAlertEl.classList.remove("hidden");
    } else if (usedP >= 90) {
      drvAlertEl.textContent = "Low space";
      drvAlertEl.classList.remove("critical");
      drvAlertEl.classList.remove("hidden");
    } else {
      drvAlertEl.classList.add("hidden");
    }
  }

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
  const gpuPctAvailable = gpuAvailable && ov.gpu_pct !== null && ov.gpu_pct !== undefined;
  const gpuLabelName = perf.gpu_name || data.device.gpu;
  document.getElementById("perf-gpu-label").textContent =
    gpuLabelName && gpuLabelName !== "GPU" ? `GPU · ${gpuLabelName}` : "GPU";
  const perfGpuValEl = document.getElementById("perf-gpu-val");
  perfGpuValEl.textContent = gpuPctAvailable ? `${ov.gpu_pct}%` : "Not available";
  perfGpuValEl.title = gpuAvailable
    ? ov.gpu_pct_tooltip ||
      (ov.gpu_pct_source === "pdh"
        ? "Busiest GPU engine, like Task Manager"
        : ov.gpu_pct_source === "dxgi"
          ? "Windows GPU performance counters unavailable"
          : "NVML fallback (Windows GPU counters unavailable)")
    : "No hardware GPU detected";
  perfGpuValEl.classList.toggle("value-na", !gpuPctAvailable);
  const clockPart = perf.gpu_clock_mhz !== null && perf.gpu_clock_mhz !== undefined
    ? ` · ${perf.gpu_clock_mhz} MHz`
    : "";
  const vramUsedText =
    ov.gpu_vram_gb !== null && ov.gpu_vram_gb !== undefined ? ov.gpu_vram_gb : "--";
  document.getElementById("perf-gpu-meta").textContent = gpuAvailable
    ? `${vramUsedText} / ${ov.gpu_vram_total_gb} GB VRAM${clockPart}`
    : "Hardware GPU telemetry not available";
  document.getElementById("perf-gpu-temp").textContent = gpuAvailable ? ov.gpu_temp : "Not available";

  document.getElementById("perf-disk-val").textContent = `${ov.disk_pct}%`;
  document.getElementById("perf-disk-meta").textContent =
    `R ${perf.disk_read_mbps} MB/s · W ${perf.disk_write_mbps} MB/s`;
  document.getElementById("perf-disk-badge").textContent = `${perf.disk_type || "Disk"} · Active time`;

  const netDown = Number(perf.net_down_mbps ?? ov.net_down_mbps ?? 0).toFixed(1);
  const netUp = Number(perf.net_up_mbps ?? ov.net_up_mbps ?? 0).toFixed(1);
  const perfNetVal = document.getElementById("perf-net-val");
  const perfNetMeta = document.getElementById("perf-net-meta");
  const perfNetBadge = document.getElementById("perf-net-badge");
  if (perfNetVal) perfNetVal.textContent = `↓ ${netDown} Mbps`;
  if (perfNetMeta) perfNetMeta.textContent = `↑ ${netUp} Mbps upload`;
  if (perfNetBadge) perfNetBadge.textContent = perf.net_adapter || ov.net_adapter || "Network";

  document.querySelectorAll(".perf-window-label").forEach((el) => {
    el.textContent = perf.window_label || "Last 60 seconds";
  });

  renderSparkline("chart-cpu", perf.cpu_history);
  renderSparkline("chart-ram", perf.ram_history);
  renderSparkline("chart-gpu", perf.gpu_history);
  renderSparkline("chart-disk", perf.disk_history);
  renderNetworkDualChart(perf.net_down_history, perf.net_up_history);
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
        const usedP = Number(d.used_pct) || 0;
        const alertBadge =
          usedP >= 95
            ? `<span class="badge-warn-inline critical">Critical (&lt;5% free)</span>`
            : usedP >= 90
              ? `<span class="badge-warn-inline">Low space</span>`
              : "";
        return `
      <div class="card drive-card">
        <div class="drive-top">
          <div>
            <div class="drive-title">${escapeHtml(d.letter)} ${escapeHtml(d.label)}</div>
            <div class="muted small">${escapeHtml(d.fs)} Volume</div>
          </div>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap; justify-content:flex-end;">
            ${alertBadge}
            <span class="badge-accent">${d.used_pct.toFixed(0)}% used</span>
          </div>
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

function getInspectedAdvisorItem() {
  if (!inspectedCleanerId) return null;
  return getVisibleCleanerItems().find((i) => i.id === inspectedCleanerId) || null;
}

function getConfidenceClass(confidence) {
  const c = String(confidence || "").toLowerCase();
  if (c.includes("safe")) return "conf-safe";
  if (c.includes("caution") || c.includes("<24h")) return "conf-warn";
  if (c.includes("program")) return "conf-program";
  return "";
}

async function copyTextToClipboard(text) {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (_) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch (_) {
    return false;
  }
}

async function syncCleanerAfterExternalAction(deep = false) {
  if (!window.pywebview?.api?.sync_cleaner_deleted || !state?.cleaner?.scanned || cleanerSyncInFlight) {
    return null;
  }
  cleanerSyncInFlight = true;
  try {
    const updated = await window.pywebview.api.sync_cleaner_deleted(
      cleanerPage,
      CLEANER_PAGE_SIZE,
      cleanerCategory,
      advisorSearch,
      advisorMinAgeDays,
      advisorMinSizeMb,
      advisorSortBy,
      Boolean(deep)
    );
    if (updated && state) {
      state.cleaner = updated;
      if (getActiveTabName() === "cleaner") {
        renderCleaner(state);
      } else {
        renderedCleanerFingerprint = "";
      }
      return updated;
    }
  } finally {
    cleanerSyncInFlight = false;
  }
  return null;
}

async function triggerOpenInExplorer(targetPath, label) {
  if (!window.pywebview?.api || !targetPath) return;
  try {
    const res = await window.pywebview.api.open_in_explorer(targetPath);
    if (res?.ok) {
      showToast(res.sandbox_simulated ? `Sandbox simulated opening: ${label || res.path}` : `Opened in File Explorer: ${label || res.path}`);
    } else if (res?.missing) {
      await syncCleanerAfterExternalAction(false);
      showToast("Item no longer exists on disk — removed from suggestions.");
    } else {
      showToast(res?.error || "Could not open path in File Explorer.", true);
    }
  } catch (err) {
    showErrorToast("Could not open path in File Explorer.", err);
  }
}

async function triggerWindowsShortcut(shortcutKey, label) {
  if (!window.pywebview?.api) return;
  try {
    const res = await window.pywebview.api.open_windows_settings(shortcutKey);
    if (res?.ok) {
      showToast(res.sandbox_simulated ? `Sandbox simulated opening: ${label}` : `Opened ${label}.`);
    } else {
      showToast(res?.error || `Could not open ${label}.`, true);
    }
  } catch (err) {
    showErrorToast(`Could not open ${label}.`, err);
  }
}

function renderCleanerDetails() {
  const metaEl = document.getElementById("detail-meta");
  const pathEl = document.getElementById("detail-path");
  const reasonEl = document.getElementById("detail-reason");
  const expBtn = document.getElementById("btn-detail-explorer");
  const appsBtn = document.getElementById("btn-detail-apps");
  const copyBtn = document.getElementById("btn-detail-copy");
  const dismissBtn = document.getElementById("btn-detail-dismiss");
  const item = getInspectedAdvisorItem();

  if (!item) {
    metaEl.textContent = "Click any suggestion to inspect its path and actions";
    pathEl.textContent = "No suggestion selected yet.";
    if (reasonEl) reasonEl.textContent = "";
    expBtn.disabled = true;
    expBtn.textContent = "Open in Explorer";
    appsBtn?.classList.add("hidden");
    copyBtn.disabled = true;
    dismissBtn.disabled = true;
    return;
  }

  const sizeLabel = item.size_bytes > 0 ? formatBytes(item.size_bytes) : "Size N/A";
  const fileNote = item.kind === "cache_folder" ? ` · ${(item.file_count || 0).toLocaleString()} files` : "";
  metaEl.textContent = `${item.category} · ${sizeLabel}${fileNote} · ${item.modified}`;
  pathEl.textContent = item.explorer_target || item.path || item.name;
  if (reasonEl) reasonEl.textContent = item.reason ? `Why suggested: ${item.reason}` : "";

  const canExplore = Boolean(item.explorer_target);
  expBtn.disabled = !canExplore;
  expBtn.textContent = item.open_is_dir ? "Open Folder" : "Open in Explorer";
  expBtn.title = canExplore ? `Reveal ${item.explorer_target}` : "No install directory recorded by Windows";
  if (appsBtn) {
    appsBtn.classList.toggle("hidden", item.kind !== "program");
  }
  copyBtn.disabled = !canExplore;
  dismissBtn.disabled = false;
}

function renderAdvisorKpis(cleaner) {
  const sum = cleaner.summary || {};
  const rbin = cleaner.recycle_bin || {};
  const rbinSizeEl = document.getElementById("advisor-rbin-size");
  if (rbinSizeEl) {
    rbinSizeEl.textContent = formatBytes(rbin.recycle_bin_size_bytes || 0);
  }

  document.getElementById("kpi-installers-bytes").textContent = formatBytes(sum.installers_bytes || 0);
  document.getElementById("kpi-installers-count").textContent =
    `${(sum.installers_count || 0).toLocaleString()} ${(sum.installers_count || 0) === 1 ? "file" : "files"}`;

  document.getElementById("kpi-large-bytes").textContent = formatBytes(sum.large_files_bytes || 0);
  document.getElementById("kpi-large-count").textContent =
    `${(sum.large_files_count || 0).toLocaleString()} ${(sum.large_files_count || 0) === 1 ? "file" : "files"}`;

  document.getElementById("kpi-caches-bytes").textContent = formatBytes(sum.caches_bytes || 0);
  document.getElementById("kpi-caches-count").textContent =
    `${(sum.caches_count || 0).toLocaleString()} ${(sum.caches_count || 0) === 1 ? "folder" : "folders"}`;

  document.getElementById("kpi-programs-bytes").textContent = formatBytes(sum.programs_bytes || 0);
  document.getElementById("kpi-programs-count").textContent =
    `${(sum.programs_count || 0).toLocaleString()} ${(sum.programs_count || 0) === 1 ? "app" : "apps"}`;

  document.querySelectorAll(".advisor-kpi-card[data-advisor-cat]").forEach((card) => {
    card.classList.toggle("active", card.dataset.advisorCat === cleanerCategory);
  });
}

function renderCategoryPills(cleaner) {
  const pillsEl = document.getElementById("cleaner-category-pills");
  const totals = cleaner.summary?.category_totals || [];
  if (!cleaner.scanned || !totals.length) {
    pillsEl.classList.add("hidden");
    pillsEl.innerHTML = "";
    return;
  }

  pillsEl.classList.remove("hidden");
  pillsEl.innerHTML = totals
    .map((c) => {
      const activeCls = c.category === cleanerCategory ? "active" : "";
      const label = c.category === "All" ? "All" : c.category;
      return `<button type="button" class="cat-pill ${activeCls}" data-cat="${escapeHtml(c.category)}">${escapeHtml(label)} (${(c.count || 0).toLocaleString()})</button>`;
    })
    .join("");

  pillsEl.querySelectorAll(".cat-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      cleanerCategory = btn.dataset.cat;
      loadCleanerPage(1);
    });
  });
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
    `Open browser note: ${running.join(", ")} ${running.length === 1 ? "is" : "are"} running — close browsers before deleting cache folders in Explorer.`;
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
    `Installer running (${running.join(", ")}) — finish installation before deleting temporary setup files.`;
}

function renderScannedFoldersModal(cleaner) {
  const customWrap = document.getElementById("custom-folders-section");
  const customFolders = state?.settings?.advisor_custom_folders || [];
  if (customWrap) {
    if (customFolders.length) {
      customWrap.innerHTML = customFolders
        .map(
          (cf) => `
          <span class="custom-folder-chip">
            <span title="${escapeHtml(cf)}">Custom: ${escapeHtml(cf)}</span>
            <button type="button" class="custom-folder-remove" data-remove-custom="${escapeHtml(cf)}" aria-label="Remove ${escapeHtml(cf)}" title="Remove folder">✕</button>
          </span>`
        )
        .join("");
      customWrap.querySelectorAll(".custom-folder-remove").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (!window.pywebview?.api?.remove_advisor_custom_folder) return;
          try {
            const res = await window.pywebview.api.remove_advisor_custom_folder(btn.dataset.removeCustom);
            if (res?.ok && state) {
              state.settings = { ...state.settings, advisor_custom_folders: res.advisor_custom_folders || [] };
              if (res.cleaner) state.cleaner = res.cleaner;
              renderCleaner(state);
              showToast("Removed custom folder.");
            } else if (res?.error) {
              showToast(res.error, true);
            }
          } catch (err) {
            showErrorToast("Could not remove custom folder.", err);
          }
        });
      });
    } else {
      customWrap.innerHTML = "";
    }
  }

  const folders = cleaner.scanned_folders || [];
  const btnFolders = document.getElementById("btn-view-folders");
  btnFolders.textContent = `Folders (${folders.length})`;
  btnFolders.disabled = !cleaner.scanned || folders.length === 0;

  const listEl = document.getElementById("folders-modal-list");
  if (!folders.length) {
    listEl.innerHTML = `<div class="muted small">Click Scan Suggestions to inspect exact folders checked.</div>`;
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

function getCleanerFingerprint(cleaner) {
  if (!cleaner) return "";
  const sum = cleaner.summary || {};
  const rb = cleaner.recycle_bin || {};
  return `${Boolean(cleaner.scanned)}:${sum.total_items || 0}:${sum.reclaimable_total_bytes || 0}:${sum.programs_bytes || 0}:${rb.recycle_bin_size_bytes || 0}:${cleaner.dismissed_count || 0}`;
}

function renderCleaner(data) {
  const cleaner = data.cleaner;
  cleanerRenderedOnce = true;
  renderedCleanerFingerprint = getCleanerFingerprint(cleaner);
  cleanerPage = cleaner.page || 1;
  cleanerCategory = cleaner.active_category || cleanerCategory;
  if (inspectedCleanerId && !(cleaner.items || []).some((it) => it.id === inspectedCleanerId)) {
    inspectedCleanerId = null;
  }

  const labelEl = document.getElementById("cleaner-mode-label");
  const breakdownEl = document.getElementById("cleaner-breakdown");
  const sum = cleaner.summary || {};

  if (cleaner.scanned) {
    const sandboxPrefix = cleaner.sandbox_mode ? "Sandbox · " : "";
    const potText = formatBytes(sum.reclaimable_total_bytes || 0);
    const totalCount = sum.total_items || 0;
    const durStr = cleaner.scan_duration_ms ? ` · ${(cleaner.scan_duration_ms / 1000).toFixed(2)}s` : "";
    labelEl.textContent = `${sandboxPrefix}Reclaimable Potential: ${potText} (${totalCount.toLocaleString()} suggestions${durStr})`;
    if (breakdownEl) {
      const skipNote = cleaner.skipped_reparse
        ? ` · Skipped ${cleaner.skipped_reparse.toLocaleString()} links/protected paths`
        : "";
      breakdownEl.textContent =
        `Files & caches ${formatBytes(sum.files_and_caches_bytes || 0)} + Recycle Bin ${formatBytes(sum.recycle_bin_bytes || 0)}` +
        ` · Installed apps ${formatBytes(sum.programs_bytes || 0)}${skipNote}`;
    }
  } else {
    labelEl.textContent = cleaner.mode || "Storage Advisor Ready (Read-Only)";
    if (breakdownEl) {
      breakdownEl.textContent =
        "Suggests unused installers, large/old files, grouped caches, and installed apps — never deletes anything automatically.";
    }
  }

  const restoreBtn = document.getElementById("btn-restore-dismissed");
  if (restoreBtn) {
    const disCount = cleaner.scanned
      ? (cleaner.dismissed_count || 0)
      : (state?.settings?.ignored_advisor_count || 0);
    restoreBtn.classList.toggle("hidden", disCount === 0);
    restoreBtn.textContent = `Restore Ignored (${disCount})`;
  }

  renderAdvisorKpis(cleaner);
  renderBrowserWarning(cleaner);
  renderInstallerWarning(cleaner);
  renderCategoryPills(cleaner);
  renderScannedFoldersModal(cleaner);

  const visibleItems = getVisibleCleanerItems();
  const tbody = document.getElementById("cleaner-tbody");
  if (!visibleItems.length) {
    const emptyMsg = cleaner.scanned
      ? "No suggestions match the current search and filters."
      : "Click Scan Suggestions to analyze installers, large/old files, grouped caches, and installed programs.";
    tbody.innerHTML = `
      <tr>
        <td colspan="4" style="text-align:center; padding: 24px 12px; color: var(--text-muted);">
          ${emptyMsg}
        </td>
      </tr>
    `;
  } else {
    tbody.innerHTML = visibleItems
      .map((item) => {
        const rowCls = item.id === inspectedCleanerId ? "row-inspected" : "";
        const confCls = getConfidenceClass(item.confidence);
        const sizeText = item.size_bytes > 0 ? formatBytes(item.size_bytes) : "N/A";
        let actionLabel = "Open";
        let actionKind = "explorer";
        let actionDisabled = "";
        let actionTitle = "Open in File Explorer";

        if (item.kind === "program") {
          if (item.explorer_target) {
            actionLabel = "Folder";
            actionKind = "explorer";
            actionTitle = "Open install folder in Explorer";
          } else {
            actionLabel = "Apps";
            actionKind = "apps";
            actionTitle = "Open Windows Apps & Features";
          }
        } else if (!item.explorer_target) {
          actionDisabled = "disabled";
        } else if (item.open_is_dir) {
          actionTitle = "Open folder in File Explorer";
        } else {
          actionTitle = "Reveal file in File Explorer";
        }

        return `
          <tr class="${rowCls}" data-id="${escapeHtml(item.id)}">
            <td>
              <div class="advisor-item-main">
                <span class="advisor-item-name" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</span>
                <span class="badge-muted">${escapeHtml(item.category)}</span>
                <span class="badge-conf ${confCls}">${escapeHtml(item.confidence || "Review")}</span>
              </div>
              <div class="advisor-item-sub" title="${escapeHtml(item.reason)}">${escapeHtml(item.reason || item.path)}</div>
            </td>
            <td style="text-align:right; font-weight:600;">${sizeText}</td>
            <td class="date-cell" style="text-align:right; color: var(--text-secondary);">${escapeHtml(item.modified)}</td>
            <td style="text-align:right;">
              <button
                type="button"
                class="btn-ghost btn-xs advisor-row-action"
                data-action="${actionKind}"
                data-target="${escapeHtml(item.explorer_target || "")}"
                data-label="${escapeHtml(item.name)}"
                title="${escapeHtml(actionTitle)}"
                ${actionDisabled}
              >${actionLabel}</button>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  tbody.querySelectorAll("tr[data-id]").forEach((row) => {
    row.addEventListener("click", (e) => {
      if (e.target.closest(".advisor-row-action")) return;
      inspectedCleanerId = row.dataset.id;
      tbody.querySelectorAll("tr[data-id]").forEach((r) => {
        r.classList.toggle("row-inspected", r.dataset.id === inspectedCleanerId);
      });
      renderCleanerDetails();
    });
  });

  tbody.querySelectorAll(".advisor-row-action").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const row = btn.closest("tr[data-id]");
      if (row) {
        inspectedCleanerId = row.dataset.id;
        renderCleanerDetails();
      }
      if (btn.dataset.action === "apps") {
        await triggerWindowsShortcut("apps", "Windows Apps & Features");
      } else {
        await triggerOpenInExplorer(btn.dataset.target, btn.dataset.label);
      }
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
}

async function loadCleanerPage(page) {
  if (!window.pywebview?.api || !state?.cleaner?.scanned) return;
  try {
    const paged = await window.pywebview.api.query_advisor_view(
      page,
      CLEANER_PAGE_SIZE,
      cleanerCategory,
      advisorSearch,
      advisorMinAgeDays,
      advisorMinSizeMb,
      advisorSortBy
    );
    state.cleaner = paged;
    renderCleaner(state);
  } catch (err) {
    showErrorToast("Could not update suggestions list.", err);
  }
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
    const nextFp = getCleanerFingerprint(data.cleaner);
    if (!cleanerRenderedOnce || nextFp !== renderedCleanerFingerprint) {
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
  } else if (tabName === "cleaner" && state?.cleaner?.scanned) {
    syncCleanerAfterExternalAction(true);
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
      try {
        const res = await window.pywebview.api.get_window_state();
        applyMaximizeUI(res?.maximized);
      } catch (_err) {
        // Ignore transient bridge errors while window is closing
      }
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

  document.getElementById("btn-theme-cycle")?.addEventListener("click", async () => {
    const prev = currentTheme;
    const idx = THEME_ORDER.indexOf(currentTheme);
    const next = THEME_ORDER[(idx + 1) % THEME_ORDER.length];
    applyTheme(next);
    try {
      if (window.pywebview?.api?.set_theme) {
        await window.pywebview.api.set_theme(next);
      }
      showToast(`Theme: ${THEME_LABELS[next]}`);
    } catch (err) {
      applyTheme(prev);
      showErrorToast("Could not save theme setting.", err);
    }
  });

  document.getElementById("usg-idle-select")?.addEventListener("change", async (e) => {
    const mins = Number(e.target.value || 5);
    if (window.pywebview?.api?.set_idle_threshold_min) {
      try {
        const res = await window.pywebview.api.set_idle_threshold_min(mins);
        const applied = res?.idle_threshold_min || mins;
        if (state?.usage) state.usage.idle_threshold_min = applied;
        if (state?.settings) state.settings.idle_threshold_min = applied;
        const metaEl = document.getElementById("ov-screen-meta");
        if (metaEl) metaEl.textContent = `Excludes idle (≥${applied}m), locked & sleep`;
        showToast(`Idle cutoff updated to ${applied} minutes.`);
      } catch (err) {
        showErrorToast("Could not update idle cutoff.", err);
      }
    }
  });

  document.getElementById("btn-export-usage")?.addEventListener("click", async () => {
    if (!window.pywebview?.api?.export_usage_csv) return;
    try {
      const res = await window.pywebview.api.export_usage_csv();
      if (res?.ok) {
        showToast(`Exported ${res.days} days (${res.rows} rows) to Downloads.`);
      } else {
        showToast(res?.error || "Could not export usage CSV.", true);
      }
    } catch (err) {
      showErrorToast("Could not export usage CSV.", err);
    }
  });

  document.getElementById("advisor-threshold-select")?.addEventListener("change", async (e) => {
    const mb = Number(e.target.value || 50);
    if (!window.pywebview?.api?.set_advisor_large_file_mb) return;
    try {
      const res = await window.pywebview.api.set_advisor_large_file_mb(mb);
      if (res?.ok && state) {
        state.settings = { ...state.settings, advisor_large_file_mb: res.advisor_large_file_mb };
        if (res.cleaner) state.cleaner = res.cleaner;
        renderCleaner(state);
        showToast(`Large-file threshold set to ${res.advisor_large_file_mb} MB.`);
      } else if (res?.error) {
        showToast(res.error, true);
      }
    } catch (err) {
      showErrorToast("Could not update file size threshold.", err);
    }
  });

  async function handleAddCustomFolder() {
    if (!window.pywebview?.api?.pick_advisor_custom_folder) return;
    try {
      const res = await window.pywebview.api.pick_advisor_custom_folder();
      if (res?.cancelled) return;
      if (res?.ok && state) {
        state.settings = { ...state.settings, advisor_custom_folders: res.advisor_custom_folders || [] };
        if (res.cleaner) state.cleaner = res.cleaner;
        renderCleaner(state);
        showToast(`Added scan folder: ${res.added}`);
      } else {
        showToast(res?.error || "Could not add custom scan folder.", true);
      }
    } catch (err) {
      showErrorToast("Could not add custom scan folder.", err);
    }
  }

  document.getElementById("btn-add-folder")?.addEventListener("click", handleAddCustomFolder);
  document.getElementById("btn-modal-add-folder")?.addEventListener("click", handleAddCustomFolder);

  document.getElementById("btn-close").addEventListener("click", () => {
    window.pywebview?.api.close_to_tray();
  });

  document.getElementById("toggle-startup").addEventListener("change", async (e) => {
    if (!window.pywebview?.api) return;
    const desired = Boolean(e.target.checked);
    try {
      const res = await window.pywebview.api.set_start_with_windows(desired);
      e.target.checked = Boolean(res?.start_with_windows);
      if (res?.error) {
        showToast(res.error, true);
      } else {
        showToast(res?.note || "Updated startup preference.");
      }
    } catch (err) {
      e.target.checked = !desired;
      showErrorToast("Could not update startup setting.", err);
    }
  });

  document.getElementById("btn-open-rbin-settings")?.addEventListener("click", () => {
    triggerWindowsShortcut("recycle_bin", "Windows Recycle Bin");
  });

  document.getElementById("btn-open-apps-settings")?.addEventListener("click", () => {
    triggerWindowsShortcut("apps", "Windows Apps & Features");
  });

  document.getElementById("btn-open-storage-sense")?.addEventListener("click", () => {
    triggerWindowsShortcut("storage", "Windows Storage Sense");
  });

  document.querySelectorAll(".advisor-kpi-card[data-advisor-cat]").forEach((card) => {
    card.addEventListener("click", () => {
      const cat = card.dataset.advisorCat || "All";
      cleanerCategory = cleanerCategory === cat ? "All" : cat;
      if (state?.cleaner?.scanned) {
        loadCleanerPage(1);
      } else {
        document.querySelectorAll(".advisor-kpi-card[data-advisor-cat]").forEach((c) => {
          c.classList.toggle("active", c.dataset.advisorCat === cleanerCategory);
        });
      }
    });
  });

  document.getElementById("advisor-search-input")?.addEventListener("input", (e) => {
    advisorSearch = e.target.value || "";
    clearTimeout(advisorSearchTimer);
    advisorSearchTimer = setTimeout(() => {
      loadCleanerPage(1);
    }, 120);
  });

  document.getElementById("advisor-age-filter")?.addEventListener("change", (e) => {
    advisorMinAgeDays = Number(e.target.value || 0);
    loadCleanerPage(1);
  });

  document.getElementById("advisor-size-filter")?.addEventListener("change", (e) => {
    advisorMinSizeMb = Number(e.target.value || 0);
    loadCleanerPage(1);
  });

  document.getElementById("advisor-sort-select")?.addEventListener("change", (e) => {
    advisorSortBy = e.target.value || "size_desc";
    loadCleanerPage(1);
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
      if (cleanerResult?.error) {
        showToast(cleanerResult.error, true);
        return;
      }
      inspectedCleanerId = null;
      cleanerCategory = "All";
      advisorSearch = "";
      advisorMinAgeDays = 0;
      advisorMinSizeMb = 0;
      advisorSortBy = "size_desc";
      cleanerPage = 1;
      const searchEl = document.getElementById("advisor-search-input");
      if (searchEl) searchEl.value = "";
      const ageEl = document.getElementById("advisor-age-filter");
      if (ageEl) ageEl.value = "0";
      const sizeEl = document.getElementById("advisor-size-filter");
      if (sizeEl) sizeEl.value = "0";
      const sortEl = document.getElementById("advisor-sort-select");
      if (sortEl) sortEl.value = "size_desc";

      if (state) {
        state.cleaner = cleanerResult;
        renderCleaner(state);
      }
      const total = cleanerResult.summary?.total_items ?? cleanerResult.total_matching ?? 0;
      showToast(`Advisor scan complete: ${total.toLocaleString()} suggestions found.`);
    } catch (err) {
      showErrorToast("Storage Advisor scan failed.", err);
    } finally {
      btn.disabled = false;
      btn.textContent = "Scan Suggestions";
    }
  });

  document.getElementById("btn-detail-explorer")?.addEventListener("click", async () => {
    const item = getInspectedAdvisorItem();
    if (!item?.explorer_target) return;
    await triggerOpenInExplorer(item.explorer_target, item.name);
  });

  document.getElementById("btn-detail-apps")?.addEventListener("click", async () => {
    await triggerWindowsShortcut("apps", "Windows Apps & Features");
  });

  document.getElementById("btn-detail-copy")?.addEventListener("click", async () => {
    const item = getInspectedAdvisorItem();
    const target = item?.explorer_target || item?.path;
    if (!target) return;
    const ok = await copyTextToClipboard(target);
    showToast(ok ? "Copied path to clipboard." : "Could not copy path.");
  });

  document.getElementById("btn-detail-dismiss")?.addEventListener("click", async () => {
    const item = getInspectedAdvisorItem();
    if (!item || !window.pywebview?.api) return;
    try {
      const updated = await window.pywebview.api.dismiss_advisor_item(
        item.id,
        cleanerPage,
        CLEANER_PAGE_SIZE,
        cleanerCategory,
        advisorSearch,
        advisorMinAgeDays,
        advisorMinSizeMb,
        advisorSortBy
      );
      inspectedCleanerId = null;
      if (state) {
        state.cleaner = updated;
        renderCleaner(state);
      }
      showToast(`Ignored "${item.name}" across restarts.`);
    } catch (err) {
      showErrorToast("Could not ignore suggestion.", err);
    }
  });

  document.getElementById("btn-restore-dismissed")?.addEventListener("click", async () => {
    if (!window.pywebview?.api) return;
    try {
      const updated = await window.pywebview.api.restore_dismissed_advisor_items(
        1,
        CLEANER_PAGE_SIZE,
        cleanerCategory,
        advisorSearch,
        advisorMinAgeDays,
        advisorMinSizeMb,
        advisorSortBy
      );
      if (state) {
        state.cleaner = updated;
        renderCleaner(state);
      }
      showToast("Restored ignored suggestions.");
    } catch (err) {
      showErrorToast("Could not restore ignored suggestions.", err);
    }
  });

  document.getElementById("btn-view-log").addEventListener("click", async () => {
    if (window.pywebview?.api) {
      try {
        const logData = await window.pywebview.api.get_cleaner_log();
        document.getElementById("log-modal-path").textContent = logData.path || "";
        document.getElementById("log-modal-lines").textContent =
          logData.lines && logData.lines.length ? logData.lines.join("\n") : "No cleaner actions logged yet.";
      } catch (err) {
        showErrorToast("Could not load cleaner log.", err);
        return;
      }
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
    const hasCustomFilter =
      cleanerCategory !== "All" ||
      Boolean(advisorSearch) ||
      Boolean(advisorMinAgeDays) ||
      Boolean(advisorMinSizeMb) ||
      advisorSortBy !== "size_desc" ||
      cleanerPage > 1;
    const freshChanged =
      Boolean(fresh.cleaner?.scanned) &&
      Boolean(prevCleaner?.scanned) &&
      getCleanerFingerprint(fresh.cleaner) !== renderedCleanerFingerprint;

    state = fresh;
    if (prevCleaner && prevCleaner.scanned) {
      if (freshChanged && !hasCustomFilter && !fresh.cleaner.dismissed_count) {
        // Default view: fresh.cleaner already has pruned live items and updated totals
      } else {
        state.cleaner = {
          ...prevCleaner,
          running_browsers: fresh.cleaner?.running_browsers || prevCleaner.running_browsers,
          running_installers: fresh.cleaner?.running_installers || prevCleaner.running_installers,
        };
      }
    }
    renderVisibleTab(state);
    if (freshChanged && (hasCustomFilter || fresh.cleaner?.dismissed_count) && getActiveTabName() === "cleaner") {
      syncCleanerAfterExternalAction(false);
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
      if (getActiveTabName() === "cleaner" && state?.cleaner?.scanned) {
        syncCleanerAfterExternalAction(true);
      }
    }
  });
  window.addEventListener("focus", () => {
    if (!uiPaused && !document.hidden && getActiveTabName() === "cleaner" && state?.cleaner?.scanned) {
      syncCleanerAfterExternalAction(true);
    }
  });
}

window.addEventListener("pywebviewready", init);
