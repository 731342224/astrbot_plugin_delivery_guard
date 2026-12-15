import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const VIEW_DIR = path.resolve(__dirname, "..", "views", "delivery-ledger");
const PORT = Number(process.env.PORT || 4174);

const MIME_TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
};

const MOCK_BRIDGE_SNIPPET = `
<style>
  #devThemeDock {
    position: fixed;
    left: 16px;
    bottom: 16px;
    z-index: 1500;
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 7px 12px;
    border-radius: 999px;
    background: var(--surface);
    border: 1px solid var(--border-strong);
    box-shadow: var(--shadow-md);
    font-size: 12px;
    color: var(--text-secondary);
  }
  #devThemeDock button {
    border: 1px solid var(--border);
    background: var(--surface-muted);
    color: var(--text);
    border-radius: 999px;
    padding: 3px 9px;
    font-size: 11.5px;
    cursor: pointer;
    font-family: inherit;
  }
  #devThemeDock .swatch {
    width: 15px;
    height: 15px;
    padding: 0;
    border-radius: 50%;
    border: 2px solid var(--surface);
    box-shadow: 0 0 0 1px var(--border-strong);
  }
</style>
<div id="devThemeDock" aria-label="本地预览主题调试">
  <span>本地预览</span>
  <button type="button" id="devToggleDark">切换深色</button>
  <button type="button" class="swatch" data-color="#4f46e5" style="background:#4f46e5" title="靛蓝"></button>
  <button type="button" class="swatch" data-color="#059669" style="background:#059669" title="翠绿"></button>
  <button type="button" class="swatch" data-color="#e11d48" style="background:#e11d48" title="玫瑰"></button>
  <button type="button" class="swatch" data-color="#d97706" style="background:#d97706" title="琥珀"></button>
  <button type="button" class="swatch" data-color="#2563eb" style="background:#2563eb" title="天蓝"></button>
</div>
<script>
(function () {
  const now = new Date();
  const fmt = (msOffset) => {
    const d = new Date(now.getTime() - msOffset);
    const pad = (n) => String(n).padStart(2, "0");
    return (
      d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds())
    );
  };

  const STAGE_NAMES = {
    reply_delivery: "对话回复投递",
    proactive_delivery: "主动推送/定时消息投递",
    llm_chat: "大模型回复生成",
    llm_background: "后台主动生成任务",
    plugin_inject: "插件自身注入",
  };

  let records = [
    {
      record_id: "20261201091000_a1b2c3",
      failure_type: "delivery_error",
      failure_stage: "reply_delivery",
      failure_stage_name: STAGE_NAMES.reply_delivery,
      error_label: "请求超时",
      error_reason: "TimeoutError: OneBot send_group_msg timed out after 15.0s (group=888999)",
      target_origin: "aiocqhttp:GroupMessage:888999",
      content: "刚刚帮你在备忘录里记好了明早 8:30 的会议提醒，记得带电脑。",
      failed_at: fmt(18 * 60 * 1000),
      notified_to_ai: false,
      inject_attempts: 0,
      notify_status: "pending",
    },
    {
      record_id: "20261201083000_d4e5f6",
      failure_type: "llm_api_error",
      failure_stage: "llm_chat",
      failure_stage_name: STAGE_NAMES.llm_chat,
      error_label: "接口限流",
      error_reason: "HTTP 429 Too Many Requests: Rate limit reached for requests per min (RPM). Authorization: Bearer [REDACTED]",
      target_origin: "aiocqhttp:FriendMessage:10001",
      content: "帮我总结一下刚才发的这三份日志里最关键的报错原因",
      failed_at: fmt(55 * 60 * 1000),
      notified_to_ai: false,
      inject_attempts: 1,
      notify_status: "pending",
    },
    {
      record_id: "20261130224000_g7h8i9",
      failure_type: "delivery_error",
      failure_stage: "proactive_delivery",
      failure_stage_name: STAGE_NAMES.proactive_delivery,
      error_label: "风控或内容拦截",
      error_reason: "平台投递返回失败结果: retcode=10002, wording=消息触发群聊风控策略被拦截",
      target_origin: "aiocqhttp:GroupMessage:666777",
      content: "[定时提醒] 今晚 23:00 的备份任务已经自动完成。",
      failed_at: fmt(10 * 3600 * 1000),
      notified_to_ai: true,
      inject_attempts: 1,
      notify_status: "notified",
    },
    {
      record_id: "20261130152000_j1k2l3",
      failure_type: "llm_api_error",
      failure_stage: "llm_background",
      failure_stage_name: STAGE_NAMES.llm_background,
      error_label: "鉴权或配额异常",
      error_reason: "APIStatusError: Error code: 401 - invalid_api_key sk-proj***[REDACTED]",
      target_origin: "",
      content: "后台主动生成 / 定时任务",
      failed_at: fmt(18 * 3600 * 1000),
      notified_to_ai: false,
      inject_attempts: 2,
      notify_status: "exhausted",
    },
    {
      record_id: "20261128110500_m4n5o6",
      failure_type: "delivery_error",
      failure_stage: "reply_delivery",
      failure_stage_name: STAGE_NAMES.reply_delivery,
      error_label: "网络连接失败",
      error_reason: "ClientConnectorError: Cannot connect to host 127.0.0.1:3001 ssl:default [Connection refused]",
      target_origin: "aiocqhttp:FriendMessage:10001",
      content: "这是刚刚整理好的周报模板，请查收。",
      failed_at: fmt(70 * 3600 * 1000),
      notified_to_ai: false,
      inject_attempts: 1,
      notify_status: "expired",
    },
    {
      record_id: "20261125194500_p7q8r9",
      failure_type: "plugin_error",
      failure_stage: "plugin_inject",
      failure_stage_name: STAGE_NAMES.plugin_inject,
      error_label: "插件注入异常",
      error_reason: "ValueError: mock serialization error during pre-check",
      target_origin: "aiocqhttp:GroupMessage:888999",
      content: "执行失败账本上下文注入时发生异常",
      failed_at: fmt(6 * 24 * 3600 * 1000),
      notified_to_ai: true,
      inject_attempts: 1,
      notify_status: "notified",
    },
  ];

  function computeOverview() {
    const todayPrefix = fmt(0).slice(0, 10);
    const labels = ["请求超时", "网络连接失败", "接口限流", "服务端异常", "鉴权或配额异常", "风控或内容拦截", "上下文或参数异常", "插件注入异常", "其他异常"];
    const today_by_label = Object.fromEntries(labels.map((l) => [l, 0]));
    const period_by_label = Object.fromEntries(labels.map((l) => [l, 0]));
    const by_failure_type = { delivery_error: 0, llm_api_error: 0, plugin_error: 0 };
    let today_total = 0;
    let pending_count = 0;

    for (const r of records) {
      if (r.failed_at.startsWith(todayPrefix)) {
        today_total += 1;
        today_by_label[r.error_label] = (today_by_label[r.error_label] || 0) + 1;
      }
      period_by_label[r.error_label] = (period_by_label[r.error_label] || 0) + 1;
      if (r.failure_type in by_failure_type) by_failure_type[r.failure_type] += 1;
      if (r.notify_status === "pending") pending_count += 1;
    }

    return {
      status: "ok",
      version: "1.1.3",
      today_total,
      period_total: records.length,
      total_records: records.length,
      pending_count,
      retention_days: 14,
      auto_notify_ai_on_next_turn: true,
      notify_global_errors: false,
      today_by_label,
      period_by_label,
      by_failure_type,
      records: [...records].sort((a, b) => b.failed_at.localeCompare(a.failed_at)),
    };
  }

  let ctxState = { isDark: false, theme: "light", themeColors: { primary: "#4f46e5" } };
  const listeners = new Set();

  window.AstrBotPluginView = {
    async getContext() { return ctxState; },
    onContext(cb) { listeners.add(cb); },
    async apiGet(ep) {
      if (ep === "overview") return computeOverview();
      throw new Error("Mock GET unknown endpoint: " + ep);
    },
    async apiPost(ep, body) {
      if (ep === "clear") {
        const count = records.length;
        records = [];
        return { status: "ok", cleared: count, message: "已清空 " + count + " 条失败账本记录" };
      }
      if (ep === "delete") {
        records = records.filter((r) => r.record_id !== body.record_id);
        return { status: "ok", record_id: body.record_id, message: "已删除该条失败记录" };
      }
      if (ep === "mark_notified") {
        for (const r of records) {
          if (r.record_id === body.record_id) {
            r.notified_to_ai = true;
            r.notify_status = "notified";
          }
        }
        return { status: "ok", record_id: body.record_id, message: "已标记为已处理（不再自动播报）" };
      }
      throw new Error("Mock POST unknown endpoint: " + ep);
    },
  };

  window.addEventListener("DOMContentLoaded", () => {
    const darkBtn = document.getElementById("devToggleDark");
    darkBtn.addEventListener("click", () => {
      ctxState = { ...ctxState, isDark: !ctxState.isDark, theme: !ctxState.isDark ? "dark" : "light" };
      darkBtn.textContent = ctxState.isDark ? "切换浅色" : "切换深色";
      listeners.forEach((fn) => fn(ctxState));
    });
    document.querySelectorAll("#devThemeDock .swatch").forEach((sw) => {
      sw.addEventListener("click", () => {
        ctxState = { ...ctxState, themeColors: { primary: sw.dataset.color } };
        listeners.forEach((fn) => fn(ctxState));
      });
    });
  });
})();
</script>
`;

const server = http.createServer((req, res) => {
  const reqUrl = new URL(req.url || "/", `http://127.0.0.1:${PORT}`);
  const rel = reqUrl.pathname === "/" ? "index.html" : reqUrl.pathname.replace(/^\/+/, "");
  const filePath = path.resolve(VIEW_DIR, rel);
  if (!filePath.startsWith(VIEW_DIR)) {
    res.writeHead(403);
    res.end("Forbidden");
    return;
  }
  if (!fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
    res.writeHead(404);
    res.end("Not Found");
    return;
  }

  const ext = path.extname(filePath).toLowerCase();
  res.writeHead(200, { "Content-Type": MIME_TYPES[ext] || "application/octet-stream" });
  if (rel === "index.html") {
    const html = fs.readFileSync(filePath, "utf-8");
    res.end(html.replace("</body>", `${MOCK_BRIDGE_SNIPPET}\n</body>`));
  } else {
    fs.createReadStream(filePath).pipe(res);
  }
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(`[delivery-guard preview] http://127.0.0.1:${PORT}`);
  console.log("提示：此预览服务仅使用本机 Node 提供静态文件与模拟数据，插件运行时不依赖 Node。");
});
