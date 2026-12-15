# 🛡️ 发送失败记账与感知管家 (`astrbot_plugin_delivery_guard`)

> 适用框架：AstrBot `>=4.16,<5`  
> 当前版本：`v1.1.3`

## 核心设计哲学

**【只记失败、不后台重发、区分环节、让 AI 心里有数且不污染上下文】**

- **正常发送零写入**：平台回执正常时直接放行，零磁盘写入、零 Token 消耗。
- **回复 / 主动双路径监听与故障环节识别**：
  - 同时监听普通对话回复（`event.send` / `event.send_streaming`）、主动推送（`context.send_message`）、对话大模型调用（`on_llm_response`）以及后台主动生成（`context.llm_generate`）。
  - 精准标注 5 类故障环节：`对话回复投递`、`主动推送/定时消息投递`、`大模型回复生成`、`后台主动生成任务`、`插件自身注入`。
- **纯 Python 底层记账、敏感信息脱敏与中文归因**：
  - 落盘至 `data/plugin_data/astrbot_plugin_delivery_guard/failed_ledger.json`，落盘前自动打码密钥与凭据。
  - 自动归类为规范中文标签：`请求超时`、`网络连接失败`、`接口限流`、`鉴权或配额异常`、`风控或内容拦截`、`上下文或参数异常`、`服务端异常`、`插件注入异常`、`其他异常`。
- **多会话隔离 + 零缓存破坏临时注入**：
  - 严格按会话 `origin` 隔离播报（默认不向其他会话广播无归属全局异常）；优先通过 `extra_user_content_parts` + `TextPart(...).mark_as_temp()` 临时片段无感注入，**不修改 `system_prompt`、不破坏 Prompt Cache**（AstrBot `< 4.24` 自动回退 `system_prompt`）。
  - 支持 Tool Loop 延迟确认、`24 小时窗口 + notified_to_ai + inject_attempts < 2 + 同环节连续折叠 + 长度封顶 + 安全边界标签`。
- **可视化控制面板（零运行时依赖）**：
  - 侧边栏 WebUI 提供可点击 KPI 卡片、保留期内三类占比条、近 14 日异常趋势柱状图、原因条形分布、故障环节快筛、多维组合过滤、搜索关键词高亮、单条标记/删除以及 JSON 导出，并自动同步 AstrBot 亮/暗主题与主色。

## 目录结构

```text
astrbot_plugin_delivery_guard/
├── metadata.yaml
├── logo.png
├── LICENSE
├── .gitignore
├── _conf_schema.json
├── CHANGELOG.md
├── README.md
├── main.py
├── core/
│   ├── __init__.py
│   └── ledger.py
├── views/
│   └── delivery-ledger/
│       ├── index.html
│       ├── style.css
│       ├── helpers.js
│       └── app.js
├── scripts/               # 仅本地开发、预览与打包使用（不打入发行 ZIP）
├── tests/                 # 本地 Python 与 Node 单元测试（不打入发行 ZIP）
└── package.json           # 本地 npm scripts 入口（无 node_modules 依赖，不打入发行 ZIP）
```

## 插件配置项

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `auto_notify_ai_on_next_turn` | `bool` | `true` | 下次对话自动播报 24 小时内未告知的失败记录 |
| `ledger_retention_days` | `int` | `14` | 本地失败账本保留天数，插件启动及跨天时自动清理过期记录 |
| `notify_global_errors` | `bool` | `false` | 是否允许向任意会话播报无归属的全局后台异常（多用户/群聊建议保持关闭防串话） |

## AI 工具

- `check_failed_ledger(limit: number = 5)`：当用户主动询问刚才是否出错、为什么没发出来或是否漏发消息时，AI 可翻查当前会话最近失败账本记录（默认 5 条、上限 20 条，输出为紧凑单行摘要，支持参数容错清洗与 `asyncio.Lock` 并发安全访问，不与其他记忆/日记/相册插件混淆）。

## 本机开发、预览与打包（仅开发工具，非插件运行依赖）

本插件运行时完全基于纯 Python 与原生浏览器静态页面（`views/delivery-ledger/`），**不依赖 Node.js**；`package.json` 中的脚本仅使用 Node 内置模块在本机辅助开发：

```bash
# 1. 启动带 Mock 数据与主题调色板的本地控制面板预览 (http://127.0.0.1:4174)
npm run preview

# 2. 仅运行全量 Python + Node 单元测试与语法检查
npm run check

# 3. 执行全部检查并打包纯净的跨平台插件 ZIP（自动排除 scripts/tests/package.json/__pycache__）
npm run pack
```
