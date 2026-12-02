/**
 * 发送失败记账与感知管家 - 控制面板前端逻辑 (views/delivery-ledger/app.js)
 * 通过 window.AstrBotPluginView Bridge SDK 与后端 API 通信，并同步 AstrBot 亮/暗主题与主色。
 */

import {
  ERROR_LABEL_ORDER,
  FAILURE_STAGE_META,
  FAILURE_TYPE_META,
  PAGE_SIZE,
  buildDailyTrendModel,
  collectOriginOptions,
  computeStageCounts,
  escapeHtml,
  filterAndSortRecords,
  formatDayKey,
  formatRelativeTime,
  highlightHtml,
  resolveNotifyStatus,
} from "./helpers.js";

const PLUGIN_NAME = "astrbot_plugin_delivery_guard";
const PREFS_KEY = "delivery_guard_panel_prefs_v1";

function loadPrefs() {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function savePrefs() {
  try {
    localStorage.setItem(
      PREFS_KEY,
      JSON.stringify({ insightsCollapsed: state.insightsCollapsed })
    );
  } catch {
    // 忽略无痕模式或 iframe 限制
  }
}

const initialPrefs = loadPrefs();

const state = {
  connected: false,
  overview: {
    version: "1.1.1",
    today_total: 0,
    period_total: 0,
    total_records: 0,
    pending_count: 0,
    retention_days: 14,
    auto_notify_ai_on_next_turn: true,
    notify_global_errors: false,
    today_by_label: {},
    period_by_label: {},
    by_failure_type: {},
    records: [],
  },
  filters: {
    type: "all",
    stage: "all",
    label: "all",
    notifyStatus: "all",
    origin: "all",
    date: "",
    keyword: "",
    sort: "time_desc",
  },
  visibleLimit: PAGE_SIZE,
  insightsCollapsed: Boolean(initialPrefs.insightsCollapsed),
  loading: false,
};

// ==================== Bridge SDK 与主题同步 ====================

function getBridge() {
  return window.AstrBotPluginView || window.AstrBotPluginPage || null;
}

async function waitForBridge(timeoutMs = 800) {
  let b = getBridge();
  if (b) return b;
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    await new Promise((r) => setTimeout(r, 40));
    b = getBridge();
    if (b) return b;
  }
  return null;
}

async function callBridgeApi(endpoint, method = "GET", payload = null) {
  const bridge = await waitForBridge(400);
  const cleanEndpoint = String(endpoint).replace(/^\/+/, "");
  const upperMethod = String(method).toUpperCase();

  if (bridge) {
    if (upperMethod === "GET" && typeof bridge.apiGet === "function") {
      return await bridge.apiGet(cleanEndpoint, payload || undefined);
    }
    if (upperMethod === "POST" && typeof bridge.apiPost === "function") {
      return await bridge.apiPost(cleanEndpoint, payload || {});
    }
    if (typeof bridge.request === "function") {
      return await bridge.request(cleanEndpoint, {
        method: upperMethod,
        body: payload,
        data: payload,
      });
    }
  }

  const fallbackUrls = [
    `/api/plug/${PLUGIN_NAME}/${cleanEndpoint}`,
    `/api/v1/plugins/extensions/${PLUGIN_NAME}/${cleanEndpoint}`,
    `/${PLUGIN_NAME}/${cleanEndpoint}`,
  ];

  const headers = { "Content-Type": "application/json" };
  try {
    const token = localStorage.getItem("token") || localStorage.getItem("astrbot_token");
    if (token) {
      headers["Authorization"] = token.startsWith("Bearer ") ? token : `Bearer ${token}`;
    }
  } catch {
    // sandbox iframe 下忽略 localStorage 异常
  }

  let lastError = null;
  for (const url of fallbackUrls) {
    try {
      const fetchOpts = {
        method: upperMethod,
        headers,
        credentials: "include",
      };
      if (upperMethod !== "GET" && payload !== null) {
        fetchOpts.body = JSON.stringify(payload);
      }
      const resp = await fetch(url, fetchOpts);
      if (resp.status === 404) continue;
      const rawText = await resp.text();
      let data = null;
      if (rawText) {
        try {
          data = JSON.parse(rawText);
        } catch {
          throw new Error(`HTTP ${resp.status}（非 JSON 响应）`);
        }
      }
      if (!resp.ok || data?.status === "error") {
        throw new Error(data?.message || `HTTP ${resp.status}`);
      }
      return data || {};
    } catch (err) {
      lastError = err;
    }
  }

  throw lastError || new Error("请求后端接口失败，请确认插件已在 AstrBot 中启用");
}

function applyThemeFromContext(ctx) {
  if (!ctx || typeof ctx !== "object") return;
  let theme = ctx.theme || ctx.colorMode || ctx.mode || "";
  if (typeof ctx.isDark === "boolean") {
    theme = ctx.isDark ? "dark" : "light";
  }
  const normalized = String(theme).toLowerCase().includes("dark") ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", normalized);

  const primary = ctx.themeColors && (ctx.themeColors.primary || ctx.themeColors.accent);
  if (typeof primary === "string" && /^#[0-9a-fA-F]{3,8}$|^rgb/.test(primary.trim())) {
    document.documentElement.style.setProperty("--accent", primary.trim());
  }
}

// ==================== 工具函数 ====================

function showToast(message, type = "info") {
  const container = document.getElementById("toastContainer");
  if (!container) return;
  const item = document.createElement("div");
  item.className = `toast-item ${type}`;
  item.textContent = message;
  container.appendChild(item);
  setTimeout(() => item.remove(), 3200);
}

async function copyText(text) {
  const value = String(text ?? "");
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // 降级到 textarea 选区复制
    }
  }
  const ta = document.createElement("textarea");
  ta.value = value;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  ta.remove();
  return ok;
}

function renderStatusBadge(rec) {
  const status = resolveNotifyStatus(rec);
  const attempts = Number(rec.inject_attempts || 0);
  if (status === "notified") {
    return `<span class="badge badge-notified">✓ 已告知 AI</span>`;
  }
  if (status === "exhausted") {
    return `<span class="badge badge-muted">⊘ 已达注入上限 (${attempts}/2)</span>`;
  }
  if (status === "expired") {
    return `<span class="badge badge-muted">⌛ 已超 24h 窗口</span>`;
  }
  return `<span class="badge badge-pending">⏳ 待下次对话告知 (${attempts}/2)</span>`;
}

// ==================== 数据加载与动作 ====================

async function loadOverview() {
  if (state.loading) return;
  state.loading = true;
  const refreshBtn = document.getElementById("refreshBtn");
  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.classList.add("is-spinning");
  }

  try {
    const res = await callBridgeApi("overview", "GET");
    const payload = res?.data && typeof res.data === "object" && "records" in res.data ? res.data : res;
    if (payload && typeof payload === "object") {
      state.overview = {
        ...state.overview,
        ...payload,
        records: Array.isArray(payload.records) ? payload.records : [],
      };
    }
    state.connected = true;
    document.getElementById("bridgeBanner")?.classList.add("hidden");
    renderAll();
  } catch (err) {
    state.connected = false;
    document.getElementById("bridgeBanner")?.classList.remove("hidden");
    showToast(`加载失败账本出错: ${err.message}`, "error");
    renderAll();
  } finally {
    state.loading = false;
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.classList.remove("is-spinning");
    }
  }
}

async function handleClearLedger() {
  const confirmBtn = document.getElementById("confirmClearBtn");
  if (confirmBtn) confirmBtn.disabled = true;
  try {
    const res = await callBridgeApi("clear", "POST", {});
    const msg = res?.message || res?.data?.message || "已清空所有失败账本记录";
    showToast(msg, "success");
    closeModal("clearModal");
    state.visibleLimit = PAGE_SIZE;
    await loadOverview();
  } catch (err) {
    showToast(`清空账本失败: ${err.message}`, "error");
  } finally {
    if (confirmBtn) confirmBtn.disabled = false;
  }
}

async function handleRecordAction(action, recordId, btnEl) {
  if (!recordId) return;
  if (btnEl) btnEl.disabled = true;
  try {
    const endpoint = action === "delete" ? "delete" : "mark_notified";
    const res = await callBridgeApi(endpoint, "POST", { record_id: recordId });
    const msg = res?.message || res?.data?.message || "操作成功";
    showToast(msg, "success");
    await loadOverview();
  } catch (err) {
    showToast(`操作失败: ${err.message}`, "error");
    if (btnEl) btnEl.disabled = false;
  }
}

// ==================== 渲染逻辑 ====================

function renderSummary() {
  const ov = state.overview;
  const retentionDays = Number(ov.retention_days || 14);
  const todayStr = formatDayKey(new Date());

  document.getElementById("versionBadge").textContent = `v${ov.version || "1.1.1"}`;
  document.getElementById("autoNotifyPill").textContent = `自动播报：${
    ov.auto_notify_ai_on_next_turn ? "开启" : "关闭"
  }`;
  document.getElementById("globalNotifyPill").textContent = `全局广播：${
    ov.notify_global_errors ? "开启" : "关闭"
  }`;
  document.getElementById("retentionPill").textContent = `保留 ${retentionDays} 天`;
  document.getElementById("periodTotalLabel").textContent = `近 ${retentionDays} 日累计`;
  document.getElementById("totalLedgerSub").textContent = `本地账本共 ${ov.total_records ?? 0} 条记录`;
  document.getElementById("trendTitle").textContent = `近 ${retentionDays} 日异常趋势`;

  document.getElementById("todayTotalVal").textContent = String(ov.today_total ?? 0);
  document.getElementById("periodTotalVal").textContent = String(ov.period_total ?? 0);

  const pendingVal = Number(ov.pending_count ?? 0);
  const pendingEl = document.getElementById("pendingCountVal");
  const pendingDot = document.getElementById("kpiPendingDot");
  pendingEl.textContent = String(pendingVal);
  pendingEl.classList.toggle("is-warn", pendingVal > 0);
  pendingEl.classList.toggle("is-ok", pendingVal === 0);
  if (pendingDot) {
    pendingDot.className = `kpi-dot ${pendingVal > 0 ? "dot-warn" : "dot-success"}`;
  }
  document.getElementById("pendingSubHint").textContent =
    pendingVal > 0 ? "点击筛选待播报记录" : "当前无积压待播报记录";

  const byType = ov.by_failure_type || {};
  const delCnt = Number(byType.delivery_error ?? 0);
  const llmCnt = Number(byType.llm_api_error ?? 0);
  const plugCnt = Number(byType.plugin_error ?? 0);
  const sumCnt = delCnt + llmCnt + plugCnt;

  document.getElementById("typeDeliveryVal").textContent = String(delCnt);
  document.getElementById("typeLlmVal").textContent = String(llmCnt);
  document.getElementById("typePluginVal").textContent = String(plugCnt);
  document.getElementById("periodShareTotal").textContent = `${sumCnt} 次`;

  document.getElementById("stackDelivery").style.width = sumCnt ? `${(delCnt / sumCnt) * 100}%` : "0%";
  document.getElementById("stackLlm").style.width = sumCnt ? `${(llmCnt / sumCnt) * 100}%` : "0%";
  document.getElementById("stackPlugin").style.width = sumCnt ? `${(plugCnt / sumCnt) * 100}%` : "0%";

  // KPI 高亮同步
  document.getElementById("kpiTodayCard")?.classList.toggle("active", state.filters.date === todayStr);
  document.getElementById("kpiPendingCard")?.classList.toggle("active", state.filters.notifyStatus === "pending");
  document.querySelectorAll(".legend-chip[data-quick-type]").forEach((btn) => {
    btn.classList.toggle("active", state.filters.type === btn.getAttribute("data-quick-type"));
  });
}

function renderInsights() {
  const cardBody = document.getElementById("insightsBody");
  const toggleBtn = document.getElementById("btnToggleInsights");
  if (cardBody && toggleBtn) {
    cardBody.classList.toggle("hidden", state.insightsCollapsed);
    toggleBtn.textContent = state.insightsCollapsed ? "展开" : "收起";
    toggleBtn.setAttribute("aria-expanded", String(!state.insightsCollapsed));
  }

  const records = state.overview.records || [];
  const retentionDays = Math.min(14, Number(state.overview.retention_days || 14));
  const trend = buildDailyTrendModel(records, retentionDays);
  const trendBarsEl = document.getElementById("trendBars");
  if (trendBarsEl) {
    trendBarsEl.style.gridTemplateColumns = `repeat(${trend.items.length}, minmax(0, 1fr))`;
    trendBarsEl.innerHTML = trend.items
      .map((item) => {
        const isActive = state.filters.date === item.dateKey;
        const classes = [
          "trend-col",
          item.count === 0 ? "is-zero" : "",
          item.isToday ? "is-today" : "",
          isActive ? "active" : "",
        ]
          .filter(Boolean)
          .join(" ");
        const title = `${item.dateKey}: ${item.count} 次（投递 ${item.deliveryCount} / 模型 ${item.llmCount} / 插件 ${item.pluginCount}）`;
        return `
          <button type="button" class="${classes}" data-date="${item.dateKey}" title="${escapeHtml(title)}">
            <span class="trend-count">${item.count > 0 ? item.count : ""}</span>
            <div class="trend-bar-track">
              <div class="trend-bar-fill" style="height: ${item.heightPct}%"></div>
            </div>
            <span class="trend-date">${escapeHtml(item.shortLabel)}</span>
          </button>
        `;
      })
      .join("");
  }

  const trendHint = document.getElementById("trendSelectedHint");
  if (trendHint) {
    trendHint.textContent = state.filters.date ? `已选中 ${state.filters.date}` : "点击柱子按日筛选";
  }

  // 原因分布条形排行
  const todayMap = state.overview.today_by_label || {};
  const periodMap = state.overview.period_by_label || {};
  const labels = [...ERROR_LABEL_ORDER];
  for (const k of Object.keys(periodMap)) {
    if (!labels.includes(k)) labels.push(k);
  }
  const maxPeriod = Math.max(1, ...labels.map((l) => Number(periodMap[l] ?? 0)));
  const reasonBarsEl = document.getElementById("reasonBars");
  if (reasonBarsEl) {
    reasonBarsEl.innerHTML = labels
      .map((label) => {
        const pCnt = Number(periodMap[label] ?? 0);
        const tCnt = Number(todayMap[label] ?? 0);
        const widthPct = pCnt > 0 ? Math.max(6, Math.round((pCnt / maxPeriod) * 100)) : 0;
        const active = state.filters.label === label;
        return `
          <button type="button" class="reason-bar-btn ${active ? "active" : ""}" data-label="${escapeHtml(label)}">
            <span class="reason-bar-fill" style="width: ${widthPct}%"></span>
            <span class="reason-bar-name">${escapeHtml(label)}</span>
            <span class="reason-bar-nums">今日 ${tCnt} / <strong>${pCnt}</strong></span>
          </button>
        `;
      })
      .join("");
  }

  // 故障环节快筛
  const stageCounts = computeStageCounts(records);
  const stagePillsEl = document.getElementById("stagePills");
  if (stagePillsEl) {
    stagePillsEl.innerHTML = Object.entries(FAILURE_STAGE_META)
      .map(([key, meta]) => {
        const cnt = stageCounts[key] || 0;
        const active = state.filters.stage === key;
        return `
          <button type="button" class="stage-pill ${active ? "active" : ""}" data-stage="${escapeHtml(key)}">
            <span>${escapeHtml(meta.text)}</span>
            <strong>${cnt}</strong>
          </button>
        `;
      })
      .join("");
  }

  const hasInsightFilter =
    Boolean(state.filters.date) || state.filters.label !== "all" || state.filters.stage !== "all";
  document.getElementById("resetInsightsFilterBtn")?.classList.toggle("hidden", !hasInsightFilter);
}

function renderOriginSelect() {
  const selectEl = document.getElementById("originSelect");
  if (!selectEl) return;
  const options = collectOriginOptions(state.overview.records || []);
  const current = state.filters.origin;
  const html = [
    `<option value="all">全部会话 (${(state.overview.records || []).length})</option>`,
    ...options.map(
      (opt) =>
        `<option value="${escapeHtml(opt.value)}">${escapeHtml(opt.label)} (${opt.count})</option>`
    ),
  ].join("");
  selectEl.innerHTML = html;
  const exists = current === "all" || options.some((o) => o.value === current);
  selectEl.value = exists ? current : "all";
  if (!exists) state.filters.origin = "all";
}

function syncToolbarControls() {
  document.querySelectorAll("#typeTabs .filter-pill").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-type") === state.filters.type);
  });
  document.querySelectorAll("#statusTabs .filter-pill").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-status") === state.filters.notifyStatus);
  });
  const searchInput = document.getElementById("searchInput");
  if (searchInput && searchInput.value !== state.filters.keyword) {
    searchInput.value = state.filters.keyword;
  }
  document.getElementById("btnClearSearch")?.classList.toggle("hidden", !state.filters.keyword.trim());
  const sortSelect = document.getElementById("sortSelect");
  if (sortSelect) sortSelect.value = state.filters.sort;
}

function renderActiveFilterChips(filteredCount, totalCount) {
  const countEl = document.getElementById("recordsCountLabel");
  const chipsEl = document.getElementById("activeFilterChips");
  const visibleCount = Math.min(filteredCount, state.visibleLimit);
  if (countEl) {
    countEl.textContent = `显示 ${visibleCount} / ${filteredCount} 条（账本共 ${totalCount} 条）`;
  }
  if (!chipsEl) return;

  const chips = [];
  if (state.filters.type !== "all") {
    chips.push({ key: "type", text: `大类：${FAILURE_TYPE_META[state.filters.type]?.short || state.filters.type}` });
  }
  if (state.filters.stage !== "all") {
    chips.push({ key: "stage", text: `环节：${FAILURE_STAGE_META[state.filters.stage]?.short || state.filters.stage}` });
  }
  if (state.filters.label !== "all") {
    chips.push({ key: "label", text: `原因：${state.filters.label}` });
  }
  if (state.filters.notifyStatus !== "all") {
    const map = { pending: "待告知 AI", notified: "已告知 AI", inactive: "上限/过期" };
    chips.push({ key: "notifyStatus", text: `状态：${map[state.filters.notifyStatus] || state.filters.notifyStatus}` });
  }
  if (state.filters.origin !== "all") {
    const label = state.filters.origin === "__global__" ? "全局/未指定" : state.filters.origin;
    chips.push({ key: "origin", text: `会话：${label}` });
  }
  if (state.filters.date) {
    chips.push({ key: "date", text: `日期：${state.filters.date}` });
  }
  if (state.filters.keyword.trim()) {
    chips.push({ key: "keyword", text: `搜索："${state.filters.keyword.trim()}"` });
  }

  if (!chips.length) {
    chipsEl.innerHTML = "";
    return;
  }

  chipsEl.innerHTML =
    chips
      .map(
        (c) =>
          `<button type="button" class="filter-chip" data-clear-filter="${c.key}" title="点击移除此筛选">${escapeHtml(c.text)} ×</button>`
      )
      .join("") +
    `<button type="button" class="btn btn-ghost btn-xs" data-clear-filter="all">全部清除</button>`;
}

function renderRecords() {
  const allRecords = state.overview.records || [];
  const filtered = filterAndSortRecords(allRecords, state.filters);
  const visible = filtered.slice(0, state.visibleLimit);

  syncToolbarControls();
  renderActiveFilterChips(filtered.length, allRecords.length);

  const listEl = document.getElementById("recordsList");
  const loadMoreWrap = document.getElementById("loadMoreWrap");
  const loadMoreBtn = document.getElementById("loadMoreBtn");

  if (!filtered.length) {
    loadMoreWrap?.classList.add("hidden");
    const isEmptyAll = allRecords.length === 0;
    listEl.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon-box ${isEmptyAll ? "is-ok" : "is-search"}">
          ${
            isEmptyAll
              ? `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>`
              : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>`
          }
        </div>
        <div class="empty-state-title">${
          isEmptyAll ? "一切运行正常，暂无发送失败记录" : "没有符合当前筛选条件的记录"
        }</div>
        <p>${
          isEmptyAll
            ? "所有平台消息投递与大模型 API 调用均正常完成，本地账本保持零写入。"
            : "可以点击上方筛选标签清除条件，或调整搜索关键词后重试。"
        }</p>
      </div>
    `;
    return;
  }

  const kw = state.filters.keyword.trim();
  const now = new Date();

  listEl.innerHTML = visible
    .map((rec) => {
      const typeMeta = FAILURE_TYPE_META[rec.failure_type] || {
        text: rec.failure_type || "未知故障",
        badgeClass: "badge-delivery",
        accent: "danger",
      };
      const stageText = rec.failure_stage_name || FAILURE_STAGE_META[rec.failure_stage]?.text || "";
      const stageBadge = stageText ? `<span class="badge badge-stage">${escapeHtml(stageText)}</span>` : "";
      const status = resolveNotifyStatus(rec, now);
      const notifyBadge = renderStatusBadge(rec);
      const rid = escapeHtml(rec.record_id || "");
      const relTime = formatRelativeTime(rec.failed_at, now);
      const originRaw = String(rec.target_origin || "").trim();
      const originFilterVal = originRaw || "__global__";
      const originDisplay = originRaw || "全局 / 未指定";

      const markBtn =
        status === "pending"
          ? `<button type="button" class="btn btn-ghost-accent btn-xs" data-action="mark_notified" data-id="${rid}">标记已处理</button>`
          : "";

      return `
        <article class="record-card accent-${typeMeta.accent}">
          <div class="record-header">
            <div class="record-badges">
              <span class="badge ${typeMeta.badgeClass}">${escapeHtml(typeMeta.text)}</span>
              ${stageBadge}
              <span class="badge badge-label">${escapeHtml(rec.error_label || "其他异常")}</span>
              ${notifyBadge}
            </div>
            <div class="record-header-right">
              <span class="record-time" title="${escapeHtml(rec.failed_at || "")}">${escapeHtml(relTime)} · ${escapeHtml(rec.failed_at || "")}</span>
              <div class="record-actions">
                ${markBtn}
                <button type="button" class="btn btn-ghost-danger btn-xs" data-action="delete" data-id="${rid}">删除</button>
              </div>
            </div>
          </div>

          <div class="record-meta-row">
            <span>会话：<button type="button" class="origin-chip-btn" data-filter-origin="${escapeHtml(originFilterVal)}" title="点击按该会话筛选">${highlightHtml(originDisplay, kw)}</button></span>
            <span>ID：<code class="record-id-code">${highlightHtml(rec.record_id || "", kw)}</code></span>
          </div>

          <div class="record-content">${highlightHtml(rec.content || "（无正文内容）", kw)}</div>

          <details class="record-details">
            <summary>查看原始完整报错文本（已脱敏）</summary>
            <div class="raw-error-wrap">
              <pre class="record-raw-error">${highlightHtml(rec.error_reason || "（无详细堆栈文本）", kw)}</pre>
              <button type="button" class="btn btn-secondary btn-xs copy-raw-btn" data-copy-id="${rid}">复制</button>
            </div>
          </details>
        </article>
      `;
    })
    .join("");

  if (loadMoreWrap && loadMoreBtn) {
    const remaining = filtered.length - visible.length;
    if (remaining > 0) {
      loadMoreWrap.classList.remove("hidden");
      loadMoreBtn.textContent = `加载更多（剩余 ${remaining} 条）`;
    } else {
      loadMoreWrap.classList.add("hidden");
    }
  }
}

function renderAll() {
  renderSummary();
  renderInsights();
  renderOriginSelect();
  renderRecords();
}

// ==================== 弹窗管理与导出 ====================

function openModal(id) {
  document.getElementById(id)?.classList.remove("hidden");
}

function closeModal(id) {
  document.getElementById(id)?.classList.add("hidden");
}

function getExportPayload() {
  const scope = document.getElementById("exportScopeSelect")?.value || "filtered";
  const allRecords = state.overview.records || [];
  const records = scope === "all" ? allRecords : filterAndSortRecords(allRecords, state.filters);
  return {
    exported_at: new Date().toISOString(),
    plugin: PLUGIN_NAME,
    version: state.overview.version || "1.1.1",
    scope,
    count: records.length,
    records,
  };
}

function refreshExportPreview() {
  const payload = getExportPayload();
  const preview = document.getElementById("exportPreview");
  const meta = document.getElementById("exportMeta");
  if (meta) {
    meta.textContent = `共 ${payload.count} 条记录（${payload.scope === "all" ? "全量" : "当前筛选"}）`;
  }
  if (preview) {
    preview.value = JSON.stringify(payload, null, 2);
  }
}

// ==================== 事件绑定 ====================

function resetAllFilters() {
  state.filters.type = "all";
  state.filters.stage = "all";
  state.filters.label = "all";
  state.filters.notifyStatus = "all";
  state.filters.origin = "all";
  state.filters.date = "";
  state.filters.keyword = "";
  state.visibleLimit = PAGE_SIZE;
}

function bindEvents() {
  document.getElementById("refreshBtn")?.addEventListener("click", () => loadOverview());
  document.getElementById("openClearModalBtn")?.addEventListener("click", () => openModal("clearModal"));
  document.getElementById("confirmClearBtn")?.addEventListener("click", handleClearLedger);

  document.getElementById("openExportModalBtn")?.addEventListener("click", () => {
    refreshExportPreview();
    openModal("exportModal");
  });
  document.getElementById("exportScopeSelect")?.addEventListener("change", refreshExportPreview);
  document.getElementById("copyExportBtn")?.addEventListener("click", async () => {
    const txt = document.getElementById("exportPreview")?.value || "";
    const ok = await copyText(txt);
    showToast(ok ? "已复制导出 JSON 到剪贴板" : "复制失败，请手动全选复制", ok ? "success" : "error");
  });
  document.getElementById("downloadExportBtn")?.addEventListener("click", () => {
    const txt = document.getElementById("exportPreview")?.value || "{}";
    const blob = new Blob([txt], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `delivery_ledger_${formatDayKey(new Date())}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast("已开始下载 JSON 文件", "success");
  });

  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.getAttribute("data-close-modal")));
  });
  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeModal(backdrop.id);
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeModal("clearModal");
      closeModal("exportModal");
    }
  });

  // 折叠洞察面板
  document.getElementById("btnToggleInsights")?.addEventListener("click", () => {
    state.insightsCollapsed = !state.insightsCollapsed;
    savePrefs();
    renderInsights();
  });

  document.getElementById("resetInsightsFilterBtn")?.addEventListener("click", () => {
    state.filters.date = "";
    state.filters.label = "all";
    state.filters.stage = "all";
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  // KPI 卡片联动
  document.getElementById("kpiTodayCard")?.addEventListener("click", () => {
    const todayStr = formatDayKey(new Date());
    state.filters.date = state.filters.date === todayStr ? "" : todayStr;
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });
  document.getElementById("kpiPeriodCard")?.addEventListener("click", () => {
    resetAllFilters();
    renderAll();
  });
  document.getElementById("kpiPendingCard")?.addEventListener("click", () => {
    state.filters.notifyStatus = state.filters.notifyStatus === "pending" ? "all" : "pending";
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });
  document.querySelectorAll(".legend-chip[data-quick-type]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-quick-type") || "all";
      state.filters.type = state.filters.type === target ? "all" : target;
      state.visibleLimit = PAGE_SIZE;
      renderAll();
    });
  });

  // 趋势柱状图点击按日筛选
  document.getElementById("trendBars")?.addEventListener("click", (e) => {
    const col = e.target.closest(".trend-col[data-date]");
    if (!col) return;
    const target = col.getAttribute("data-date") || "";
    state.filters.date = state.filters.date === target ? "" : target;
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  // 原因分布条点击筛选
  document.getElementById("reasonBars")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".reason-bar-btn[data-label]");
    if (!btn) return;
    const target = btn.getAttribute("data-label") || "all";
    state.filters.label = state.filters.label === target ? "all" : target;
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  // 故障环节点击筛选
  document.getElementById("stagePills")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".stage-pill[data-stage]");
    if (!btn) return;
    const target = btn.getAttribute("data-stage") || "all";
    state.filters.stage = state.filters.stage === target ? "all" : target;
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  // 工具栏标签与下拉
  document.getElementById("typeTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".filter-pill[data-type]");
    if (!btn) return;
    state.filters.type = btn.getAttribute("data-type") || "all";
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  document.getElementById("statusTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".filter-pill[data-status]");
    if (!btn) return;
    state.filters.notifyStatus = btn.getAttribute("data-status") || "all";
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  document.getElementById("originSelect")?.addEventListener("change", (e) => {
    state.filters.origin = e.target.value || "all";
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  document.getElementById("sortSelect")?.addEventListener("change", (e) => {
    state.filters.sort = e.target.value || "time_desc";
    state.visibleLimit = PAGE_SIZE;
    renderRecords();
  });

  document.getElementById("searchInput")?.addEventListener("input", (e) => {
    state.filters.keyword = e.target.value || "";
    state.visibleLimit = PAGE_SIZE;
    renderRecords();
  });

  document.getElementById("btnClearSearch")?.addEventListener("click", () => {
    state.filters.keyword = "";
    state.visibleLimit = PAGE_SIZE;
    renderRecords();
  });

  // 活跃筛选芯片移除
  document.getElementById("activeFilterChips")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-clear-filter]");
    if (!btn) return;
    const key = btn.getAttribute("data-clear-filter");
    if (key === "all") {
      resetAllFilters();
    } else if (key === "date" || key === "keyword") {
      state.filters[key] = "";
    } else if (key in state.filters) {
      state.filters[key] = "all";
    }
    state.visibleLimit = PAGE_SIZE;
    renderAll();
  });

  // 列表委托：单条操作 / 会话快筛 / 复制报错
  document.getElementById("recordsList")?.addEventListener("click", async (e) => {
    const actionBtn = e.target.closest("button[data-action][data-id]");
    if (actionBtn) {
      handleRecordAction(actionBtn.getAttribute("data-action"), actionBtn.getAttribute("data-id"), actionBtn);
      return;
    }

    const originBtn = e.target.closest("button[data-filter-origin]");
    if (originBtn) {
      const target = originBtn.getAttribute("data-filter-origin") || "all";
      state.filters.origin = state.filters.origin === target ? "all" : target;
      state.visibleLimit = PAGE_SIZE;
      renderAll();
      return;
    }

    const copyBtn = e.target.closest("button[data-copy-id]");
    if (copyBtn) {
      const rid = copyBtn.getAttribute("data-copy-id");
      const rec = (state.overview.records || []).find((r) => r.record_id === rid);
      const ok = await copyText(rec?.error_reason || "");
      showToast(ok ? "已复制原始报错文本" : "复制失败", ok ? "success" : "error");
    }
  });

  document.getElementById("loadMoreBtn")?.addEventListener("click", () => {
    state.visibleLimit += PAGE_SIZE;
    renderRecords();
  });
}

async function init() {
  if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
    document.documentElement.setAttribute("data-theme", "dark");
  }
  const bridge = await waitForBridge(600);
  if (bridge && typeof bridge.onContext === "function") {
    bridge.onContext((ctx) => applyThemeFromContext(ctx));
  }
  if (bridge && typeof bridge.getContext === "function") {
    try {
      const ctx = await bridge.getContext();
      applyThemeFromContext(ctx);
    } catch {
      // 忽略上下文读取异常
    }
  }

  bindEvents();
  await loadOverview();
}

document.addEventListener("DOMContentLoaded", init);
