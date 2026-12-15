# 📑 更新日志 (Changelog)

本项目遵循语义化版本规范，记录 `astrbot_plugin_delivery_guard`（发送失败记账与感知管家）每一次迭代的功能新增与问题修复。

---

## [v1.1.3] - 2026-12-15
### ✨ 面向 DeepSeek-V4.1-Flash-1214 工具层精简与精度优化
- **压缩工具 Schema 与明确跨插件边界**：
  - 精简 `check_failed_ledger` 描述并明确划清与日记、长期记忆、相册及普通聊天记录的职责边界，避免多插件共存场景下的误调用；保持 `limit(number)` 扁平基础参数并调整为默认 `5` 条、最大 `20` 条。
- **大幅压缩工具返回值（Tool Result）**：
  - 去除冗余头尾客套与重复的 `平台投递失败` 字段，空结果统一返回 `无失败记录`；单条记录改为 `MM-DD HH:MM | 故障环节/错误标签 | 已报/未报 | 内容摘要 | 错误摘要` 紧凑单行格式，压平内部换行并收敛输出字符上限至 `650` 字。
- **参数强容错清洗与并发安全**：
  - 新增 `_parse_tool_limit()` 自动清洗 `#`、引号、空白及异常类型/越界数值，非法值平稳回退默认 `5`；新增惰性 `asyncio.Lock` 保护并发查账调用，防止同轮多次并行调用竞态，且保持前缀缓存与原有钩子零副作用。

---

## [v1.1.2] - 2026-12-08
### 🐛 修复
- **修复唤醒/定时事件投递异常被重复记账的问题**：
  - 引入基于 `contextvars` 的单次投递作用域与异常去重标记，避免 `event.send` / `event.send_streaming` 内部委托调用 `context.send_message` 抛出同一异常或返回失败结果时，在 `主动推送/定时消息投递` 与 `对话回复投递` 两个环节各记一次账。
- **修复 `MessageSession` 对象 `origin` 被截断为纯数字 ID 的问题**：
  - 优化 `_extract_origin()` 解析逻辑，优先识别 `unified_msg_origin` 或由 `platform_name`/`platform_id`/`platform`、`message_type`、`session_id` 拼接完整 UMO（如 `telegram:FriendMessage:7275120028`），并在活动投递作用域内自动补全缺失的平台前缀，消除无法匹配当前会话的“孤儿记录”。

### ✨ 改进
- **新增插件图标 `logo.png`**：添加 256×256 插件图标以适配 AstrBot WebUI 与插件市场展示。
- **完善 Git 仓库规范文件**：补充 `.gitignore` 与 MIT `LICENSE`，更新打包校验脚本与相关文档。

---

## [v1.1.1] - 2026-12-02
### 🐛 修复
- **修复 AstrBot v4.30+ 下 `metadata.yaml` 校验失败导致中文名与侧边栏标题回退的问题**：
  - 将 `views` 配置项中的非法字段 `desc` 修正为 `ViewSpec` 规范字段 `description`，并显式声明 `target: plugin_page`，避免 Pydantic 触发 `extra_forbidden` 回退默认元数据。
  - 在打包脚本 `scripts/pack.mjs` 中补充对 `views` 元数据字段的自动校验。

---

## [v1.1.0] - 2026-12-01
### ✨ 新增与核心改进
- **补齐普通对话回复的投递失败监听**：
  - 通过 `@filter.on_decorating_result()` 包装当前 `event.send` / `event.send_streaming`，覆盖普通对话回复发往平台时的超时、断连或失败字典返回（与 `context.send_message` 主动推送去重区分）。
- **明确区分 5 类故障环节**：
  - 账本记录与提示词注入新增 `failure_stage`（`对话回复投递`、`主动推送/定时消息投递`、`大模型回复生成`、`后台主动生成任务`、`插件自身注入`），让 AI 能准确说清失败发生在哪个环节。
- **多会话隐私隔离、零缓存破坏临时注入与防上下文污染**：
  - 优先通过 `extra_user_content_parts` + `TextPart(...).mark_as_temp()` 进行当轮临时片段无感注入，不改写 `system_prompt`、不破坏 Prompt Cache（兼容旧版 AstrBot `< 4.24` 自动回退）。
  - 新增配置项 `notify_global_errors`（默认 `false`），默认禁止将无归属全局异常广播到其他私聊或群聊，且禁止从 `system_prompt` 提取失败摘要。
  - `build_folded_prompt` 改用 `<delivery_failure_notice>` 边界标签、中性称呼（“对方/用户”）、带日期时间格式（`MM-DD HH:MM`），并限制最多 5 组与总字符上限；`check_failed_ledger` 返回对正文与报错做二次截断并限制总输出在 2500 字以内。
- **Tool Loop 确认锁与错误分类准确性修复**：
  - `on_llm_response` 识别 `tools_call_name` / `role == "tool"` 中间轮次，延迟至最终答复生成后再标记 `notified_to_ai = True`，同轮 Tool Loop 不重复注入。
  - HTTP 状态码（`400/401/403/429/500/502/503/504`）改用正则词边界/语境匹配，消除端口号或消息 ID 误判；新增 `鉴权或配额异常`、`风控或内容拦截`、`上下文或参数异常` 分类，并落盘前自动脱敏密钥与凭据。
- **性能、稳定性与 WebUI 控制面板升级**：
  - `FailedLedger` 增加内存缓存、最大 1000 条限制、跨天惰性清理、`fsync` 落盘及损坏文件时间戳备份；`terminate()` 安全还原钩子不误伤其他插件。
  - 控制面板全面升级为现代化仪表盘布局（同步 AstrBot 亮/暗双主题与动态主色）：新增可点击 KPI 卡片与三类占比条、近 14 日异常趋势柱状图、原因条形分布与故障环节快筛、会话筛选与排序、搜索关键词高亮、单条标记已处理/删除、原始报错一键复制以及 JSON 导出预览弹窗。
  - 新增零依赖本机 Node 开发工具链（`npm run preview` / `check` / `pack` 与 `node --test` 前端测试），仅作用于本地开发与构建，发行包自动剔除所有开发文件，保证插件运行时零 Node 依赖。

---

## [v1.0.2] - 2026-11-21
### 🐛 修复
- **修复 `@llm_tool` 参数类型校验失败问题**：
  - 将 `check_failed_ledger` 文档字符串中的 `limit(integer)` 修正为 AstrBot 支持的 `limit(number)`，并在方法内兼容 `float` / 字符串到整数的安全转换，解决加载插件时报错 `LLM 函数工具 ... 不支持的参数类型: integer`。

---

## [v1.0.1] - 2026-11-21
### 🐛 修复
- **修复 Linux/Docker 环境上传 ZIP 插件报错问题**：
  - 修复此前使用 Windows `Compress-Archive` 打包导致压缩包内路径分隔符为反斜杠（`\`）的问题，导致 Linux 版 AstrBot 在校验插件压缩包时无法识别 `astrbot_plugin_delivery_guard/metadata.yaml` 而抛出 `ValueError: 压缩包不是合法的 AstrBot 插件：未找到 metadata.yaml 或 metadata.yml`。
  - 现改用标准 POSIX 正斜杠（`/`）生成跨平台规范 ZIP 压缩包。

---

## [v1.0.0] - 2026-11-21
### ✨ 首次发布
- **纯失败记账核心引擎 (`core/ledger.py`)**：
  - 正常消息发送零写入、零干预；仅在出错时原子写入 `data/plugin_data/astrbot_plugin_delivery_guard/failed_ledger.json`。
  - 支持将底层异常自动归类为规范中文标签：`请求超时`、`网络连接失败`、`接口限流`、`服务端异常`、`插件注入异常`、`其他异常`。
  - 具备 JSON 损坏自愈能力：读取异常时自动备份损坏文件至 `failed_ledger.json.bak` 并重建空账本继续运行。
- **三类底层异常全覆盖 (`main.py`)**：
  - 包装 `context.send_message` 捕获平台投递失败（`delivery_error`），不进行任何后台自动重发。
  - 通过 `@filter.on_llm_response()` 与 `context.llm_generate` 捕获大模型 API 调用/超时/限流报错（`llm_api_error`）。
  - 在 `@filter.on_llm_request()` 外层包裹全量异常自保 `try...except`，注入出错时记录 `plugin_error` 并无条件放行正常对话。
- **单次防刷屏折叠注入与 AI 主动查账**：
  - 严格采用 `notified_to_ai` 单次注入锁 + 24 小时窗口 + `inject_attempts < 2` 上限 + 连续同类错误自动折叠，且仅当本轮大模型请求成功返回后才将 `notified_to_ai` 置为 `True`。
  - 新增 `@llm_tool(name="check_failed_ledger")` 工具，支持 AI 根据主人追问主动翻查历史失败记录。
- **WebUI 侧边栏可视化账本 (`views/delivery-ledger/`)**：
  - 自动挂载 AstrBot 侧边栏页面，展示今日/保留期内各原因统计、三类故障分布、明细搜索筛选及一键清空账本功能，适配亮/暗双主题。
