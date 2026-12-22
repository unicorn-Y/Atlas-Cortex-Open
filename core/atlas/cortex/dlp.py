from __future__ import annotations

import re
from typing import Tuple

# 高风险敏感凭据脱敏规则（写入索引库前强制执行，绝不存明文密钥）
_DLP_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "PRIVATE_KEY_BLOCK",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (
        "OPENAI_OR_SK_KEY",
        re.compile(r"\bsk-(?:proj-|live-|test-|ant-api\d+-)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED:API_KEY]",
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
        "[REDACTED:GITHUB_TOKEN]",
    ),
    (
        "GOOGLE_API_KEY",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),
        "[REDACTED:GOOGLE_API_KEY]",
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED:AWS_KEY]",
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]{24,}={0,2}\b"),
        "Bearer [REDACTED:TOKEN]",
    ),
    (
        "JWT_TOKEN",
        re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b"),
        "[REDACTED:JWT]",
    ),
    (
        "KV_SECRET",
        re.compile(
            r"""(?ai)\b((?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|db_password)["']?\s*[:=]\s*["']?)([A-Za-z0-9_\-./+]{12,})(["']?)"""
        ),
        r"\1[REDACTED:SECRET]\3",
    ),
]

_DATA_URI_BASE64 = re.compile(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=]{200,}")


def sanitize_text(text: str, max_chars: int = 12000) -> Tuple[str, dict[str, int]]:
    """脱敏 + 剥离超大 base64 + 合理截断，返回 (清洗后文本, 命中规则计数)。"""
    if not text:
        return "", {}

    hits: dict[str, int] = {}
    cleaned = _DATA_URI_BASE64.sub("[INLINE_BASE64_OMITTED]", text)

    for rule_name, pattern, repl in _DLP_RULES:
        cleaned, count = pattern.subn(repl, cleaned)
        if count:
            hits[rule_name] = hits.get(rule_name, 0) + count

    if max_chars and len(cleaned) > max_chars:
        head = cleaned[: int(max_chars * 0.7)]
        tail = cleaned[-int(max_chars * 0.2) :]
        omitted = len(cleaned) - len(head) - len(tail)
        cleaned = f"{head}\n\n... [已折叠 {omitted:,} 字符以保持索引轻量] ...\n\n{tail}"

    return cleaned, hits


def redact_text(text: str, max_chars: int = 0) -> str:
    """The common credential boundary for text, before storage or transport."""
    return sanitize_text(str(text or ""), max_chars=max_chars)[0]


def redact_value(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    if isinstance(value, dict):
        return {redact_text(k): ("[REDACTED:SECRET]" if re.fullmatch(
            r"(?i)(?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|db_password)",
            str(k)) else redact_value(v)) for k, v in value.items()}
    return value


def is_cortex_tool(name: str) -> bool:
    name = str(name or "").casefold()
    return ("atlas-cortex" in name or "atlas_cortex" in name or
            any(part.startswith("cortex_") for part in re.split(r"[.:/]|__", name)))


def fold_output(name: str, output: str) -> str:
    if not output or not is_cortex_tool(name):
        return output
    # No transcript-derived strings enter the placeholder except a bounded tool label.
    if re.fullmatch(r"\[atlas-cortex recall omitted: [\w.-]{1,100}, \d+ chars\]", output):
        return output
    label = re.sub(r"[^\w.-]", "_", redact_text(name))[:100] or "cortex_tool"
    return f"[atlas-cortex recall omitted: {label}, {len(output)} chars]"


class PendingCalls:
    """Associate interleaved tool results by call ID; never trust ambiguous recall output."""
    def __init__(self):
        self.calls = []

    def add(self, call_id, name):
        self.calls.append((str(call_id or ""), str(name)))

    def result(self, call_id, name):
        cid, name = str(call_id or ""), str(name or "")
        candidates = [(i, n) for i, (c, n) in enumerate(self.calls)
                      if (c == cid if cid else (n == name if name else True))]
        if len(candidates) == 1:
            i, resolved = candidates[0]
            self.calls.pop(i)
            return resolved if is_cortex_tool(resolved) or not name else name
        if name and is_cortex_tool(name):
            return name
        if any(is_cortex_tool(n) for _, n in candidates):
            return "cortex_unattributed_result"
        return name
