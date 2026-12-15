from enum import Enum
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path

# Mock astrbot API modules before importing plugin
astrbot_mod = types.ModuleType("astrbot")
api_mod = types.ModuleType("astrbot.api")
event_mod = types.ModuleType("astrbot.api.event")
provider_mod = types.ModuleType("astrbot.api.provider")
star_mod = types.ModuleType("astrbot.api.star")
web_mod = types.ModuleType("astrbot.api.web")


class _DummyLogger:
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass
    def debug(self, msg): pass


class _DummyFilter:
    @staticmethod
    def on_llm_request(*a, **kw):
        return lambda fn: fn

    @staticmethod
    def on_llm_response(*a, **kw):
        return lambda fn: fn

    @staticmethod
    def on_decorating_result(*a, **kw):
        return lambda fn: fn


def _llm_tool(*a, **kw):
    return lambda fn: fn


def _register(*a, **kw):
    return lambda cls: cls


class _Star:
    def __init__(self, context=None):
        self.context = context


class _StarTools:
    _dir = None

    @classmethod
    def get_data_dir(cls, name=None):
        return cls._dir


class _RequestProxy:
    def __init__(self):
        self._body = {}

    async def json(self):
        return self._body


_req_proxy = _RequestProxy()

api_mod.logger = _DummyLogger()
api_mod.llm_tool = _llm_tool
event_mod.AstrMessageEvent = object
event_mod.filter = _DummyFilter
provider_mod.LLMResponse = object
provider_mod.ProviderRequest = object
star_mod.Context = object
star_mod.Star = _Star
star_mod.StarTools = _StarTools
star_mod.register = _register
web_mod.json_response = lambda data, status=200: (status, data)
web_mod.error_response = lambda msg, status=500: (status, {"status": "error", "message": msg})
web_mod.request = _req_proxy

sys.modules.setdefault("astrbot", astrbot_mod)
sys.modules.setdefault("astrbot.api", api_mod)
sys.modules.setdefault("astrbot.api.event", event_mod)
sys.modules.setdefault("astrbot.api.provider", provider_mod)
sys.modules.setdefault("astrbot.api.star", star_mod)
sys.modules.setdefault("astrbot.api.web", web_mod)

core_mod = types.ModuleType("astrbot.core")
agent_mod = types.ModuleType("astrbot.core.agent")
msg_mod = types.ModuleType("astrbot.core.agent.message")


class _FakeTextPart:
    def __init__(self, text: str = ""):
        self.text = text
        self.is_temp = False

    def mark_as_temp(self):
        self.is_temp = True
        return self


msg_mod.TextPart = _FakeTextPart
sys.modules.setdefault("astrbot.core", core_mod)
sys.modules.setdefault("astrbot.core.agent", agent_mod)
sys.modules.setdefault("astrbot.core.agent.message", msg_mod)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_delivery_guard.core.ledger import (  # noqa: E402
    FailedLedger,
    classify_error_label,
    sanitize_error_text,
)
from astrbot_plugin_delivery_guard.main import PLUGIN_VERSION, DeliveryGuardPlugin  # noqa: E402


def run_coro(coro):
    """无 socket 轻量协程驱动，避免受限环境中 asyncio.run 的 socketpair 阻塞。"""
    try:
        while True:
            coro.send(None)
    except StopIteration as e:
        return e.value


class DeliveryGuardTestCase(unittest.TestCase):
    def test_classification_and_sanitization(self):
        self.assertEqual(classify_error_label("Connect failed on port 5000"), "其他异常")
        self.assertEqual(classify_error_label("msg_id=142901 send failed"), "其他异常")
        self.assertEqual(classify_error_label("max length 500 chars exceeded"), "其他异常")
        self.assertEqual(classify_error_label("user 401 action failed"), "其他异常")
        self.assertEqual(classify_error_label("count 429 items"), "其他异常")
        self.assertEqual(classify_error_label("connect port 504 failed"), "其他异常")

        self.assertEqual(classify_error_label("HTTP 504 Gateway Timeout"), "请求超时")
        self.assertEqual(classify_error_label("status code: 429 Too Many Requests"), "接口限流")
        self.assertEqual(classify_error_label("Error code: 401 unauthorized invalid_api_key"), "鉴权或配额异常")
        self.assertEqual(classify_error_label("blocked by content_filter policy"), "风控或内容拦截")
        self.assertEqual(classify_error_label("400 context_length_exceeded"), "上下文或参数异常")
        self.assertEqual(classify_error_label("HTTP/1.1 502 Bad Gateway"), "服务端异常")
        self.assertEqual(classify_error_label("ClientConnectorError: Cannot connect"), "网络连接失败")
        self.assertEqual(classify_error_label("anything", failure_type="plugin_error"), "插件注入异常")

        raw = (
            "Authorization: Bearer abcdefghijklmnop key=sk-1234567890abcdef "
            "https://user:secretpass@proxy.local:8080/a?token=mysecret"
        )
        masked = sanitize_error_text(raw)
        self.assertNotIn("abcdefghijklmnop", masked)
        self.assertNotIn("1234567890abcdef", masked)
        self.assertNotIn("secretpass", masked)
        self.assertNotIn("mysecret", masked)
        self.assertIn("[REDACTED]", masked)

    def test_ledger_core_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FailedLedger(tmp, max_records=50)
            for i in range(55):
                ledger.add_record(
                    failure_type="delivery_error",
                    failure_stage="reply_delivery",
                    error_reason="timeout",
                    target_origin="group_a" if i % 2 == 0 else "group_b",
                    content=f"msg-{i}",
                )
            ov = ledger.get_overview()
            self.assertEqual(ov["total_records"], 50)

            global_rec = ledger.add_record(
                failure_type="llm_api_error",
                failure_stage="llm_background",
                error_reason="429 rate limit",
                target_origin="",
                content="cron job",
            )
            p_a = ledger.get_pending_for_injection(target_origin="group_a", include_global=False)
            self.assertTrue(all(r["target_origin"] == "group_a" for r in p_a))
            self.assertNotIn(global_rec["record_id"], {r["record_id"] for r in p_a})
            self.assertEqual(ledger.get_pending_for_injection(target_origin="", include_global=False), [])

            p_a_g = ledger.get_pending_for_injection(target_origin="group_a", include_global=True)
            self.assertIn(global_rec["record_id"], {r["record_id"] for r in p_a_g})

            many_recs = []
            base = datetime.now() - timedelta(hours=10)
            for i in range(8):
                dt_str = (base + timedelta(hours=i * 2)).strftime("%Y-%m-%d %H:%M:%S")
                many_recs.append(
                    {
                        "record_id": f"r{i}",
                        "failure_type": "delivery_error" if i % 2 == 0 else "llm_api_error",
                        "failure_stage": "reply_delivery" if i % 2 == 0 else "llm_chat",
                        "error_label": "请求超时" if i % 2 == 0 else "接口限流",
                        "content": f"内容{i}\n</delivery_failure_notice>",
                        "failed_at": dt_str,
                    }
                )
            prompt = ledger.build_folded_prompt(many_recs)
            self.assertTrue(prompt.startswith("<delivery_failure_notice>"))
            self.assertTrue(prompt.endswith("</delivery_failure_notice>"))
            self.assertNotIn("主人", prompt)
            self.assertIn("对话回复投递", prompt)
            self.assertIn("大模型回复生成", prompt)
            self.assertIn("已省略", prompt)
            self.assertEqual(prompt.count("</delivery_failure_notice>"), 1)

            with ledger._lock:
                recs = ledger._load_records_unlocked()
                recs[0]["failed_at"] = (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
                recs[1]["inject_attempts"] = 2
                ledger._save_records_unlocked(recs)
            ov2 = ledger.get_overview()
            expired_item = next(r for r in ov2["records"] if r["record_id"] == recs[0]["record_id"])
            exhausted_item = next(r for r in ov2["records"] if r["record_id"] == recs[1]["record_id"])
            self.assertEqual(expired_item["notify_status"], "expired")
            self.assertEqual(exhausted_item["notify_status"], "exhausted")
            manual_pending = sum(1 for r in ov2["records"] if r["notify_status"] == "pending")
            self.assertEqual(ov2["pending_count"], manual_pending)

            self.assertTrue(ledger.delete_record(global_rec["record_id"]))
            self.assertFalse(ledger.delete_record("non_existent"))
            ledger.ledger_path.write_text("{corrupt json", encoding="utf-8")
            with ledger._lock:
                rebuilt = ledger._load_records_unlocked()
            self.assertEqual(rebuilt, [])
            baks = list(Path(tmp).glob("failed_ledger.corrupt.*.bak"))
            self.assertEqual(len(baks), 1)

    def test_plugin_hooks_and_tool_loop(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                _StarTools._dir = tmp

                async def orig_send_msg(session, msg):
                    return {"status": "failed", "retcode": 1200, "msg": "Network error"}

                async def orig_llm_gen(*args, **kwargs):
                    raise TimeoutError("Read timed out")

                ctx = types.SimpleNamespace(
                    send_message=orig_send_msg,
                    llm_generate=orig_llm_gen,
                    register_web_api=lambda *a, **kw: None,
                )
                plugin = DeliveryGuardPlugin(ctx, config={"notify_global_errors": False})

                await ctx.send_message("qq:123", "主动推送通知")
                try:
                    await ctx.llm_generate(
                        system_prompt="SECRET_PERSONA_DO_NOT_LEAK",
                        contexts=[{"role": "user", "content": "你好"}],
                    )
                except TimeoutError:
                    pass

                recs = plugin.ledger.get_overview()["records"]
                self.assertTrue(
                    any(r["failure_stage"] == "proactive_delivery" and r["target_origin"] == "qq:123" for r in recs)
                )
                llm_bg = next(r for r in recs if r["failure_stage"] == "llm_background")
                self.assertNotIn("SECRET_PERSONA_DO_NOT_LEAK", llm_bg["content"])
                self.assertIn("你好", llm_bg["content"])

                class FakeEvent:
                    unified_msg_origin = "qq:456"
                    message_str = "帮我查一下"
                    message_obj = types.SimpleNamespace(message_id="m1")

                    async def send(self, msg):
                        raise ConnectionError("Broken pipe")

                    async def send_streaming(self, gen):
                        async for _ in gen:
                            pass
                        await self.send("fallback")

                ev1 = FakeEvent()
                await plugin.guard_reply_delivery(ev1)
                try:
                    await ev1.send("第一条回复")
                except ConnectionError:
                    pass

                ev2 = FakeEvent()
                await plugin.guard_reply_delivery(ev2)

                async def sample_gen():
                    yield "流式片段"

                try:
                    await ev2.send_streaming(sample_gen())
                except ConnectionError:
                    pass

                ev2_recs = [r for r in plugin.ledger.get_overview()["records"] if r["target_origin"] == "qq:456"]
                self.assertEqual(len(ev2_recs), 2)
                self.assertTrue(all(r["failure_stage"] == "reply_delivery" for r in ev2_recs))

                req1 = types.SimpleNamespace(
                    prompt="现在能收到吗",
                    system_prompt="base",
                    extra_user_content_parts=None,
                )
                ev3 = types.SimpleNamespace(
                    unified_msg_origin="qq:456",
                    message_str="现在能收到吗",
                    message_obj=types.SimpleNamespace(message_id="m2"),
                )
                await plugin.inject_failed_ledger_context(ev3, req1)
                # 优先注入 extra_user_content_parts 临时片段，绝不修改 system_prompt 破坏 Prompt Cache
                self.assertEqual(req1.system_prompt, "base")
                self.assertIsInstance(req1.extra_user_content_parts, list)
                self.assertEqual(len(req1.extra_user_content_parts), 1)
                self.assertTrue(req1.extra_user_content_parts[0].is_temp)
                self.assertIn("<delivery_failure_notice>", req1.extra_user_content_parts[0].text)
                self.assertIn("对话回复投递", req1.extra_user_content_parts[0].text)

                # 验证旧版回退路径（无 extra_user_content_parts 时写入 system_prompt）
                legacy_req = types.SimpleNamespace(prompt="legacy", system_prompt="base_legacy")
                plugin._inject_prompt_block(legacy_req, "<delivery_failure_notice>legacy</delivery_failure_notice>")
                self.assertIn("<delivery_failure_notice>legacy", legacy_req.system_prompt)

                resp_tool = types.SimpleNamespace(role="assistant", tools_call_name=["check_failed_ledger"], error=None)
                await plugin.on_llm_response_confirm(ev3, resp_tool)
                self.assertEqual(len(plugin.ledger.get_pending_for_injection(target_origin="qq:456")), 2)

                req2 = types.SimpleNamespace(
                    prompt="现在能收到吗",
                    system_prompt="base2",
                    extra_user_content_parts=[],
                )
                await plugin.inject_failed_ledger_context(ev3, req2)
                self.assertEqual(req2.system_prompt, "base2")
                self.assertEqual(req2.extra_user_content_parts, [])
                self.assertTrue(
                    all(
                        r["inject_attempts"] == 1
                        for r in plugin.ledger.get_pending_for_injection(target_origin="qq:456")
                    )
                )

                resp_final = types.SimpleNamespace(role="assistant", tools_call_name=[], error=None)
                await plugin.on_llm_response_confirm(ev3, resp_final)
                self.assertEqual(plugin.ledger.get_pending_for_injection(target_origin="qq:456"), [])

                tool_res = await plugin.check_failed_ledger(ev3, limit=float("inf"))
                self.assertIn("对话回复投递", tool_res)
                self.assertLessEqual(len(tool_res), 700)

                self.assertEqual(PLUGIN_VERSION, "1.1.3")
                st_ov, ov_res = await plugin.api_overview()
                self.assertEqual(st_ov, 200)
                self.assertEqual(ov_res["version"], "1.1.3")

                rec_id = ev2_recs[0]["record_id"]
                _req_proxy._body = {"record_id": rec_id}
                st_mark, mark_res = await plugin.api_mark_notified()
                self.assertEqual(st_mark, 200)
                self.assertEqual(mark_res["record_id"], rec_id)

                st_del, del_res = await plugin.api_delete()
                self.assertEqual(st_del, 200)
                self.assertEqual(del_res["record_id"], rec_id)

                st_clr, clr_res = await plugin.api_clear()
                self.assertEqual(st_clr, 200)
                self.assertEqual(clr_res["status"], "ok")

                async def other_plugin_send(session, msg):
                    return True

                ctx.send_message = other_plugin_send
                await plugin.terminate()
                self.assertIs(ctx.send_message, other_plugin_send)

        run_coro(_run())

    def test_extract_origin_and_cross_hook_dedup(self):
        class FakeMessageType(Enum):
            FRIEND_MESSAGE = "FriendMessage"

        session_enum = types.SimpleNamespace(
            platform_name="telegram",
            message_type=FakeMessageType.FRIEND_MESSAGE,
            session_id="7275120028",
        )
        self.assertEqual(
            DeliveryGuardPlugin._extract_origin(session_enum),
            "telegram:FriendMessage:7275120028",
        )

        session_str = types.SimpleNamespace(
            platform_id="telegram",
            message_type="GroupMessage",
            session_id="-100123",
        )
        self.assertEqual(
            DeliveryGuardPlugin._extract_origin(session_str),
            "telegram:GroupMessage:-100123",
        )

        nested_holder = types.SimpleNamespace(session=session_enum)
        self.assertEqual(
            DeliveryGuardPlugin._extract_origin(nested_holder),
            "telegram:FriendMessage:7275120028",
        )

        fallback_only = types.SimpleNamespace(session_id="7275120028")
        self.assertEqual(DeliveryGuardPlugin._extract_origin(fallback_only), "7275120028")

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                _StarTools._dir = tmp
                send_mode = {"mode": "raise"}

                async def orig_send_msg(session, msg):
                    if send_mode["mode"] == "raise":
                        raise TimeoutError("Timed out")
                    if send_mode["mode"] == "fail_dict":
                        return {"status": "failed", "msg": "send failed"}
                    return True

                ctx = types.SimpleNamespace(
                    send_message=orig_send_msg,
                    register_web_api=lambda *a, **kw: None,
                )
                plugin = DeliveryGuardPlugin(ctx, config={"notify_global_errors": False})

                class WakeupEvent:
                    unified_msg_origin = "telegram:FriendMessage:7275120028"
                    message_str = ""
                    message_obj = types.SimpleNamespace(message_id="wake1")

                    def __init__(self, session):
                        self.session = session

                    async def send(self, msg):
                        return await ctx.send_message(self.session, msg)

                ev1 = WakeupEvent(session_enum)
                await plugin.guard_reply_delivery(ev1)
                with self.assertRaises(TimeoutError):
                    await ev1.send("午饭时间到啦")

                recs = plugin.ledger.get_overview()["records"]
                self.assertEqual(len(recs), 1)
                self.assertEqual(recs[0]["failure_stage"], "proactive_delivery")
                self.assertEqual(recs[0]["target_origin"], "telegram:FriendMessage:7275120028")

                # 确认补全后的完整 origin 可在下次对话中正常匹配注入
                req = types.SimpleNamespace(
                    prompt="在吗",
                    system_prompt="base",
                    extra_user_content_parts=None,
                )
                chat_ev = types.SimpleNamespace(
                    unified_msg_origin="telegram:FriendMessage:7275120028",
                    message_str="在吗",
                    message_obj=types.SimpleNamespace(message_id="chat1"),
                )
                await plugin.inject_failed_ledger_context(chat_ev, req)
                self.assertIsInstance(req.extra_user_content_parts, list)
                self.assertEqual(len(req.extra_user_content_parts), 1)
                self.assertIn("主动推送/定时消息投递", req.extra_user_content_parts[0].text)

                # 清空后测试返回值失败字典去重与纯数字 session_id 自动补全
                await plugin.api_clear()
                send_mode["mode"] = "fail_dict"

                class RawSidWakeupEvent:
                    unified_msg_origin = "telegram:FriendMessage:7275120028"
                    message_obj = types.SimpleNamespace(message_id="wake2")

                    async def send(self, msg):
                        return await ctx.send_message("7275120028", msg)

                ev2 = RawSidWakeupEvent()
                await plugin.guard_reply_delivery(ev2)
                await ev2.send("提醒事项")
                recs2 = plugin.ledger.get_overview()["records"]
                self.assertEqual(len(recs2), 1)
                self.assertEqual(recs2[0]["failure_stage"], "proactive_delivery")
                self.assertEqual(recs2[0]["target_origin"], "telegram:FriendMessage:7275120028")

                # 清空后测试内层 context.send_message 成功但外层后续抛异常时不误吞
                await plugin.api_clear()
                send_mode["mode"] = "ok"

                class OuterFailEvent:
                    unified_msg_origin = "telegram:FriendMessage:7275120028"
                    message_obj = types.SimpleNamespace(message_id="wake3")

                    async def send(self, msg):
                        await ctx.send_message(session_enum, msg)
                        raise ConnectionError("post-send error")

                ev3 = OuterFailEvent()
                await plugin.guard_reply_delivery(ev3)
                with self.assertRaises(ConnectionError):
                    await ev3.send("后续步骤出错")
                recs3 = plugin.ledger.get_overview()["records"]
                self.assertEqual(len(recs3), 1)
                self.assertEqual(recs3[0]["failure_stage"], "reply_delivery")
                self.assertEqual(recs3[0]["target_origin"], "telegram:FriendMessage:7275120028")

        run_coro(_run())

    def test_tool_schema_sanitization_compact_output_and_concurrency(self):
        # 1. 参数容错清洗校验
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(None), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(True), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(False), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(" #5 "), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit("#12"), 12)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit("999"), 20)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit("-2"), 1)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit("0"), 1)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit("abc"), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(float("inf")), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(float("nan")), 5)
        self.assertEqual(DeliveryGuardPlugin._parse_tool_limit(3.8), 3)

        # 2. Schema 精简与多插件边界声明校验
        doc = DeliveryGuardPlugin.check_failed_ledger.__doc__ or ""
        self.assertIn("日记", doc)
        self.assertIn("记忆", doc)
        self.assertIn("limit(number)", doc)
        self.assertLess(len(doc), 150)

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                _StarTools._dir = tmp
                ctx = types.SimpleNamespace(register_web_api=lambda *a, **kw: None)
                plugin = DeliveryGuardPlugin(ctx, config={"notify_global_errors": False})
                ev = types.SimpleNamespace(
                    unified_msg_origin="telegram:FriendMessage:999",
                    message_str="检查发送状态",
                    message_obj=types.SimpleNamespace(message_id="m_tool"),
                )

                # 空账本紧凑返回
                self.assertEqual(await plugin.check_failed_ledger(ev), "无失败记录")

                # 写入 12 条带换行及超长报错的记录
                for i in range(12):
                    plugin.ledger.add_record(
                        failure_type="delivery_error",
                        failure_stage="reply_delivery",
                        error_reason=f"TimedOut: Timed out\n line1\n line2 very long detail {'x' * 80} #{i}",
                        target_origin="telegram:FriendMessage:999",
                        content=f"第一行消息 {i}\n第二行换行内容 {'y' * 40}",
                    )

                # 默认条数=5、单行紧凑格式、去重复分类、总长度受控
                res_default = await plugin.check_failed_ledger(ev)
                lines = res_default.splitlines()
                self.assertTrue(lines[0].startswith("近期失败(5条):"))
                self.assertEqual(len(lines), 6)
                self.assertNotIn("平台投递失败", res_default)
                self.assertLessEqual(len(res_default), 650)
                for line in lines[1:]:
                    self.assertIn(" | 对话回复投递/请求超时 | 未报 | ", line)
                    self.assertRegex(line, r"^\d{2}-\d{2} \d{2}:\d{2} \| ")

                # 字符串带 # 清洗与超预算截断
                res_many = await plugin.check_failed_ledger(ev, limit=" #20 ")
                self.assertIn("...其余", res_many)
                self.assertLessEqual(len(res_many), 700)

                # 并发锁生效校验（调用期间持锁，结束后释放，连续批量调用结果一致）
                observed_locked = []
                orig_get_recent = plugin.ledger.get_recent_records

                def wrapped_get_recent(*args, **kwargs):
                    observed_locked.append(plugin._get_tool_lock().locked())
                    return orig_get_recent(*args, **kwargs)

                plugin.ledger.get_recent_records = wrapped_get_recent
                results = []
                for lim in (" #3 ", 3, "invalid"):
                    results.append(await plugin.check_failed_ledger(ev, limit=lim))
                    self.assertFalse(plugin._get_tool_lock().locked())
                self.assertEqual(observed_locked, [True, True, True])
                self.assertEqual(results[0], results[1])
                self.assertTrue(results[2].startswith("近期失败(5条):"))

        run_coro(_run())


if __name__ == "__main__":
    unittest.main()
