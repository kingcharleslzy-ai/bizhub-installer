"""Gate-B 动态脱敏扫描与自动打码共用模块（供公开议题门禁与一键故障诊断包共用）。

规则同源于原 ``scripts/public_issue.py``（所有者 12-06「门禁 AB 都加」）：
- 往来方与公司名：法人后缀词、私有层代码中出现的公司名与简称、各企业私有层 ``public_scrub_terms.json``；
- 金额、单号、十位以上长数字、手机号、邮箱、8 个汉字以上的引号原话；
- 故障诊断包额外拦截密钥/令牌特征，并在序列化后二次复扫确认 0 命中才放行。
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[4]
SUFFIX = r"(?:股份有限公司|有限责任公司|有限公司|股份公司|集团有限公司)"
# 只认法人名：前面至少 4 个字，不含标点和“的、在、与”这类虚词。
COMPANY = re.compile(r"(?<![\u4e00-\u9fffA-Za-z])[\u4e00-\u9fffA-Za-z]{4,16}?" + SUFFIX)
GENERIC_PREFIX = re.compile(r"^(?:实业|技术|科技|晶体|贸易|股份|光电科技|光电技术)$")
PLACE = re.compile(
    r"^(?:[一-鿿]{2}(?:省|市|区|县))*(?:北京|上海|天津|重庆|福州|厦门|泉州|济南|淄博|青岛|烟台|深圳|广州|杭州|苏州|南京|武汉|成都|西安|"
    r"山东|福建|江苏|浙江|广东|湖北|四川|河南|河北|安徽|江西|湖南|陕西|辽宁|吉林|黑龙江|云南|贵州|广西)?"
)
INDUSTRY = re.compile(r"(?:光电科技|光电技术|光学|光电|晶体|贵金属|电子|科技|实业|技术|材料)$")
PATTERNS: dict[str, re.Pattern[str]] = {
    "金额": re.compile(r"[¥￥]\s*\d|\d[\d,]*(?:\.\d+)?\s*(?:万元|元|块钱)"),
    "单号": re.compile(r"\b[A-Z]{2,}(?:-[A-Z]+)*-\d{2,}(?:-\d+)*\b|\b\d{10,}\b"),
    "手机号": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "邮箱": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "原话": re.compile(r"[“「\"]([^”」\"]*[一-鿿][^”」\"]*)[”」\"]"),
}
SESSION_COOKIE_PATTERN = re.compile(r"(?i)\bsid\s*=\s*[\"']?(?!None\b|null\b|false\b|true\b)[A-Za-z0-9._~+%/-]{6,}")
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\btoken\s+[A-Za-z0-9:._~+/=-]{8,}"),
    re.compile(r"(?i)(?:api[_-]?key|api[_-]?secret|password|secret[_-]?key)\s*[:=]\s*[\"']?[^\s\"',}]{4,}"),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
    SESSION_COOKIE_PATTERN,
)
_HAN_RE = re.compile(r"[一-鿿]")


def _private_roots(repo_root: Path | None = None) -> list[Path]:
    base = repo_root or REPO_ROOT
    roots = [path for path in (base / "backend/modules/customer").glob("*") if path.is_dir() and not path.name.startswith("_")]
    roots += [path for path in (base / "erpnext_apps").glob("bizhub_*") if path.is_dir() and path.name != "bizhub_erp"]
    return roots


def private_terms(repo_root: Path | None = None) -> set[str]:
    """各企业私有层里的公司名、简称和登记的词。"""
    terms: set[str] = set()
    for root in _private_roots(repo_root):
        for path in root.rglob("*"):
            if path.suffix not in {".py", ".json", ".md", ".yaml", ".yml", ".txt"} or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if path.name == "public_scrub_terms.json":
                try:
                    loaded = json.loads(text)
                except ValueError:
                    continue
                terms.update(str(item) for item in (loaded.get("terms") or []) if str(item).strip())
                continue
            for name in COMPANY.findall(text):
                stem = re.sub(SUFFIX + "$", "", name)
                if GENERIC_PREFIX.match(stem) or re.search(r"[的在与和或及把按]", stem):
                    continue
                terms.add(name)
                short = INDUSTRY.sub("", PLACE.sub("", stem))
                if 2 <= len(short) <= 4:
                    terms.add(short)
    return {term for term in terms if len(term) >= 2}


def findings(text: str, terms: set[str] | None = None, *, include_secrets: bool = True) -> list[str]:
    """Gate-B 敏感词扫描：强制扫描密钥与会话凭证，检出只报敏感类别名、不回显敏感原文片段。"""
    _ = include_secrets
    hits: list[str] = []
    active_terms = terms if terms is not None else private_terms()
    for term in sorted(active_terms, key=len, reverse=True):
        if term in text:
            hits.append("私有词")
            break
    if COMPANY.search(text):
        hits.append("公司名")
    for label, pattern in PATTERNS.items():
        for match in pattern.finditer(text):
            if label == "原话" and len(_HAN_RE.findall(match.group(1))) < 8:
                continue
            hits.append(label)
            break
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            hits.append("会话凭证" if pattern is SESSION_COOKIE_PATTERN else "密钥")
    return list(dict.fromkeys(hits))


def redact_text(
    text: str,
    terms: set[str] | None = None,
    *,
    strip_long_han: bool = False,
) -> tuple[str, int]:
    """对单段文本执行 Gate-B 敏感词与密钥自动打码，返回 ``(脱敏文本, 打码次数)``。"""
    value = str(text or "")
    if not value:
        return value, 0
    redacted = 0

    for pattern in SECRET_PATTERNS:
        value, n = pattern.subn("[REDACTED_SECRET]", value)
        redacted += n

    active_terms = terms if terms is not None else private_terms()
    for term in sorted(active_terms, key=len, reverse=True):
        if term in value:
            count = value.count(term)
            value = value.replace(term, "[REDACTED_PRIVATE]")
            redacted += count

    value, n = COMPANY.subn("[REDACTED_COMPANY]", value)
    redacted += n

    for label, token in (("金额", "[REDACTED_AMOUNT]"), ("单号", "[REDACTED_REF]"),
                         ("手机号", "[REDACTED_PHONE]"), ("邮箱", "[REDACTED_EMAIL]")):
        value, n = PATTERNS[label].subn(token, value)
        redacted += n

    def _mask_quote(match: re.Match[str]) -> str:
        nonlocal redacted
        if len(_HAN_RE.findall(match.group(1))) >= 8:
            redacted += 1
            return "[REDACTED_QUOTE]"
        return match.group(0)

    value = PATTERNS["原话"].sub(_mask_quote, value)
    if strip_long_han and len(_HAN_RE.findall(value)) >= 8:
        redacted += 1
        return "[REDACTED_TEXT]", redacted
    return value, redacted


def _scrub_value(value: Any, terms: set[str]) -> tuple[Any, int]:
    if isinstance(value, str):
        return redact_text(value, terms=terms, strip_long_han=True)
    if isinstance(value, bool) or value is None:
        return value, 0
    if isinstance(value, int):
        # 10 位以上长整数会被 Gate-B 单号规则命中，转打码占位。
        if abs(value) >= 1_000_000_000:
            return "[REDACTED_REF]", 1
        return value, 0
    if isinstance(value, float):
        return value, 0
    if isinstance(value, list):
        out: list[Any] = []
        total = 0
        for item in value:
            clean, count = _scrub_value(item, terms)
            out.append(clean)
            total += count
        return out, total
    if isinstance(value, Mapping):
        out_map: dict[str, Any] = {}
        total = 0
        for raw_key, item in value.items():
            clean_key, key_count = redact_text(str(raw_key), terms=terms, strip_long_han=True)
            clean_val, val_count = _scrub_value(item, terms)
            out_map[clean_key] = clean_val
            total += key_count + val_count
        return out_map, total
    return redact_text(str(value), terms=terms, strip_long_han=True)


def scrub_support_bundle(
    payload: Mapping[str, Any],
    *,
    terms: set[str] | None = None,
) -> tuple[dict[str, Any], list[str], int]:
    """对故障诊断包做递归脱敏并二次复扫 Gate-B（含密钥），确保最终 JSON 零敏感词命中。"""
    active_terms = terms if terms is not None else private_terms()
    scrubbed, redacted_count = _scrub_value(dict(payload), active_terms)
    assert isinstance(scrubbed, dict)

    serialized = json.dumps(scrubbed, ensure_ascii=False, indent=2)
    remaining = findings(serialized, terms=active_terms, include_secrets=True)
    if remaining:
        # 二次兜底：若字段组合或边界字符仍触发任何命中，对整份文本二次打码再复扫确认零命中。
        for term in sorted(active_terms, key=len, reverse=True):
            if term in serialized:
                serialized = serialized.replace(term, "[REDACTED_PRIVATE]")
                redacted_count += 1
        for pattern in SECRET_PATTERNS:
            serialized, n = pattern.subn("[REDACTED_SECRET]", serialized)
            redacted_count += n
        serialized, n = COMPANY.subn("[REDACTED_COMPANY]", serialized)
        redacted_count += n
        for label, token in (("金额", "[REDACTED_AMOUNT]"), ("单号", "[REDACTED_REF]"),
                             ("手机号", "[REDACTED_PHONE]"), ("邮箱", "[REDACTED_EMAIL]")):
            serialized, n = PATTERNS[label].subn(token, serialized)
            redacted_count += n
        scrubbed = json.loads(serialized)
        remaining = findings(json.dumps(scrubbed, ensure_ascii=False, indent=2), terms=active_terms, include_secrets=True)

    return scrubbed, remaining, redacted_count
