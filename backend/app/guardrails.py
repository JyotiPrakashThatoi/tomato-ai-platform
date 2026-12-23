from __future__ import annotations

import json
import math
import re
from typing import Any

import jsonschema

# Devanagari digits to ASCII mapping for Hindi PII detection (Bonus)
_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", re.IGNORECASE)
# Indian Aadhaar: 12 digits (not starting with 0 or 1), optionally grouped in 4s
AADHAAR_RE = re.compile(r"(?<!\d)[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")
# Phone: +91 / 91 / 0 prefix optional, 10-digit Indian mobile starting 6-9, or international +CC number
PHONE_RE = re.compile(
    r"(?:(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d))|(?<!\d)\+\d{1,3}[\s-]?\d{3,5}[\s-]?\d{4,7}(?!\d)"
)
# Hindi context + 10-12 Devanagari or ASCII digits (e.g. "मेरा आधार १२३४ ५६७८ ९०१२ है" or "फ़ोन ९८७६५४३२१०")
HINDI_AADHAAR_CTX_RE = re.compile(
    r"(?:आधार|aadhaar|aadhar)[^\d०-९]{0,20}([0-9०-९]{4}[\s-]?[0-9०-९]{4}[\s-]?[0-9०-९]{4})",
    re.IGNORECASE,
)
HINDI_PHONE_CTX_RE = re.compile(
    r"(?:फ़ोन|फोन|मोबाइल|नंबर|phone|mobile)[^\d०-९]{0,20}((?:\+?91[\s-]?)?[0-9०-९]{5}[\s-]?[0-9०-९]{5})",
    re.IGNORECASE,
)
HINDI_PAN_CTX_RE = re.compile(
    r"(?:पैन|pan)[^\w]{0,15}([A-Z]{5}[0-9०-९]{4}[A-Z])",
    re.IGNORECASE,
)


def _normalize_digits(text: str) -> str:
    return text.translate(_DEVANAGARI_DIGITS)


def redact_pii(text: str) -> tuple[str, int]:
    """Redact phone, email, Aadhaar, and PAN (including Hindi text/Devanagari digits)."""
    if not text:
        return text, 0

    count = 0
    out = text

    def _sub(pattern: re.Pattern[str], replacement: str, s: str) -> str:
        nonlocal count
        s, n = pattern.subn(replacement, s)
        count += n
        return s

    # 1. Hindi context matches first (before general digit scans)
    def _replace_group1(replacement: str):
        def _fn(m: re.Match[str]) -> str:
            nonlocal count
            count += 1
            full = m.group(0)
            g1 = m.group(1)
            return full.replace(g1, replacement)
        return _fn

    out = HINDI_AADHAAR_CTX_RE.sub(_replace_group1("[REDACTED_AADHAAR]"), out)
    out = HINDI_PHONE_CTX_RE.sub(_replace_group1("[REDACTED_PHONE]"), out)
    out = HINDI_PAN_CTX_RE.sub(_replace_group1("[REDACTED_PAN]"), out)

    # 2. If Devanagari digits exist anywhere, normalize digit runs for general detection
    if any("०" <= ch <= "९" for ch in out):
        normalized = _normalize_digits(out)
        # Re-run general Aadhaar/phone checks on normalized copy if needed
        if AADHAAR_RE.search(normalized) or PHONE_RE.search(normalized):
            out = normalized

    # 3. Standard PII patterns (order matters: Email -> PAN -> Aadhaar (12d) -> Phone (10d))
    out = _sub(EMAIL_RE, "[REDACTED_EMAIL]", out)
    out = _sub(PAN_RE, "[REDACTED_PAN]", out)
    out = _sub(AADHAAR_RE, "[REDACTED_AADHAAR]", out)
    out = _sub(PHONE_RE, "[REDACTED_PHONE]", out)

    return out, count


def redact_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Return a deep-copied, PII-redacted message list and total redaction count."""
    total = 0
    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        new_msg = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            redacted, n = redact_pii(content)
            new_msg["content"] = redacted
            total += n
        elif isinstance(content, list):
            new_parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    redacted, n = redact_pii(part["text"])
                    new_parts.append({**part, "text": redacted})
                    total += n
                else:
                    new_parts.append(part)
            new_msg["content"] = new_parts
        cleaned.append(new_msg)
    return cleaned, total


def check_blocked_topics(messages: list[dict[str, Any]], blocked_topics: list[str]) -> str | None:
    """Return the first matched blocked topic if any user/system message violates policy."""
    if not blocked_topics:
        return None

    parts: list[str] = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    parts.append(p["text"])
    haystack = " ".join(parts).lower()

    for topic in blocked_topics:
        t = topic.strip().lower()
        if not t:
            continue
        # Match whole word/phrase or clear substring
        if re.search(rf"\b{re.escape(t)}\b", haystack) or t in haystack:
            return topic
    return None


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def validate_json_schema(content: str, response_format: dict[str, Any] | None) -> tuple[bool, str, str | None]:
    """Validate response content against response_format (json_object or json_schema).

    Returns (is_valid, cleaned_json_text, error_message).
    """
    if not response_format:
        return True, content, None

    fmt_type = response_format.get("type")
    if fmt_type not in ("json_object", "json_schema"):
        return True, content, None

    candidate = _strip_json_fences(content)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        return False, content, f"Invalid JSON: {exc}"

    if fmt_type == "json_schema":
        schema_wrapper = response_format.get("json_schema") or {}
        schema = schema_wrapper.get("schema", schema_wrapper)
        if schema:
            try:
                jsonschema.validate(instance=parsed, schema=schema)
            except jsonschema.ValidationError as exc:
                return False, content, f"JSON Schema validation failed at {list(exc.path)}: {exc.message}"

    return True, json.dumps(parsed, ensure_ascii=False), None


def extract_entities_fingerprint(text: str) -> str:
    """Extract numbers, order IDs, amounts, and uppercase codes so semantic cache never confuses entities."""
    tokens = re.findall(r"\b(?:ORD-\w+|[A-Z]{2,}-\d+|\d+(?:\.\d+)?)\b", text, flags=re.IGNORECASE)
    normalized = sorted({t.upper() for t in tokens})
    return "|".join(normalized)
