from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import math
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import error_response, json_response

try:
    from astrbot.api.web import request as web_request
except ImportError:  # pragma: no cover - 兼容低版本或精简环境
    web_request = None  # type: ignore[assignment]

try:  # AstrBot 4.24+ 支持临时用户片段注入，避免修改 system_prompt 破坏 Prompt Cache
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover - 旧版本自动回退到 system_prompt
    TextPart = None  # type: ignore[assignment]

from .core.ledger import (
    FAILURE_STAGE_NAMES,
    FailedLedger,
    _truncate_text,
    resolve_failure_stage,
)

PLUGIN_NAME = "astrbot_plugin_delivery_guard"
_FALLBACK_VERSION = "1.1.3"
_MAX_CACHE_ENTRIES = 200
_TOOL_DEFAULT_LIMIT = 5
_TOOL_MAX_LIMIT = 20
_TOOL_OUTPUT_CHAR_LIMIT = 650
_TOOL_CONTENT_MAX_LEN = 28
_TOOL_REASON_MAX_LEN = 48
_ACTIVE_DELIVERY_SCOPE: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "_delivery_guard_active_scope", default=None
)


def _load_plugin_version() -> str:
    """从同目录 metadata.yaml 读取版本号，避免多处硬编码漂移。"""
    meta_path = Path(__file__).resolve().parent / "metadata.yaml"
    try:
        text = meta_path.read_text(encoding="utf-8")
        m = re.search(r"^\s*version\s*:\s*['\"]?([^'\"\r\n#]+)", text, re.MULTILINE)
        if m:
            ver = m.group(1).strip()
            if ver:
                return ver
    except Exception:
        pass
    return _FALLBACK_VERSION


PLUGIN_VERSION = _load_plugin_version()


@register(
    PLUGIN_NAME,
    "夜玄",
    "发送失败记账与感知管家：纯失败记账、区分故障环节与中文归因、回复/主动双路径监听、多会话隔离与单次防刷屏提示词注入",
    PLUGIN_VERSION,
    "https://github.com/731342224/astrbot_plugin_delivery_guard",
)
class DeliveryGuardPlugin(Star):
    """AstrBot 极简失败记账与 AI 感知插件主入口"""

    def __init__(self, context: Context, config: Optional[Dict[str, Any]] = None):
        super().__init__(context)
        self.plugin_config = config or {}

        data_dir = self._resolve_data_dir()
        self.ledger = FailedLedger(data_dir=data_dir)

        retention_days = self._get_retention_days()
        pruned = self.ledger.prune_expired(retention_days=retention_days)
        if pruned > 0:
            logger.info(f"[{PLUGIN_NAME}] 启动清理过期失败记录 {pruned} 条（保留 {retention_days} 天）")

        # 有界有序容器：防止多并发下 .clear() 误删在途请求
        self._pending_confirm: OrderedDict[str, List[str]] = OrderedDict()
        self._recent_prompts: OrderedDict[str, str] = OrderedDict()
        self._tool_lock: Optional[asyncio.Lock] = None

        # 保存原始方法与自身包装器引用，用于卸载时安全还原
        self._unloaded = False
        self._orig_send_message = None
        self._wrapped_send_message = None
        self._orig_llm_generate = None
        self._wrapped_llm_generate = None

        self._install_context_hooks()
        self._register_web_apis()

        logger.info(
            f"[{PLUGIN_NAME}] v{PLUGIN_VERSION} 发送失败记账与感知管家已加载，账本路径: {self.ledger.ledger_path}"
        )

    def _resolve_data_dir(self) -> Path:
        try:
            raw_dir = StarTools.get_data_dir(PLUGIN_NAME)
            if raw_dir:
                return Path(raw_dir)
        except TypeError:
            try:
                raw_dir = StarTools.get_data_dir()
                if raw_dir:
                    return Path(raw_dir)
            except Exception:
                pass
        except Exception:
            pass

        plugin_dir = Path(__file__).resolve().parent
        if plugin_dir.parent.name == "plugins":
            return plugin_dir.parent.parent / "plugin_data" / PLUGIN_NAME
        return Path("data") / "plugin_data" / PLUGIN_NAME

    def _get_retention_days(self) -> int:
        try:
            return max(1, int(self.plugin_config.get("ledger_retention_days", 14)))
        except (TypeError, ValueError):
            return 14

    def _parse_bool_config(self, key: str, default: bool) -> bool:
        val = self.plugin_config.get(key, default)
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(val)

    def _is_auto_notify_enabled(self) -> bool:
        return self._parse_bool_config("auto_notify_ai_on_next_turn", True)

    def _is_notify_global_enabled(self) -> bool:
        return self._parse_bool_config("notify_global_errors", False)

    @staticmethod
    def _extract_origin(obj: Any, _depth: int = 0) -> str:
        if obj is None:
            return ""
        if isinstance(obj, str):
            return obj.strip()

        umo = getattr(obj, "unified_msg_origin", None)
        if umo:
            return str(umo).strip()

        sid = getattr(obj, "session_id", None)
        msg_type = getattr(obj, "message_type", None)
        platform = (
            getattr(obj, "platform_name", None)
            or getattr(obj, "platform_id", None)
            or getattr(obj, "platform", None)
        )
        if platform and msg_type is not None and sid:
            msg_type_val = getattr(msg_type, "value", msg_type)
            if msg_type_val:
                return f"{str(platform).strip()}:{str(msg_type_val).strip()}:{str(sid).strip()}"

        if _depth < 1:
            nested = getattr(obj, "session", None)
            if nested is not None and nested is not obj:
                nested_origin = DeliveryGuardPlugin._extract_origin(nested, _depth=_depth + 1)
                if nested_origin:
                    return nested_origin

        for attr in ("origin", "session_id"):
            val = getattr(obj, attr, None)
            if val:
                return str(val).strip()
        return ""

    @staticmethod
    def _is_exc_recorded(exc: BaseException, local_seen: Optional[set[int]] = None) -> bool:
        if getattr(exc, "_dg_delivery_recorded", False):
            return True
        return local_seen is not None and id(exc) in local_seen

    @staticmethod
    def _mark_exc_recorded(exc: BaseException, local_seen: Optional[set[int]] = None) -> None:
        if local_seen is not None:
            local_seen.add(id(exc))
        try:
            setattr(exc, "_dg_delivery_recorded", True)
        except (AttributeError, TypeError):
            pass

    @staticmethod
    def _extract_message_text(message: Any) -> str:
        """安全提取 MessageChain / 消息段列表 / 纯文本中的可读内容摘要。"""
        if message is None:
            return ""
        if isinstance(message, str):
            return message.strip()

        get_plain = getattr(message, "get_plain_text", None)
        if callable(get_plain):
            try:
                plain = str(get_plain() or "").strip()
                if plain:
                    return plain
            except Exception:
                pass

        chain = getattr(message, "chain", None)
        if chain is None and isinstance(message, (list, tuple)):
            chain = message

        if isinstance(chain, (list, tuple)):
            parts: List[str] = []
            for seg in chain:
                if isinstance(seg, str):
                    parts.append(seg)
                    continue
                seg_text = getattr(seg, "text", None)
                if seg_text:
                    parts.append(str(seg_text))
                else:
                    seg_type = type(seg).__name__
                    if seg_type not in ("Plain", "str"):
                        parts.append(f"[{seg_type}]")
            joined = " ".join(p.strip() for p in parts if p and str(p).strip()).strip()
            if joined:
                return joined

        return str(message).strip()

    @staticmethod
    def _build_turn_key(event: Any) -> str:
        origin = DeliveryGuardPlugin._extract_origin(event)
        msg_obj = getattr(event, "message_obj", None)
        msg_id = getattr(msg_obj, "message_id", None) if msg_obj is not None else None
        if origin and msg_id:
            return f"{origin}::{msg_id}"
        if origin:
            return f"{origin}::event::{id(event)}"
        return f"event::{id(event)}"

    @staticmethod
    def _bounded_set(store: OrderedDict[str, Any], key: str, value: Any) -> None:
        if key in store:
            store.move_to_end(key)
        store[key] = value
        while len(store) > _MAX_CACHE_ENTRIES:
            store.popitem(last=False)

    def _remember_prompt(self, origin: str, summary: str) -> None:
        key = origin or "global"
        self._bounded_set(self._recent_prompts, key, summary)

    @staticmethod
    def _detect_delivery_failure_result(result: Any) -> str:
        """检查平台发送接口的返回值是否显式表示失败；正常或无明确失败则放行返回空串。"""
        if result is False:
            return "平台发送接口返回 False（消息未能投递）"
        if isinstance(result, dict):
            status = str(result.get("status") or "").strip().lower()
            retcode = result.get("retcode")
            has_nonzero_retcode = isinstance(retcode, (int, float)) and not isinstance(retcode, bool) and retcode != 0
            if status in ("failed", "error", "fail") or has_nonzero_retcode or result.get("ok") is False:
                msg = (
                    result.get("message")
                    or result.get("msg")
                    or result.get("wording")
                    or result.get("error")
                    or f"status={status or 'unknown'}, retcode={retcode}"
                )
                return f"平台投递返回失败结果: {msg}"
        return ""

    # =========================================================================
    # 1. 底层异常捕获包装器（主动发送 + 对话回复 + 后台 LLM 调用）
    # =========================================================================

    def _install_context_hooks(self) -> None:
        """包装 context.send_message 与 context.llm_generate 以捕获底层失败。"""
        if hasattr(self.context, "send_message") and callable(self.context.send_message):
            current_send = self.context.send_message
            if not getattr(current_send, "_delivery_guard_wrapped", False):
                self._orig_send_message = current_send

                @functools.wraps(current_send)
                async def guarded_send_message(session: Any, message_chain: Any, *args: Any, **kwargs: Any):
                    if self._unloaded:
                        return await current_send(session, message_chain, *args, **kwargs)
                    try:
                        result = await current_send(session, message_chain, *args, **kwargs)
                        fail_reason = self._detect_delivery_failure_result(result)
                        if fail_reason:
                            self._record_delivery_failure(
                                session=session,
                                message_chain=message_chain,
                                reason=fail_reason,
                                failure_stage="proactive_delivery",
                            )
                            active_scope = _ACTIVE_DELIVERY_SCOPE.get()
                            if active_scope is not None:
                                active_scope["recorded"] = True
                        return result
                    except Exception as exc:
                        if not self._is_exc_recorded(exc):
                            self._record_delivery_failure(
                                session=session,
                                message_chain=message_chain,
                                reason=f"{type(exc).__name__}: {exc}",
                                exc=exc,
                                failure_stage="proactive_delivery",
                            )
                            self._mark_exc_recorded(exc)
                            active_scope = _ACTIVE_DELIVERY_SCOPE.get()
                            if active_scope is not None:
                                active_scope["recorded"] = True
                        raise

                guarded_send_message._delivery_guard_wrapped = True  # type: ignore[attr-defined]
                self._wrapped_send_message = guarded_send_message
                self.context.send_message = guarded_send_message  # type: ignore[method-assign]

        if hasattr(self.context, "llm_generate") and callable(self.context.llm_generate):
            current_llm = self.context.llm_generate
            if not getattr(current_llm, "_delivery_guard_wrapped", False):
                self._orig_llm_generate = current_llm

                @functools.wraps(current_llm)
                async def guarded_llm_generate(*args: Any, **kwargs: Any):
                    if self._unloaded:
                        return await current_llm(*args, **kwargs)
                    prompt_preview = self._extract_llm_generate_preview(args, kwargs)
                    origin = self._extract_llm_generate_origin(kwargs)
                    try:
                        resp = await current_llm(*args, **kwargs)
                        if resp is not None:
                            err_text = self._detect_llm_error_text(resp)
                            if err_text:
                                self._safe_record_llm_error(
                                    reason=err_text,
                                    origin=origin,
                                    content=prompt_preview,
                                    failure_stage="llm_background",
                                )
                        return resp
                    except Exception as exc:
                        self._safe_record_llm_error(
                            reason=f"{type(exc).__name__}: {exc}",
                            origin=origin,
                            content=prompt_preview,
                            exc=exc,
                            failure_stage="llm_background",
                        )
                        raise

                guarded_llm_generate._delivery_guard_wrapped = True  # type: ignore[attr-defined]
                self._wrapped_llm_generate = guarded_llm_generate
                self.context.llm_generate = guarded_llm_generate  # type: ignore[method-assign]

    @filter.on_decorating_result()
    async def guard_reply_delivery(self, event: AstrMessageEvent):
        """在进入平台回复发送前，为当前 event.send / event.send_streaming 挂载失败监听。"""
        if self._unloaded or event is None:
            return
        try:
            self._wrap_event_send_methods(event)
        except Exception as exc:
            logger.debug(f"[{PLUGIN_NAME}] 挂载回复投递监听时忽略异常: {exc}")

    def _wrap_event_send_methods(self, event: Any) -> None:
        recorded_excs: set[int] = getattr(event, "_dg_recorded_excs", None)
        if recorded_excs is None:
            recorded_excs = set()
            setattr(event, "_dg_recorded_excs", recorded_excs)

        orig_send = getattr(event, "send", None)
        if callable(orig_send) and not getattr(orig_send, "_delivery_guard_wrapped", False):

            @functools.wraps(orig_send)
            async def guarded_event_send(message: Any, *args: Any, **kwargs: Any):
                if self._unloaded:
                    return await orig_send(message, *args, **kwargs)
                parent_scope = _ACTIVE_DELIVERY_SCOPE.get()
                if parent_scope is None:
                    scope: Dict[str, Any] = {"recorded": False, "event_origin": self._extract_origin(event)}
                    token = _ACTIVE_DELIVERY_SCOPE.set(scope)
                else:
                    scope = parent_scope
                    token = None
                try:
                    result = await orig_send(message, *args, **kwargs)
                    fail_reason = self._detect_delivery_failure_result(result)
                    if fail_reason and not scope["recorded"]:
                        self._record_delivery_failure(
                            session=event,
                            message_chain=message,
                            reason=fail_reason,
                            failure_stage="reply_delivery",
                        )
                        scope["recorded"] = True
                    return result
                except Exception as exc:
                    if not scope["recorded"] and not self._is_exc_recorded(exc, recorded_excs):
                        self._mark_exc_recorded(exc, recorded_excs)
                        self._record_delivery_failure(
                            session=event,
                            message_chain=message,
                            reason=f"{type(exc).__name__}: {exc}",
                            exc=exc,
                            failure_stage="reply_delivery",
                        )
                        scope["recorded"] = True
                    raise
                finally:
                    if token is not None:
                        _ACTIVE_DELIVERY_SCOPE.reset(token)

            guarded_event_send._delivery_guard_wrapped = True  # type: ignore[attr-defined]
            event.send = guarded_event_send

        orig_stream = getattr(event, "send_streaming", None)
        if callable(orig_stream) and not getattr(orig_stream, "_delivery_guard_wrapped", False):

            @functools.wraps(orig_stream)
            async def guarded_event_send_streaming(generator: Any, *args: Any, **kwargs: Any):
                if self._unloaded:
                    return await orig_stream(generator, *args, **kwargs)

                collected: List[str] = []
                total_len = 0

                if hasattr(generator, "__aiter__"):

                    async def tee_generator():
                        nonlocal total_len
                        async for chunk in generator:
                            if total_len < 200:
                                piece = self._extract_message_text(chunk)
                                if piece:
                                    collected.append(piece[: 200 - total_len])
                                    total_len += len(piece)
                            yield chunk

                    wrapped_gen: Any = tee_generator()
                else:
                    wrapped_gen = generator

                parent_scope = _ACTIVE_DELIVERY_SCOPE.get()
                if parent_scope is None:
                    scope: Dict[str, Any] = {"recorded": False, "event_origin": self._extract_origin(event)}
                    token = _ACTIVE_DELIVERY_SCOPE.set(scope)
                else:
                    scope = parent_scope
                    token = None
                try:
                    result = await orig_stream(wrapped_gen, *args, **kwargs)
                    fail_reason = self._detect_delivery_failure_result(result)
                    if fail_reason and not scope["recorded"]:
                        preview = " ".join(collected).strip() or self._extract_event_reply_preview(event)
                        self._record_delivery_failure(
                            session=event,
                            message_chain=preview,
                            reason=fail_reason,
                            failure_stage="reply_delivery",
                        )
                        scope["recorded"] = True
                    return result
                except Exception as exc:
                    if not scope["recorded"] and not self._is_exc_recorded(exc, recorded_excs):
                        self._mark_exc_recorded(exc, recorded_excs)
                        preview = " ".join(collected).strip() or self._extract_event_reply_preview(event)
                        self._record_delivery_failure(
                            session=event,
                            message_chain=preview,
                            reason=f"{type(exc).__name__}: {exc}",
                            exc=exc,
                            failure_stage="reply_delivery",
                        )
                        scope["recorded"] = True
                    raise
                finally:
                    if token is not None:
                        _ACTIVE_DELIVERY_SCOPE.reset(token)

            guarded_event_send_streaming._delivery_guard_wrapped = True  # type: ignore[attr-defined]
            event.send_streaming = guarded_event_send_streaming

    @staticmethod
    def _extract_event_reply_preview(event: Any) -> str:
        get_result = getattr(event, "get_result", None)
        if callable(get_result):
            try:
                res = get_result()
                if res is not None:
                    txt = DeliveryGuardPlugin._extract_message_text(res)
                    if txt:
                        return txt
            except Exception:
                pass
        return "（流式对话回复）"

    def _record_delivery_failure(
        self,
        session: Any,
        message_chain: Any,
        reason: str,
        exc: Optional[BaseException] = None,
        failure_stage: str = "proactive_delivery",
    ) -> None:
        try:
            origin = self._extract_origin(session)
            active_scope = _ACTIVE_DELIVERY_SCOPE.get()
            if active_scope is not None:
                event_origin = str(active_scope.get("event_origin") or "").strip()
                if event_origin and (
                    not origin or (":" not in origin and event_origin.endswith(f":{origin}"))
                ):
                    origin = event_origin
            content = self._extract_message_text(message_chain)
            rec = self.ledger.add_record(
                failure_type="delivery_error",
                failure_stage=failure_stage,
                error_reason=reason,
                target_origin=origin,
                content=content,
                exc=exc,
            )
            stage_cn = FAILURE_STAGE_NAMES.get(rec["failure_stage"], rec["failure_stage"])
            logger.warning(
                f"[{PLUGIN_NAME}] 记录投递失败 [{stage_cn} / {rec['error_label']}] "
                f"origin={origin or 'unknown'}: {rec['error_reason']}"
            )
        except Exception as inner_err:
            logger.error(f"[{PLUGIN_NAME}] 写入平台投递失败账本时出错: {inner_err}")

    def _safe_record_llm_error(
        self,
        reason: str,
        origin: str = "",
        content: str = "",
        exc: Optional[BaseException] = None,
        failure_stage: str = "llm_chat",
    ) -> None:
        try:
            rec = self.ledger.add_record(
                failure_type="llm_api_error",
                failure_stage=failure_stage,
                error_reason=reason,
                target_origin=origin,
                content=content or "（定时提醒或主动生成任务）",
                exc=exc,
            )
            stage_cn = FAILURE_STAGE_NAMES.get(rec["failure_stage"], rec["failure_stage"])
            logger.warning(
                f"[{PLUGIN_NAME}] 记录大模型调用失败 [{stage_cn} / {rec['error_label']}] "
                f"origin={origin or 'global'}: {rec['error_reason']}"
            )
        except Exception as inner_err:
            logger.error(f"[{PLUGIN_NAME}] 写入大模型失败账本时出错: {inner_err}")

    @staticmethod
    def _extract_llm_generate_origin(kwargs: dict) -> str:
        for key in ("unified_msg_origin", "session_id", "origin", "session"):
            val = kwargs.get(key)
            origin = DeliveryGuardPlugin._extract_origin(val)
            if origin:
                return origin
        return ""

    @staticmethod
    def _extract_llm_generate_preview(args: tuple, kwargs: dict) -> str:
        # 绝不读取 system_prompt，避免泄露系统设定或人设指令
        if kwargs.get("prompt"):
            return str(kwargs["prompt"]).strip()[:200]
        contexts = kwargs.get("contexts")
        if isinstance(contexts, list) and contexts:
            for item in reversed(contexts):
                if isinstance(item, dict) and str(item.get("role") or "").lower() == "user":
                    txt = str(item.get("content") or "").strip()
                    if txt:
                        return txt[:200]
        for arg in args:
            if isinstance(arg, str) and arg.strip():
                return arg.strip()[:200]
        return "后台主动生成 / 定时任务"

    @staticmethod
    def _detect_llm_error_text(resp: Any) -> str:
        if resp is None:
            return ""
        role = str(getattr(resp, "role", "") or "").lower()
        err_attr = getattr(resp, "error", None)
        if err_attr:
            return str(err_attr)
        if role == "err":
            comp = getattr(resp, "completion_text", None) or getattr(resp, "raw_completion", None)
            return str(comp or "大模型响应状态为 err")
        return ""

    @staticmethod
    def _is_tool_call_response(resp: Any) -> bool:
        """判断大模型响应是否只是触发函数工具调用的中间轮次（尚未产生最终答复）。"""
        if resp is None:
            return False
        tools_call_name = getattr(resp, "tools_call_name", None)
        if isinstance(tools_call_name, (list, tuple, set)) and len(tools_call_name) > 0:
            return True
        role = str(getattr(resp, "role", "") or "").lower()
        return role == "tool"

    @staticmethod
    def _inject_prompt_block(req: Any, injected_block: str) -> None:
        """优先通过 extra_user_content_parts 临时片段注入（不破坏 Prompt Cache），旧版回退至 system_prompt。"""
        if TextPart is not None and hasattr(req, "extra_user_content_parts"):
            if req.extra_user_content_parts is None:
                req.extra_user_content_parts = []
            part = TextPart(text=injected_block)
            mark_fn = getattr(part, "mark_as_temp", None)
            if callable(mark_fn):
                marked = mark_fn()
                if marked is not None:
                    part = marked
            req.extra_user_content_parts.append(part)
            return
        req.system_prompt = (req.system_prompt or "") + f"\n\n{injected_block}"

    # =========================================================================
    # 2. 单次防刷屏折叠注入 + Tool Loop 确认锁 + 插件自身异常兜底
    # =========================================================================

    @filter.on_llm_request()
    async def inject_failed_ledger_context(self, event: AstrMessageEvent, req: ProviderRequest):
        """在向大模型发起请求前注入 24 小时内未告知的失败记录；全量异常自保绝不阻断对话。"""
        origin = ""
        try:
            self.ledger.maybe_prune_daily(retention_days=self._get_retention_days())

            origin = self._extract_origin(event)
            user_prompt = (
                getattr(req, "prompt", None)
                or self._extract_message_text(getattr(event, "message_str", None))
                or "对话请求"
            )
            self._remember_prompt(origin, str(user_prompt).strip()[:200])

            if not self._is_auto_notify_enabled():
                return

            turn_key = self._build_turn_key(event)
            # 同一对话轮次的 Tool Loop 后续请求不重复注入与递增计数
            if turn_key in self._pending_confirm:
                return

            pending = self.ledger.get_pending_for_injection(
                target_origin=origin,
                window_hours=24,
                max_attempts=2,
                include_global=self._is_notify_global_enabled(),
            )
            if not pending:
                return

            record_ids = [r["record_id"] for r in pending if r.get("record_id")]
            self.ledger.increment_inject_attempts(record_ids)

            injected_block = self.ledger.build_folded_prompt(pending)
            if not injected_block:
                return

            self._inject_prompt_block(req, injected_block)
            self._bounded_set(self._pending_confirm, turn_key, record_ids)
        except Exception as exc:
            # 插件自身异常兜底：保持原记录 notified_to_ai=False，追加 plugin_error，绝不抛异常阻断对话
            logger.error(f"[{PLUGIN_NAME}] 注入失败账本上下文时发生内部异常（已自动放行对话）: {exc}")
            try:
                self.ledger.add_record(
                    failure_type="plugin_error",
                    failure_stage="plugin_inject",
                    error_reason=f"{type(exc).__name__}: {exc}",
                    target_origin=origin,
                    content="执行失败账本上下文注入时发生异常",
                    error_label="插件注入异常",
                    exc=exc,
                )
            except Exception as record_err:
                logger.error(f"[{PLUGIN_NAME}] 记录 plugin_error 亦失败: {record_err}")

    @filter.on_llm_response()
    async def on_llm_response_confirm(self, event: AstrMessageEvent, resp: LLMResponse):
        """当本轮最终回复成功生成后将已注入记录置为 notified_to_ai=True；Tool Loop 中间轮次暂不确认；出错记入 llm_api_error。"""
        try:
            origin = self._extract_origin(event)
            turn_key = self._build_turn_key(event)
            err_text = self._detect_llm_error_text(resp)

            if err_text:
                # 本轮模型调用出错：移除待确认键（不把旧记录标记为已告知），并补充记录本次 llm_api_error
                self._pending_confirm.pop(turn_key, None)
                prompt_summary = self._recent_prompts.get(origin or "global", "用户对话请求")
                self._safe_record_llm_error(
                    reason=err_text,
                    origin=origin,
                    content=prompt_summary,
                    failure_stage="llm_chat",
                )
                return

            # 若本轮只是工具调用（Tool Loop 中间步骤），保留确认映射等待最终文本回复
            if self._is_tool_call_response(resp):
                return

            pending_ids = self._pending_confirm.pop(turn_key, [])
            if pending_ids:
                self.ledger.mark_notified(pending_ids)
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 处理 on_llm_response 确认回调异常: {exc}")

    # =========================================================================
    # 3. AI 主动翻查账本工具 (@llm_tool)
    # =========================================================================

    def _get_tool_lock(self) -> asyncio.Lock:
        if self._tool_lock is None:
            self._tool_lock = asyncio.Lock()
        return self._tool_lock

    @staticmethod
    def _parse_tool_limit(
        raw_limit: Any,
        default: int = _TOOL_DEFAULT_LIMIT,
        max_limit: int = _TOOL_MAX_LIMIT,
    ) -> int:
        if raw_limit is None or isinstance(raw_limit, bool):
            return default
        val: Any = raw_limit
        if isinstance(val, str):
            val = val.strip().lstrip("#").strip("\"' \t\r\n")
            if not val:
                return default
        try:
            num = float(val)
            if math.isfinite(num):
                return max(1, min(max_limit, int(num)))
        except (TypeError, ValueError):
            pass
        return default

    @staticmethod
    def _compact_one_line(text: Any, max_len: int) -> str:
        collapsed = re.sub(r"\s+", " ", str(text or "")).strip()
        if not collapsed:
            return "无"
        return _truncate_text(collapsed, max_len)

    @staticmethod
    def _format_short_time(failed_at: Any) -> str:
        s = str(failed_at or "").strip()
        if len(s) >= 16 and s[4] == "-" and s[7] == "-":
            return s[5:16]
        return s[:16] or "--:--"

    @llm_tool(name="check_failed_ledger")
    async def check_failed_ledger(self, event: AstrMessageEvent, limit: int = _TOOL_DEFAULT_LIMIT) -> str:
        """查当前会话近期消息发送失败或LLM报错记录。仅在核实漏发、超时、未收到回复时调用；不用于查日记、记忆、相册或普通聊天记录。

        Args:
            limit(number): 返回条数，默认5，最大20。
        """
        try:
            parsed_limit = self._parse_tool_limit(limit)
            origin = self._extract_origin(event)
            async with self._get_tool_lock():
                records = self.ledger.get_recent_records(
                    limit=parsed_limit,
                    target_origin=origin,
                    include_global=self._is_notify_global_enabled(),
                )
            if not records:
                return "无失败记录"

            header = f"近期失败({len(records)}条):"
            chunks: List[str] = [header]
            total_len = len(header)

            for idx, rec in enumerate(records, start=1):
                ftype = str(rec.get("failure_type") or "")
                stage = resolve_failure_stage(str(rec.get("failure_stage") or ""), ftype)
                stage_cn = FAILURE_STAGE_NAMES.get(stage, stage)
                label = str(rec.get("error_label") or "其他异常").strip()
                notify_state = "已报" if rec.get("notified_to_ai") else "未报"
                time_str = self._format_short_time(rec.get("failed_at"))
                short_content = self._compact_one_line(rec.get("content"), _TOOL_CONTENT_MAX_LEN)
                short_reason = self._compact_one_line(rec.get("error_reason"), _TOOL_REASON_MAX_LEN)
                entry = f"{time_str} | {stage_cn}/{label} | {notify_state} | {short_content} | {short_reason}"
                if total_len + len(entry) + 1 > _TOOL_OUTPUT_CHAR_LIMIT and len(chunks) > 1:
                    chunks.append(f"...其余 {len(records) - idx + 1} 条略")
                    break
                chunks.append(entry)
                total_len += len(entry) + 1

            return "\n".join(chunks)
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] check_failed_ledger 工具执行异常: {exc}")
            return f"查账异常: {type(exc).__name__}"

    # =========================================================================
    # 4. WebUI 侧边栏 API 路由
    # =========================================================================

    def _register_web_apis(self) -> None:
        if not hasattr(self.context, "register_web_api"):
            logger.warning(f"[{PLUGIN_NAME}] 当前 AstrBot 版本不支持 context.register_web_api()。")
            return

        routes = [
            (f"/{PLUGIN_NAME}/overview", self.api_overview, ["GET"], "获取失败账本统计概览与明细列表"),
            (f"/{PLUGIN_NAME}/clear", self.api_clear, ["POST"], "一键清空历史失败账本记录"),
            (f"/{PLUGIN_NAME}/delete", self.api_delete, ["POST"], "按 record_id 删除单条失败账本记录"),
            (f"/{PLUGIN_NAME}/mark_notified", self.api_mark_notified, ["POST"], "按 record_id 标记为已告知/不再播报"),
        ]
        for path, handler, methods, desc in routes:
            try:
                self.context.register_web_api(path, handler, methods, desc)
            except Exception as exc:
                logger.error(f"[{PLUGIN_NAME}] 注册 Web API 路由失败 ({path}): {exc}")

    @staticmethod
    async def _read_json_body() -> Dict[str, Any]:
        if web_request is None:
            return {}
        try:
            json_fn = getattr(web_request, "json", None)
            if callable(json_fn):
                res = json_fn()
                if hasattr(res, "__await__"):
                    res = await res
                if isinstance(res, dict):
                    return res
            get_json_fn = getattr(web_request, "get_json", None)
            if callable(get_json_fn):
                res = get_json_fn()
                if hasattr(res, "__await__"):
                    res = await res
                if isinstance(res, dict):
                    return res
            raw = getattr(web_request, "data", None)
            if isinstance(raw, (bytes, str)) and raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
        except Exception:
            pass
        return {}

    async def api_overview(self):
        """GET /astrbot_plugin_delivery_guard/overview"""
        try:
            retention_days = self._get_retention_days()
            overview = self.ledger.get_overview(retention_days=retention_days)
            overview["auto_notify_ai_on_next_turn"] = self._is_auto_notify_enabled()
            overview["notify_global_errors"] = self._is_notify_global_enabled()
            overview["version"] = PLUGIN_VERSION
            return json_response({"status": "ok", **overview})
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] api_overview error: {exc}")
            return error_response(str(exc), status=500)

    async def api_clear(self):
        """POST /astrbot_plugin_delivery_guard/clear"""
        try:
            cleared_count = self.ledger.clear_all()
            self._pending_confirm.clear()
            return json_response(
                {
                    "status": "ok",
                    "cleared": cleared_count,
                    "message": f"已清空 {cleared_count} 条失败账本记录",
                }
            )
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] api_clear error: {exc}")
            return error_response(str(exc), status=500)

    async def api_delete(self):
        """POST /astrbot_plugin_delivery_guard/delete"""
        try:
            body = await self._read_json_body()
            record_id = str(body.get("record_id") or "").strip()
            if not record_id:
                return error_response("缺少有效的 record_id", status=400)
            deleted = self.ledger.delete_record(record_id)
            if not deleted:
                return error_response(f"未找到记录: {record_id}", status=404)
            return json_response({"status": "ok", "record_id": record_id, "message": "已删除该条失败记录"})
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] api_delete error: {exc}")
            return error_response(str(exc), status=500)

    async def api_mark_notified(self):
        """POST /astrbot_plugin_delivery_guard/mark_notified"""
        try:
            body = await self._read_json_body()
            record_id = str(body.get("record_id") or "").strip()
            if not record_id:
                return error_response("缺少有效的 record_id", status=400)
            updated = self.ledger.mark_notified([record_id])
            return json_response(
                {
                    "status": "ok",
                    "record_id": record_id,
                    "updated": updated,
                    "message": "已标记为已处理（不再自动播报）" if updated else "该记录已是已处理状态",
                }
            )
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] api_mark_notified error: {exc}")
            return error_response(str(exc), status=500)

    async def terminate(self):
        """插件卸载或重载时仅当当前引用仍是自身包装器时才恢复，避免误伤其他插件。"""
        self._unloaded = True
        try:
            if (
                self._orig_send_message is not None
                and self._wrapped_send_message is not None
                and getattr(self.context, "send_message", None) is self._wrapped_send_message
            ):
                self.context.send_message = self._orig_send_message  # type: ignore[method-assign]
            if (
                self._orig_llm_generate is not None
                and self._wrapped_llm_generate is not None
                and getattr(self.context, "llm_generate", None) is self._wrapped_llm_generate
            ):
                self.context.llm_generate = self._orig_llm_generate  # type: ignore[method-assign]
        except Exception as exc:
            logger.debug(f"[{PLUGIN_NAME}] terminate 恢复底层钩子时出现非致命异常: {exc}")
