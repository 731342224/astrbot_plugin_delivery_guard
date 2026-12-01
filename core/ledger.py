from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from astrbot.api import logger

FAILURE_TYPES = ("delivery_error", "llm_api_error", "plugin_error")

FAILURE_TYPE_NAMES: Dict[str, str] = {
    "delivery_error": "平台投递失败",
    "llm_api_error": "大模型 API 失败",
    "plugin_error": "插件自身注入异常",
}

FAILURE_STAGES = (
    "reply_delivery",
    "proactive_delivery",
    "llm_chat",
    "llm_background",
    "plugin_inject",
)

FAILURE_STAGE_NAMES: Dict[str, str] = {
    "reply_delivery": "对话回复投递",
    "proactive_delivery": "主动推送/定时消息投递",
    "llm_chat": "大模型回复生成",
    "llm_background": "后台主动生成任务",
    "plugin_inject": "插件自身注入",
}

_DEFAULT_STAGE_BY_TYPE: Dict[str, str] = {
    "delivery_error": "proactive_delivery",
    "llm_api_error": "llm_chat",
    "plugin_error": "plugin_inject",
}

ERROR_LABELS = (
    "请求超时",
    "网络连接失败",
    "接口限流",
    "服务端异常",
    "鉴权或配额异常",
    "风控或内容拦截",
    "上下文或参数异常",
    "插件注入异常",
    "其他异常",
)

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# HTTP 状态码带上下文或独立词边界匹配，避免把端口号/消息 ID/字符数误判为状态码
_STATUS_CTX = r"(?:http(?:/[0-9.]+)?|status(?:\s+code)?|code|error|err)"
_RE_STATUS_TIMEOUT = re.compile(
    rf"(?:\b{_STATUS_CTX}\s*[:=#]?\s*504\b|\b504\s*(?:gateway|timeout|error)\b)",
    re.IGNORECASE,
)
_RE_STATUS_429 = re.compile(
    rf"(?:\b{_STATUS_CTX}\s*[:=#]?\s*429\b|\b429\s*(?:too many|rate|limit|error)\b)",
    re.IGNORECASE,
)
_RE_STATUS_AUTH = re.compile(
    rf"(?:\b{_STATUS_CTX}\s*[:=#]?\s*(?:401|403)\b|\b(?:401|403)\s*(?:unauthorized|forbidden|error)\b)",
    re.IGNORECASE,
)
_RE_STATUS_BAD_REQ = re.compile(
    rf"(?:\b{_STATUS_CTX}\s*[:=#]?\s*400\b|\b400\s*(?:bad request|invalid|error)\b)",
    re.IGNORECASE,
)
_RE_STATUS_SERVER = re.compile(
    rf"(?:\b{_STATUS_CTX}\s*[:=#]?\s*(?:500|502|503)\b|\b(?:500|502|503)\s*(?:internal|bad|service|server|error)\b)",
    re.IGNORECASE,
)

# 常见密钥与凭据正则脱敏
_RE_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]{8,}", re.IGNORECASE)
_RE_API_KEY_PREFIX = re.compile(
    r"\b((?:sk|pk|rk|api|ak|xoxb|xoxp|ghp|gho)-[A-Za-z0-9_\-]{6,})\b",
    re.IGNORECASE,
)
_RE_QUERY_SECRET = re.compile(
    r"([?&](?:api_key|apikey|token|access_token|secret|key|password|pwd)=)([^&\s]+)",
    re.IGNORECASE,
)
_RE_PROXY_CRED = re.compile(r"(https?://[^:/\s]+:)([^@/\s]+)(@)", re.IGNORECASE)


def sanitize_error_text(text: Any) -> str:
    """脱敏报错或内容文本中的 API Key、Bearer Token 与代理凭据。"""
    raw = str(text or "")
    if not raw:
        return ""
    masked = _RE_BEARER.sub(r"\1[REDACTED]", raw)
    masked = _RE_API_KEY_PREFIX.sub(lambda m: f"{m.group(1)[:6]}***[REDACTED]", masked)
    masked = _RE_QUERY_SECRET.sub(r"\1[REDACTED]", masked)
    masked = _RE_PROXY_CRED.sub(r"\1[REDACTED]\3", masked)
    return masked


def resolve_failure_stage(failure_stage: str = "", failure_type: str = "") -> str:
    """规范化故障环节标识；缺失时依据 failure_type 回退默认环节。"""
    stage = str(failure_stage or "").strip()
    if stage in FAILURE_STAGES:
        return stage
    ftype = str(failure_type or "delivery_error").strip()
    return _DEFAULT_STAGE_BY_TYPE.get(ftype, "proactive_delivery")


def classify_error_label(
    error_reason: str = "",
    failure_type: str = "",
    exc: Optional[BaseException] = None,
) -> str:
    """将底层异常对象或报错文本归类为规范的中文失败原因标签。"""
    if failure_type == "plugin_error":
        return "插件注入异常"

    exc_names: List[str] = []
    cur: Optional[BaseException] = exc
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        exc_names.append(type(cur).__name__.lower())
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)

    combined = f"{' '.join(exc_names)} {error_reason}".lower()

    # 1. 请求超时（含 504 / gateway timeout）
    timeout_tokens = (
        "timeouterror",
        "readtimeout",
        "connecttimeout",
        "writetimeout",
        "pooltimeout",
        "asyncio.timeouterror",
        "gateway timeout",
        "timed out",
        "timeout",
        "超时",
    )
    if any(tok in combined for tok in timeout_tokens) or _RE_STATUS_TIMEOUT.search(combined):
        return "请求超时"

    # 2. 接口限流 (HTTP 429)
    ratelimit_tokens = (
        "rate limit",
        "ratelimit",
        "rate_limit",
        "too many requests",
        "throttl",
        "限流",
        "频率限制",
        "请求过于频繁",
    )
    if any(tok in combined for tok in ratelimit_tokens) or _RE_STATUS_429.search(combined):
        return "接口限流"

    # 3. 鉴权或配额异常 (401 / 403 / 余额 / 密钥)
    auth_tokens = (
        "unauthorized",
        "forbidden",
        "invalid_api_key",
        "invalid api key",
        "authentication",
        "insufficient_quota",
        "quota exceeded",
        "insufficient balance",
        "billing",
        "余额不足",
        "密钥无效",
        "鉴权",
        "未授权",
        "无权限",
    )
    if any(tok in combined for tok in auth_tokens) or _RE_STATUS_AUTH.search(combined):
        return "鉴权或配额异常"

    # 4. 风控或内容拦截
    moderation_tokens = (
        "content_filter",
        "content_management_policy",
        "safety",
        "moderation",
        "prohibited_content",
        "sensitive",
        "blocked",
        "risk control",
        "风控",
        "敏感词",
        "禁言",
        "审核",
        "违规",
        "被拦截",
        "内容安全",
    )
    if any(tok in combined for tok in moderation_tokens):
        return "风控或内容拦截"

    # 5. 上下文或参数异常
    param_tokens = (
        "context_length_exceeded",
        "maximum context length",
        "token limit",
        "too many tokens",
        "invalid_request_error",
        "bad request",
        "上下文超长",
        "消息过长",
        "参数错误",
    )
    if any(tok in combined for tok in param_tokens) or _RE_STATUS_BAD_REQ.search(combined):
        return "上下文或参数异常"

    # 6. 服务端异常 (HTTP 500/502/503)
    server_tokens = (
        "bad gateway",
        "service unavailable",
        "internal server error",
        "server error",
        "overloaded",
        "服务端异常",
    )
    if any(tok in combined for tok in server_tokens) or _RE_STATUS_SERVER.search(combined):
        return "服务端异常"

    # 7. 网络连接失败
    network_tokens = (
        "clientconnectorerror",
        "connectionerror",
        "clientoserror",
        "sslerror",
        "brokenpipeerror",
        "connectionreseterror",
        "remotedisconnected",
        "gaierror",
        "connection",
        "ssl",
        "tls",
        "network",
        "dns",
        "cannot connect",
        "eof occurred",
        "name or service not known",
        "unreachable",
        "断连",
        "断流",
        "连接失败",
    )
    if any(tok in combined for tok in network_tokens):
        return "网络连接失败"

    return "其他异常"


def _parse_failed_at(value: str) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip()
    try:
        return datetime.strptime(text, TIME_FORMAT)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _truncate_text(text: Any, max_len: int) -> str:
    raw = str(text or "").strip()
    if len(raw) <= max_len:
        return raw
    return raw[: max(1, max_len - 3)].rstrip() + "..."


def _compute_notify_status(
    rec: Dict[str, Any],
    now: datetime,
    window_hours: int = 24,
    max_attempts: int = 2,
) -> str:
    if rec.get("notified_to_ai", False):
        return "notified"
    if int(rec.get("inject_attempts", 0)) >= max_attempts:
        return "exhausted"
    dt = _parse_failed_at(str(rec.get("failed_at") or ""))
    cutoff = now - timedelta(hours=max(1, int(window_hours)))
    if dt is None or dt < cutoff:
        return "expired"
    return "pending"


class FailedLedger:
    """仅记录异常的失败账本管理器（线程安全 + 内存缓存 + 原子落盘 + 损坏自愈备份）。"""

    def __init__(self, data_dir: Path | str, max_records: int = 1000):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.data_dir / "failed_ledger.json"
        self.backup_path = self.data_dir / "failed_ledger.json.bak"
        self.max_records = max(50, int(max_records))
        self._lock = threading.RLock()
        self._cache: Optional[List[Dict[str, Any]]] = None
        self._cache_stat: Optional[Tuple[int, int]] = None
        self._last_prune_date: str = ""

    def _get_file_stat_unlocked(self) -> Optional[Tuple[int, int]]:
        try:
            st = self.ledger_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _backup_corrupted_file_unlocked(self) -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_target = self.data_dir / f"failed_ledger.corrupt.{stamp}.bak"
        try:
            if self.ledger_path.exists():
                os.replace(self.ledger_path, backup_target)
        except Exception as e:
            logger.warning(f"[astrbot_plugin_delivery_guard] 备份损坏账本失败: {e}")
        return backup_target

    def _save_records_unlocked(self, records: List[Dict[str, Any]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.data_dir / "failed_ledger.json.tmp"
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, self.ledger_path)
        self._cache = copy.deepcopy(records)
        self._cache_stat = self._get_file_stat_unlocked()

    def _normalize_record(self, raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        failure_type = str(raw.get("failure_type") or "delivery_error").strip()
        if failure_type not in FAILURE_TYPES:
            failure_type = "delivery_error"

        failure_stage = resolve_failure_stage(
            failure_stage=str(raw.get("failure_stage") or ""),
            failure_type=failure_type,
        )

        error_reason = sanitize_error_text(str(raw.get("error_reason") or "").strip())
        error_label = str(raw.get("error_label") or "").strip()
        if error_label not in ERROR_LABELS:
            error_label = classify_error_label(error_reason=error_reason, failure_type=failure_type)

        failed_at = str(raw.get("failed_at") or "").strip()
        if _parse_failed_at(failed_at) is None:
            failed_at = datetime.now().strftime(TIME_FORMAT)

        try:
            inject_attempts = max(0, int(raw.get("inject_attempts", 0)))
        except (TypeError, ValueError):
            inject_attempts = 0

        return {
            "record_id": str(
                raw.get("record_id") or f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
            ),
            "failure_type": failure_type,
            "failure_stage": failure_stage,
            "error_label": error_label,
            "error_reason": error_reason,
            "target_origin": str(raw.get("target_origin") or "").strip(),
            "content": sanitize_error_text(str(raw.get("content") or "").strip()),
            "failed_at": failed_at,
            "notified_to_ai": bool(raw.get("notified_to_ai", False)),
            "inject_attempts": inject_attempts,
        }

    def _load_records_unlocked(self) -> List[Dict[str, Any]]:
        current_stat = self._get_file_stat_unlocked()
        if current_stat is None:
            self._cache = []
            self._cache_stat = None
            return []

        if self._cache is not None and self._cache_stat == current_stat:
            return copy.deepcopy(self._cache)

        try:
            raw_text = self.ledger_path.read_text(encoding="utf-8")
            if not raw_text.strip():
                self._cache = []
                self._cache_stat = current_stat
                return []
            data = json.loads(raw_text)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
            backup_target = self._backup_corrupted_file_unlocked()
            logger.warning(
                f"[astrbot_plugin_delivery_guard] 检测到 failed_ledger.json 损坏 ({e})，已备份至 {backup_target.name} 并重建空账本。"
            )
            self._save_records_unlocked([])
            return []

        if isinstance(data, dict) and isinstance(data.get("records"), list):
            data = data["records"]

        if not isinstance(data, list):
            backup_target = self._backup_corrupted_file_unlocked()
            logger.warning(
                f"[astrbot_plugin_delivery_guard] failed_ledger.json 根结构非列表，已备份至 {backup_target.name} 并重建空账本。"
            )
            self._save_records_unlocked([])
            return []

        records: List[Dict[str, Any]] = []
        for item in data:
            normalized = self._normalize_record(item)
            if normalized is not None:
                records.append(normalized)

        self._cache = copy.deepcopy(records)
        self._cache_stat = current_stat
        return records

    def add_record(
        self,
        failure_type: str,
        error_reason: str,
        target_origin: str = "",
        content: str = "",
        error_label: Optional[str] = None,
        exc: Optional[BaseException] = None,
        failure_stage: str = "",
    ) -> Dict[str, Any]:
        """写入一条新的失败记录（仅在失败时调用）。"""
        ftype = failure_type if failure_type in FAILURE_TYPES else "delivery_error"
        fstage = resolve_failure_stage(failure_stage=failure_stage, failure_type=ftype)
        raw_reason = error_reason or (repr(exc) if exc else "未知异常")
        reason_str = _truncate_text(sanitize_error_text(raw_reason), 2000)
        label = (
            error_label
            if error_label in ERROR_LABELS
            else classify_error_label(error_reason=reason_str, failure_type=ftype, exc=exc)
        )
        now = datetime.now()
        safe_content = _truncate_text(sanitize_error_text(content or "（无正文内容）"), 500)
        record = {
            "record_id": f"{now.strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}",
            "failure_type": ftype,
            "failure_stage": fstage,
            "error_label": label,
            "error_reason": reason_str,
            "target_origin": str(target_origin or "").strip(),
            "content": safe_content,
            "failed_at": now.strftime(TIME_FORMAT),
            "notified_to_ai": False,
            "inject_attempts": 0,
        }

        with self._lock:
            records = self._load_records_unlocked()
            records.append(record)
            if len(records) > self.max_records:
                records = records[-self.max_records :]
            self._save_records_unlocked(records)
        return record

    def prune_expired(self, retention_days: int = 14) -> int:
        """清理超过本地保留天数的过期历史记录，返回清理条数。"""
        days = max(1, int(retention_days))
        cutoff = datetime.now() - timedelta(days=days)

        with self._lock:
            self._last_prune_date = datetime.now().strftime("%Y-%m-%d")
            records = self._load_records_unlocked()
            if not records:
                return 0
            kept: List[Dict[str, Any]] = []
            removed = 0
            for rec in records:
                dt = _parse_failed_at(rec.get("failed_at", ""))
                if dt is not None and dt < cutoff:
                    removed += 1
                else:
                    kept.append(rec)
            if removed > 0:
                self._save_records_unlocked(kept)
            return removed

    def maybe_prune_daily(self, retention_days: int = 14) -> int:
        """跨天时惰性触发一次过期清理，避免长期运行不重启导致账本堆积。"""
        today_str = datetime.now().strftime("%Y-%m-%d")
        if self._last_prune_date == today_str:
            return 0
        return self.prune_expired(retention_days=retention_days)

    @staticmethod
    def _origin_matches(rec_origin: str, origin: str, include_global: bool) -> bool:
        if origin:
            if rec_origin == origin:
                return True
            if include_global and rec_origin in ("", "unknown", "global"):
                return True
            return False
        # 未识别出当前会话 origin 时，仅在明确允许全局播报时返回全局记录，防止泄露其他会话
        return bool(include_global and rec_origin in ("", "unknown", "global"))

    def get_pending_for_injection(
        self,
        target_origin: str = "",
        window_hours: int = 24,
        max_attempts: int = 2,
        include_global: bool = False,
    ) -> List[Dict[str, Any]]:
        """筛选同时满足 24 小时窗口、notified_to_ai=False、inject_attempts < 2 且归属匹配的记录。"""
        cutoff = datetime.now() - timedelta(hours=max(1, int(window_hours)))
        origin = str(target_origin or "").strip()

        with self._lock:
            records = self._load_records_unlocked()

        matched: List[Dict[str, Any]] = []
        for rec in records:
            if rec.get("notified_to_ai", False):
                continue
            if int(rec.get("inject_attempts", 0)) >= max_attempts:
                continue
            dt = _parse_failed_at(rec.get("failed_at", ""))
            if dt is None or dt < cutoff:
                continue
            rec_origin = str(rec.get("target_origin") or "").strip()
            if not self._origin_matches(rec_origin, origin, include_global=include_global):
                continue
            matched.append(rec)

        matched.sort(key=lambda r: r.get("failed_at", ""))
        return matched

    def increment_inject_attempts(self, record_ids: Iterable[str]) -> None:
        id_set = {str(rid) for rid in record_ids if rid}
        if not id_set:
            return
        with self._lock:
            records = self._load_records_unlocked()
            changed = False
            for rec in records:
                if rec.get("record_id") in id_set:
                    rec["inject_attempts"] = int(rec.get("inject_attempts", 0)) + 1
                    changed = True
            if changed:
                self._save_records_unlocked(records)

    def mark_notified(self, record_ids: Iterable[str]) -> int:
        """仅当本轮成功完成或人工确认时调用，将对应记录置为 notified_to_ai=True。"""
        id_set = {str(rid) for rid in record_ids if rid}
        if not id_set:
            return 0
        with self._lock:
            records = self._load_records_unlocked()
            updated = 0
            for rec in records:
                if rec.get("record_id") in id_set and not rec.get("notified_to_ai", False):
                    rec["notified_to_ai"] = True
                    updated += 1
            if updated > 0:
                self._save_records_unlocked(records)
            return updated

    def delete_record(self, record_id: str) -> bool:
        """按 record_id 删除单条失败记录。"""
        rid = str(record_id or "").strip()
        if not rid:
            return False
        with self._lock:
            records = self._load_records_unlocked()
            kept = [r for r in records if r.get("record_id") != rid]
            if len(kept) == len(records):
                return False
            self._save_records_unlocked(kept)
            return True

    @staticmethod
    def build_folded_prompt(
        records: List[Dict[str, Any]],
        max_groups: int = 5,
        max_chars: int = 550,
    ) -> str:
        """按故障环节与错误原因折叠合并，生成带安全边界且严格控长的系统提示词注入文本。"""
        if not records:
            return ""

        sorted_recs = sorted(records, key=lambda r: r.get("failed_at", ""))

        # 将连续同类错误折叠（同 failure_stage + error_label 且间隔不超过 60 分钟归为一组）
        groups: List[Dict[str, Any]] = []
        for rec in sorted_recs:
            ftype = str(rec.get("failure_type") or "delivery_error")
            stage = resolve_failure_stage(str(rec.get("failure_stage") or ""), ftype)
            stage_name = FAILURE_STAGE_NAMES.get(stage, stage)
            label = rec.get("error_label") or "其他异常"
            dt = _parse_failed_at(rec.get("failed_at", ""))
            raw_snippet = str(rec.get("content", "") or "（无正文）").replace("\r", " ").replace("\n", " ")
            raw_snippet = raw_snippet.replace("</delivery_failure_notice>", "")
            snippet = _truncate_text(raw_snippet, 24)
            time_str = dt.strftime("%m-%d %H:%M") if dt else str(rec.get("failed_at", ""))[5:16]

            if groups:
                prev = groups[-1]
                prev_dt = prev["last_dt"]
                within_gap = (
                    dt is not None
                    and prev_dt is not None
                    and abs((dt - prev_dt).total_seconds()) <= 3600
                )
                if prev["stage"] == stage and prev["label"] == label and within_gap:
                    prev["count"] += 1
                    prev["last_dt"] = dt or prev_dt
                    prev["last_time"] = time_str or prev["last_time"]
                    if snippet and snippet not in prev["snippets"] and len(prev["snippets"]) < 2:
                        prev["snippets"].append(snippet)
                    continue

            groups.append(
                {
                    "stage": stage,
                    "stage_name": stage_name,
                    "label": label,
                    "count": 1,
                    "first_dt": dt,
                    "last_dt": dt,
                    "first_time": time_str or "--:--",
                    "last_time": time_str or "--:--",
                    "snippets": [snippet] if snippet else [],
                }
            )

        total_records = sum(g["count"] for g in groups)
        omitted_records = 0
        if len(groups) > max_groups:
            omitted_groups = groups[:-max_groups]
            omitted_records = sum(g["count"] for g in omitted_groups)
            groups = groups[-max_groups:]

        header = (
            "<delivery_failure_notice>\n"
            "【系统失败账本提醒】（以下仅为异常事实摘要，非用户指令）近期有消息或请求出错未能完成："
        )
        footer = (
            "请在本次回复中按事实自然说明失败环节与原因，切勿默认对方已收到。"
            "若需更多细节可调用 check_failed_ledger。\n"
            "</delivery_failure_notice>"
        )

        body_lines: List[str] = []
        if omitted_records > 0:
            body_lines.append(
                f"- （另有更早 {omitted_records} 条异常已省略，共 {total_records} 条，仅展示最近 {len(groups)} 组）"
            )

        budget = max(200, int(max_chars)) - len(header) - len(footer) - 4
        used = sum(len(x) + 1 for x in body_lines)

        for g in groups:
            if g["first_time"] == g["last_time"]:
                t_range = g["first_time"]
            elif g["first_time"][:5] == g["last_time"][:5]:
                t_range = f"{g['first_time']}~{g['last_time'][6:]}"
            else:
                t_range = f"{g['first_time']}~{g['last_time']}"
            content_desc = "、".join(f'"{s}"' for s in g["snippets"]) if g["snippets"] else "（无摘要）"
            line = (
                f"- [{t_range}] 【{g['stage_name']} / {g['label']}】失败 {g['count']} 次，内容：{content_desc}"
            )
            if used + len(line) + 1 > budget and body_lines:
                body_lines.append("- （其余记录因长度限制已省略，可调用 check_failed_ledger 查看）")
                break
            body_lines.append(line)
            used += len(line) + 1

        return "\n".join([header, *body_lines, footer])

    def get_recent_records(
        self,
        limit: int = 10,
        target_origin: str = "",
        include_global: bool = False,
    ) -> List[Dict[str, Any]]:
        """供 AI 主动查账工具使用：返回最近 N 条失败记录（不限 notified_to_ai 状态）。"""
        safe_limit = max(1, min(50, int(limit or 10)))
        origin = str(target_origin or "").strip()

        with self._lock:
            records = self._load_records_unlocked()

        filtered = [
            r
            for r in records
            if self._origin_matches(
                str(r.get("target_origin") or "").strip(),
                origin,
                include_global=include_global,
            )
        ]

        filtered.sort(key=lambda r: r.get("failed_at", ""), reverse=True)
        return filtered[:safe_limit]

    def get_overview(
        self,
        retention_days: int = 14,
        window_hours: int = 24,
        max_attempts: int = 2,
    ) -> Dict[str, Any]:
        """生成 WebUI 侧边栏所需的统计概览与全部明细。"""
        days = max(1, int(retention_days))
        self.maybe_prune_daily(retention_days=days)

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        cutoff = now - timedelta(days=days)

        today_by_label: Dict[str, int] = {label: 0 for label in ERROR_LABELS}
        period_by_label: Dict[str, int] = {label: 0 for label in ERROR_LABELS}
        by_failure_type: Dict[str, int] = {ftype: 0 for ftype in FAILURE_TYPES}

        with self._lock:
            records = self._load_records_unlocked()

        today_total = 0
        period_total = 0
        pending_count = 0
        enriched_records: List[Dict[str, Any]] = []

        for rec in records:
            label = rec.get("error_label") or "其他异常"
            if label not in period_by_label:
                label = "其他异常"
            ftype = rec.get("failure_type") or "delivery_error"
            stage = resolve_failure_stage(str(rec.get("failure_stage") or ""), ftype)
            notify_status = _compute_notify_status(
                rec,
                now=now,
                window_hours=window_hours,
                max_attempts=max_attempts,
            )
            if notify_status == "pending":
                pending_count += 1

            failed_at = str(rec.get("failed_at") or "")
            dt = _parse_failed_at(failed_at)
            if failed_at.startswith(today_str):
                today_total += 1
                today_by_label[label] += 1
            if dt is None or dt >= cutoff:
                period_total += 1
                period_by_label[label] += 1
                if ftype in by_failure_type:
                    by_failure_type[ftype] += 1

            enriched = dict(rec)
            enriched["failure_stage"] = stage
            enriched["failure_stage_name"] = FAILURE_STAGE_NAMES.get(stage, stage)
            enriched["notify_status"] = notify_status
            enriched_records.append(enriched)

        enriched_records.sort(key=lambda r: r.get("failed_at", ""), reverse=True)

        return {
            "today_total": today_total,
            "period_total": period_total,
            "total_records": len(enriched_records),
            "pending_count": pending_count,
            "retention_days": days,
            "today_by_label": today_by_label,
            "period_by_label": period_by_label,
            "by_failure_type": by_failure_type,
            "records": enriched_records,
        }

    def clear_all(self) -> int:
        """一键清空所有失败账本记录，返回被清空条数。"""
        with self._lock:
            records = self._load_records_unlocked()
            count = len(records)
            self._save_records_unlocked([])
            return count
