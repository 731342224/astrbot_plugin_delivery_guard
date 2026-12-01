/**
 * 发送失败记账与感知管家 - 面板纯函数与数据建模模块
 * 同时服务于浏览器端 ES Module 与本机 Node `node --test` 单元测试。
 */

export const PAGE_SIZE = 24;

export const FAILURE_TYPE_META = {
  delivery_error: { text: "平台投递失败", short: "平台投递", badgeClass: "badge-delivery", accent: "danger" },
  llm_api_error: { text: "大模型 API 失败", short: "模型 API", badgeClass: "badge-llm", accent: "warn" },
  plugin_error: { text: "插件注入异常", short: "插件自身", badgeClass: "badge-plugin", accent: "purple" },
};

export const FAILURE_STAGE_META = {
  reply_delivery: { text: "对话回复投递", short: "回复投递" },
  proactive_delivery: { text: "主动推送/定时消息投递", short: "主动推送" },
  llm_chat: { text: "大模型回复生成", short: "回复生成" },
  llm_background: { text: "后台主动生成任务", short: "后台生成" },
  plugin_inject: { text: "插件自身注入", short: "插件注入" },
};

export const ERROR_LABEL_ORDER = [
  "请求超时",
  "网络连接失败",
  "接口限流",
  "鉴权或配额异常",
  "风控或内容拦截",
  "上下文或参数异常",
  "服务端异常",
  "插件注入异常",
  "其他异常",
];

export function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function highlightHtml(text, query) {
  const raw = String(text ?? "");
  const q = String(query ?? "").trim();
  if (!q) return escapeHtml(raw);
  const lowerRaw = raw.toLowerCase();
  const lowerQ = q.toLowerCase();
  let cursor = 0;
  let result = "";
  while (cursor < raw.length) {
    const idx = lowerRaw.indexOf(lowerQ, cursor);
    if (idx === -1) {
      result += escapeHtml(raw.slice(cursor));
      break;
    }
    if (idx > cursor) {
      result += escapeHtml(raw.slice(cursor, idx));
    }
    result += `<mark>${escapeHtml(raw.slice(idx, idx + q.length))}</mark>`;
    cursor = idx + q.length;
  }
  return result;
}

export function formatDayKey(dateObj) {
  const y = dateObj.getFullYear();
  const m = String(dateObj.getMonth() + 1).padStart(2, "0");
  const d = String(dateObj.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export function parseFailedAtDate(failedAtStr) {
  const raw = String(failedAtStr ?? "").trim();
  if (!raw) return null;
  const normalized = raw.includes("T") ? raw : raw.replace(" ", "T");
  const dt = new Date(normalized);
  return Number.isNaN(dt.getTime()) ? null : dt;
}

export function formatRelativeTime(failedAtStr, nowInput = new Date()) {
  const dt = parseFailedAtDate(failedAtStr);
  if (!dt) return String(failedAtStr || "--");
  const now = nowInput instanceof Date ? nowInput : new Date(nowInput);
  const diffSec = Math.floor((now.getTime() - dt.getTime()) / 1000);
  if (diffSec < 0) {
    return `${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")} ${String(dt.getHours()).padStart(2, "0")}:${String(dt.getMinutes()).padStart(2, "0")}`;
  }
  if (diffSec < 60) return "刚刚";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  if (diffSec < 86400 && formatDayKey(dt) === formatDayKey(now)) {
    return `${Math.floor(diffSec / 3600)} 小时前`;
  }
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  const hhmm = `${String(dt.getHours()).padStart(2, "0")}:${String(dt.getMinutes()).padStart(2, "0")}`;
  if (formatDayKey(dt) === formatDayKey(yesterday)) {
    return `昨天 ${hhmm}`;
  }
  return `${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")} ${hhmm}`;
}

export function resolveNotifyStatus(rec, nowInput = new Date(), windowHours = 24, maxAttempts = 2) {
  if (!rec || typeof rec !== "object") return "expired";
  if (rec.notify_status) return String(rec.notify_status);
  if (rec.notified_to_ai) return "notified";
  if (Number(rec.inject_attempts || 0) >= maxAttempts) return "exhausted";
  const dt = parseFailedAtDate(rec.failed_at);
  if (!dt) return "expired";
  const now = nowInput instanceof Date ? nowInput : new Date(nowInput);
  const cutoffMs = now.getTime() - Math.max(1, Number(windowHours) || 24) * 3600 * 1000;
  return dt.getTime() >= cutoffMs ? "pending" : "expired";
}

export function buildDailyTrendModel(records, days = 14, todayInput = new Date()) {
  const safeDays = Math.max(1, Math.min(30, Number(days) || 14));
  const today = new Date(todayInput.getFullYear(), todayInput.getMonth(), todayInput.getDate());
  const todayKey = formatDayKey(today);

  const buckets = new Map();
  for (let i = safeDays - 1; i >= 0; i -= 1) {
    const d = new Date(today);
    d.setDate(today.getDate() - i);
    const key = formatDayKey(d);
    buckets.set(key, {
      dateKey: key,
      shortLabel: `${d.getMonth() + 1}/${d.getDate()}`,
      count: 0,
      deliveryCount: 0,
      llmCount: 0,
      pluginCount: 0,
      isToday: key === todayKey,
    });
  }

  for (const rec of records || []) {
    const dayKey = String(rec?.failed_at || "").slice(0, 10);
    const bucket = buckets.get(dayKey);
    if (!bucket) continue;
    bucket.count += 1;
    if (rec.failure_type === "delivery_error") bucket.deliveryCount += 1;
    else if (rec.failure_type === "llm_api_error") bucket.llmCount += 1;
    else if (rec.failure_type === "plugin_error") bucket.pluginCount += 1;
  }

  const list = Array.from(buckets.values());
  const maxCount = list.reduce((mx, item) => Math.max(mx, item.count), 0);
  for (const item of list) {
    item.heightPct = maxCount > 0 && item.count > 0 ? Math.max(12, Math.round((item.count / maxCount) * 100)) : 0;
  }
  return {
    days: safeDays,
    maxCount,
    items: list,
  };
}

export function computeStageCounts(records) {
  const counts = {};
  for (const key of Object.keys(FAILURE_STAGE_META)) {
    counts[key] = 0;
  }
  for (const rec of records || []) {
    const stage = String(rec?.failure_stage || "").trim();
    if (stage) {
      counts[stage] = (counts[stage] || 0) + 1;
    }
  }
  return counts;
}

export function collectOriginOptions(records) {
  const map = new Map();
  for (const rec of records || []) {
    const raw = String(rec?.target_origin || "").trim();
    const key = raw || "__global__";
    const label = raw || "全局 / 未指定会话";
    const prev = map.get(key);
    if (prev) {
      prev.count += 1;
    } else {
      map.set(key, { value: key, label, count: 1 });
    }
  }
  return Array.from(map.values()).sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
}

export function filterAndSortRecords(records, filters = {}, nowInput = new Date()) {
  const {
    type = "all",
    stage = "all",
    label = "all",
    notifyStatus = "all",
    origin = "all",
    date = "",
    keyword = "",
    sort = "time_desc",
  } = filters || {};

  const kw = String(keyword || "").trim().toLowerCase();
  const datePrefix = String(date || "").trim();

  const filtered = (records || []).filter((rec) => {
    if (type !== "all" && rec.failure_type !== type) return false;
    if (stage !== "all" && rec.failure_stage !== stage) return false;
    if (label !== "all" && rec.error_label !== label) return false;

    if (notifyStatus !== "all") {
      const status = resolveNotifyStatus(rec, nowInput);
      if (notifyStatus === "inactive") {
        if (status !== "exhausted" && status !== "expired") return false;
      } else if (status !== notifyStatus) {
        return false;
      }
    }

    if (origin !== "all") {
      const recOrigin = String(rec.target_origin || "").trim() || "__global__";
      if (recOrigin !== origin) return false;
    }

    if (datePrefix && !String(rec.failed_at || "").startsWith(datePrefix)) {
      return false;
    }

    if (kw) {
      const stageName = rec.failure_stage_name || FAILURE_STAGE_META[rec.failure_stage]?.text || "";
      const typeName = FAILURE_TYPE_META[rec.failure_type]?.text || "";
      const haystack = [
        rec.record_id,
        rec.target_origin,
        stageName,
        rec.failure_stage,
        typeName,
        rec.content,
        rec.error_reason,
        rec.error_label,
        rec.failed_at,
      ]
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(kw)) return false;
    }

    return true;
  });

  const sorted = [...filtered];
  if (sort === "time_asc") {
    sorted.sort((a, b) => String(a.failed_at || "").localeCompare(String(b.failed_at || "")));
  } else if (sort === "pending_first") {
    const rank = { pending: 0, exhausted: 1, expired: 2, notified: 3 };
    sorted.sort((a, b) => {
      const ra = rank[resolveNotifyStatus(a, nowInput)] ?? 9;
      const rb = rank[resolveNotifyStatus(b, nowInput)] ?? 9;
      if (ra !== rb) return ra - rb;
      return String(b.failed_at || "").localeCompare(String(a.failed_at || ""));
    });
  } else {
    sorted.sort((a, b) => String(b.failed_at || "").localeCompare(String(a.failed_at || "")));
  }

  return sorted;
}
