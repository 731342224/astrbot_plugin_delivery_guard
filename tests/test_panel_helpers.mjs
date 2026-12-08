import test from "node:test";
import assert from "node:assert/strict";
import {
  buildDailyTrendModel,
  collectOriginOptions,
  computeStageCounts,
  escapeHtml,
  filterAndSortRecords,
  formatDayKey,
  formatRelativeTime,
  highlightHtml,
  resolveNotifyStatus,
} from "../views/delivery-ledger/helpers.js";

test("escapeHtml escapes dangerous HTML characters", () => {
  assert.equal(
    escapeHtml(`<script>"a" & 'b'</script>`),
    "&lt;script&gt;&quot;a&quot; &amp; &#39;b&#39;&lt;/script&gt;"
  );
});

test("highlightHtml escapes HTML while highlighting case-insensitively", () => {
  assert.equal(
    highlightHtml("HTTP <Timeout> error", "timeout"),
    "HTTP &lt;<mark>Timeout</mark>&gt; error"
  );
  assert.equal(highlightHtml("plain <text>", ""), "plain &lt;text&gt;");
});

test("formatRelativeTime handles recent, yesterday, and older dates", () => {
  const now = new Date(2026, 11, 1, 10, 30, 0);
  assert.equal(formatRelativeTime("2026-12-01 10:29:40", now), "刚刚");
  assert.equal(formatRelativeTime("2026-12-01 10:15:00", now), "15 分钟前");
  assert.equal(formatRelativeTime("2026-12-01 07:10:00", now), "3 小时前");
  assert.equal(formatRelativeTime("2026-11-30 22:05:00", now), "昨天 22:05");
  assert.equal(formatRelativeTime("2026-11-27 09:08:00", now), "11-27 09:08");
});

test("resolveNotifyStatus distinguishes notified, exhausted, expired, and pending", () => {
  const now = new Date(2026, 11, 1, 10, 0, 0);
  assert.equal(resolveNotifyStatus({ notified_to_ai: true }, now), "notified");
  assert.equal(resolveNotifyStatus({ notified_to_ai: false, inject_attempts: 2, failed_at: "2026-12-01 09:00:00" }, now), "exhausted");
  assert.equal(resolveNotifyStatus({ notified_to_ai: false, inject_attempts: 0, failed_at: "2026-11-29 09:00:00" }, now), "expired");
  assert.equal(resolveNotifyStatus({ notified_to_ai: false, inject_attempts: 1, failed_at: "2026-12-01 09:00:00" }, now), "pending");
  assert.equal(resolveNotifyStatus({ notify_status: "expired", notified_to_ai: false }, now), "expired");
});

test("buildDailyTrendModel aligns 14 days ending today and calculates bar heights", () => {
  const today = new Date(2026, 11, 1);
  const todayKey = formatDayKey(today);
  const model = buildDailyTrendModel(
    [
      { failed_at: `${todayKey} 08:00:00`, failure_type: "delivery_error" },
      { failed_at: `${todayKey} 09:00:00`, failure_type: "llm_api_error" },
      { failed_at: "2026-11-28 12:00:00", failure_type: "plugin_error" },
      { failed_at: "2026-10-01 12:00:00", failure_type: "delivery_error" }, // outside 14d window
    ],
    14,
    today
  );
  assert.equal(model.items.length, 14);
  assert.equal(model.maxCount, 2);
  const last = model.items[13];
  assert.equal(last.dateKey, todayKey);
  assert.equal(last.isToday, true);
  assert.equal(last.count, 2);
  assert.equal(last.deliveryCount, 1);
  assert.equal(last.llmCount, 1);
  assert.equal(last.heightPct, 100);
});

test("computeStageCounts and collectOriginOptions summarize records accurately", () => {
  const recs = [
    { failure_stage: "reply_delivery", target_origin: "qq:1" },
    { failure_stage: "reply_delivery", target_origin: "qq:1" },
    { failure_stage: "llm_chat", target_origin: "" },
  ];
  const stages = computeStageCounts(recs);
  assert.equal(stages.reply_delivery, 2);
  assert.equal(stages.llm_chat, 1);
  assert.equal(stages.plugin_inject, 0);

  const origins = collectOriginOptions(recs);
  assert.deepEqual(origins, [
    { value: "qq:1", label: "qq:1", count: 2 },
    { value: "__global__", label: "全局 / 未指定会话", count: 1 },
  ]);
});

test("filterAndSortRecords supports multi-dimensional filtering and sorting", () => {
  const now = new Date(2026, 11, 1, 12, 0, 0);
  const recs = [
    {
      record_id: "r1",
      failure_type: "delivery_error",
      failure_stage: "reply_delivery",
      error_label: "请求超时",
      target_origin: "qq:100",
      content: "hello",
      error_reason: "timeout",
      failed_at: "2026-12-01 10:00:00",
      notified_to_ai: true,
      notify_status: "notified",
    },
    {
      record_id: "r2",
      failure_type: "llm_api_error",
      failure_stage: "llm_chat",
      error_label: "接口限流",
      target_origin: "",
      content: "summarize",
      error_reason: "429",
      failed_at: "2026-12-01 09:00:00",
      notified_to_ai: false,
      notify_status: "pending",
    },
    {
      record_id: "r3",
      failure_type: "delivery_error",
      failure_stage: "proactive_delivery",
      error_label: "网络连接失败",
      target_origin: "qq:100",
      content: "cron",
      error_reason: "reset",
      failed_at: "2026-11-30 08:00:00",
      notified_to_ai: false,
      notify_status: "expired",
    },
  ];

  assert.deepEqual(
    filterAndSortRecords(recs, { sort: "pending_first" }, now).map((r) => r.record_id),
    ["r2", "r3", "r1"]
  );
  assert.deepEqual(
    filterAndSortRecords(recs, { origin: "__global__" }, now).map((r) => r.record_id),
    ["r2"]
  );
  assert.deepEqual(
    filterAndSortRecords(recs, { notifyStatus: "inactive" }, now).map((r) => r.record_id),
    ["r3"]
  );
  assert.deepEqual(
    filterAndSortRecords(recs, { date: "2026-12-01", keyword: "timeout" }, now).map((r) => r.record_id),
    ["r1"]
  );
});
