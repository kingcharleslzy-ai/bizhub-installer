"""Identifier grammar engine: crystal ids and batches, furnace lists, waybills, PO numbers, asset codes.

No customer literal: every value comes from the Profile's ``identifier_grammar.<module_id>``
capability; without one nothing is recognized.  Existence is judged by the ledger lists.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
import re
import unicodedata
from typing import Any, Literal


@dataclass(frozen=True)
class CrystalTypeRule:
    code: str
    prefix: str
    label_max_weight_g: Decimal | None = None


@dataclass(frozen=True)
class WaybillFormat:
    prefix: str
    digits: int


@dataclass(frozen=True)
class CustomerPoFormat:
    party_key: str
    number: str
    label: str = r"PO[-_\s]*"


@dataclass(frozen=True)
class ReturnReceiptFormat:
    """How one entry point folds a return-case receipt/tracking number.

    The canonical form keeps alphanumerics only (upper case); the declared
    bound caps the length, exactly as the per-domain reader did before the
    rule moved into the grammar.
    """

    max_length: int = 120


@dataclass(frozen=True)
class BankReferenceFormat:
    """How one entry point folds a bank transaction/acceptance reference.

    The canonical form is NFKC, upper case, whitespace dropped (other marks
    such as ``-`` are identity and stay); the declared bound caps the length.
    """

    max_length: int = 160


@dataclass(frozen=True)
class InvoiceNumberFormat:
    """How one entry point reads invoice numbers: charset and length bounds.

    ``allow_hyphen`` widens the charset to ``A-Z0-9-`` (kept in the canonical
    form); every other character is dropped before the length check, exactly
    as the per-domain readers did before the rule moved into the grammar.
    """

    min_length: int = 8
    max_length: int | None = None
    allow_hyphen: bool = False


@dataclass(frozen=True)
class IdentifierGrammar:
    crystal_types: tuple[CrystalTypeRule, ...] = ()
    crystal_batch_digits: tuple[int, int] = (1, 3)
    crystal_number_digits: tuple[int, int] = (1, 4)
    # Furnace-list cell syntax.  Ranges written: ``60-62`` expands (bounded by
    # the limit).  Not written: every non-digit between numbers separates.
    furnace_ranges_written: bool = True
    furnace_range_limit: int = 30
    # Notes a furnace cell may carry: text regexes dropped before reading, and
    # word regexes a token still matches after digit confusions fold back.
    furnace_annotations: tuple[str, ...] = ()
    furnace_note_tokens: tuple[str, ...] = ()
    # Digits of one furnace number; a longer or shorter number is a note.
    furnace_digits: tuple[int, int] = (1, 4)
    # Letters a handwritten digit is misread as; one per number at most.
    digit_confusions: tuple[tuple[str, str], ...] = ()
    waybill_formats: tuple[WaybillFormat, ...] = ()
    customer_po_formats: tuple[CustomerPoFormat, ...] = ()
    # Invoice numbers: ``canonical_invoice_number`` picks the first declared
    # format whose ``allow_hyphen`` matches its keyword.
    invoice_formats: tuple[InvoiceNumberFormat, ...] = ()
    # Return-case receipt numbers and bank references: the first declared
    # format supplies the folding bounds (``canonical_return_receipt`` /
    # ``canonical_bank_reference``).
    return_receipt_formats: tuple[ReturnReceiptFormat, ...] = ()
    bank_reference_formats: tuple[BankReferenceFormat, ...] = ()
    ocr_confusions: tuple[tuple[str, str], ...] = ()
    # Tracked asset codes (a letter series plus a number, e.g. vessel ``B444``):
    # the series letters and the number digits; ranges ``B401-B405`` expand.
    asset_code_series: tuple[str, ...] = ()
    asset_code_digits: tuple[int, int] = (1, 5)
    asset_code_range_limit: int = 1000


@dataclass(frozen=True)
class CrystalId:
    prefix: str
    batch: int
    number: int
    suffix: str
    crystal_type: str | None

    @property
    def canonical(self) -> str:
        return f"{self.prefix}{self.batch}-{self.number}"


_ACTIVE: IdentifierGrammar | None = None


def resolve_identifier_grammar(registry: Any) -> IdentifierGrammar:
    """Resolve the Profile's grammar from one explicit Registry selection."""

    found: list[IdentifierGrammar] = []
    for module in registry.payload.get("modules", []):
        capability = f"identifier_grammar.{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        item = registry.resolve_capability(capability, "identifier_grammar_contribution")()
        if item.get("module_id") != module["module_id"] or not isinstance(
            item.get("grammar"), IdentifierGrammar
        ):
            raise ValueError(f"identifier_grammar_provider_mismatch:{module['module_id']}")
        found.append(item["grammar"])
    if len(found) > 1:
        raise ValueError("identifier_grammar_provider_ambiguous")
    return found[0] if found else IdentifierGrammar()


def check_identifier_grammar_installation(grammar: IdentifierGrammar) -> None:
    """Reject a conflicting grammar before the Host publishes any state."""

    if _ACTIVE is not None and _ACTIVE is not grammar:
        raise RuntimeError(
            "identifier_grammar_already_installed:"
            "this process serves one Host; restart instead of switching"
        )


def install_identifier_grammar(grammar: IdentifierGrammar) -> None:
    """Publish the process Host's grammar; called once by the Agent Host install."""

    global _ACTIVE
    check_identifier_grammar_installation(grammar)
    _ACTIVE = grammar


def identifier_grammar() -> IdentifierGrammar:
    """The process Host's grammar, installed with its Agent Host assembly."""

    if _ACTIVE is None:
        raise RuntimeError(
            "identifier_grammar_not_installed:"
            "the process entrypoint must install the Agent Host before any "
            "identifier grammar is queried"
        )
    return _ACTIVE


def _g(grammar: IdentifierGrammar | None) -> IdentifierGrammar:
    return grammar if grammar is not None else identifier_grammar()


@lru_cache(maxsize=256)
def _re(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern[str]:
    return re.compile(pattern, flags)


def fold_ocr_confusions(value: Any, *, grammar: IdentifierGrammar | None = None) -> str:
    text = str(value or "")
    for wrong, right in _g(grammar).ocr_confusions:
        text = _re(re.escape(wrong)).sub(right, text)
    return text


def crystal_type_rule(value: Any, *, grammar: IdentifierGrammar | None = None) -> CrystalTypeRule | None:
    g = _g(grammar)
    code = fold_ocr_confusions(value, grammar=g).strip().upper()
    return next((rule for rule in g.crystal_types if rule.code == code), None)


def crystal_prefix(code: Any, *, grammar: IdentifierGrammar | None = None) -> str | None:
    rule = crystal_type_rule(code, grammar=grammar)
    return rule.prefix if rule is not None else None


def crystal_type_spellings(code: Any, *, grammar: IdentifierGrammar | None = None) -> tuple[str, ...]:
    """The code plus every confusion folding to it (for SQL ``LIKE``)."""

    g = _g(grammar)
    rule = crystal_type_rule(code, grammar=g)
    if rule is None:
        return ()
    wrong = [w.upper() for w, _ in g.ocr_confusions if crystal_type_rule(w, grammar=g) == rule]
    return tuple(dict.fromkeys([rule.code, *wrong]))


def text_names_crystal_type(value: Any, code: str, *, grammar: IdentifierGrammar | None = None) -> bool:
    return code.upper() in fold_ocr_confusions(value, grammar=grammar).upper()


def crystal_type_of(value: Any, *, grammar: IdentifierGrammar | None = None) -> str | None:
    """The type named by a type code, else by the id prefix the text starts with."""

    g = _g(grammar)
    rule = crystal_type_rule(value, grammar=g)
    if rule is None:
        text = compact_crystal_text(value)
        rule = next((r for r in g.crystal_types if text.startswith(r.prefix.upper())), None)
    return rule.code if rule is not None else None


def crystal_label_weight_limit_g(crystal_type: Any, *, grammar: IdentifierGrammar | None = None) -> Decimal | None:
    rule = crystal_type_rule(crystal_type, grammar=grammar)
    return rule.label_max_weight_g if rule is not None else None


# --- crystal ids: prefix + batch - number [-suffix...] ------------------------

PrefixMode = Literal["required", "optional"]


def compact_crystal_text(value: Any) -> str:
    """NFKC, upper case, one dash form, no whitespace; validity undecided."""

    text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    return re.sub(r"\s+", "", re.sub(r"[－﹣–—−‐‑‒_]", "-", text))


def crystal_id_pattern(
    *,
    prefix: PrefixMode = "required",
    suffix: bool = False,
    named: bool = False,
    crystal_type: str | None = None,
    grammar: IdentifierGrammar | None = None,
) -> str:
    """Regex source of one crystal id (compile or embed it with ``re.I``)."""

    g = _g(grammar)
    rules = g.crystal_types if crystal_type is None else [crystal_type_rule(crystal_type, grammar=g)]
    heads = "|".join(re.escape(rule.prefix) for rule in rules if rule is not None) or "(?!)"
    (b0, b1), (n0, n1) = g.crystal_batch_digits, g.crystal_number_digits
    name = (lambda key: f"?P<{key}>") if named else (lambda key: "?:")
    tail = f"({name('suffix')}(?:-\\d+)*)" if suffix else ""
    optional = "?" if prefix == "optional" else ""
    return (
        f"({name('prefix')}{heads}){optional}({name('batch')}\\d{{{b0},{b1}}})"
        f"-({name('number')}\\d{{{n0},{n1}}}){tail}"
    )


def crystal_batch_pattern(*, grammar: IdentifierGrammar | None = None) -> str:
    """Regex source of a prefixed batch without its number (``K26``)."""

    return crystal_id_pattern(grammar=grammar).split("-", 1)[0]


def parse_crystal_batch(value: Any, *, grammar: IdentifierGrammar | None = None) -> tuple[str | None, int | None]:
    """``K26`` -> (``K``, 26); (None, None) when not a prefixed batch."""

    heads = "|".join(re.escape(rule.prefix) for rule in _g(grammar).crystal_types) or "(?!)"
    match = _re(rf"({heads})(\d+)").fullmatch(compact_crystal_text(value))
    return (match[1].upper(), int(match[2])) if match else (None, None)


def shift_crystal_batch(value: Any, steps: int, *, grammar: IdentifierGrammar | None = None) -> str | None:
    """``K26`` shifted by ``steps`` batches; ``None`` when invalid or not positive."""

    prefix, number = parse_crystal_batch(value, grammar=grammar)
    if prefix is None or number is None or number + int(steps) <= 0:
        return None
    return f"{prefix}{number + int(steps)}"


def parse_crystal_id(
    value: Any,
    *,
    prefix: PrefixMode = "required",
    suffix: bool = False,
    crystal_type: str | None = None,
    grammar: IdentifierGrammar | None = None,
) -> CrystalId | None:
    """One crystal id (compacted, a trailing ``#`` ignored) or ``None``."""

    g = _g(grammar)
    pattern = crystal_id_pattern(prefix=prefix, suffix=suffix, named=True, crystal_type=crystal_type, grammar=g)
    match = _re(pattern).fullmatch(compact_crystal_text(value).rstrip("#＃"))
    if match is None:
        return None
    head = (match["prefix"] or "").upper()
    rule = next((r for r in g.crystal_types if r.prefix.upper() == head), None)
    return CrystalId(
        prefix=head,
        batch=int(match["batch"]),
        number=int(match["number"]),
        suffix=match["suffix"] or "" if suffix else "",
        crystal_type=rule.code if rule is not None else None,
    )


def canonical_crystal_id(value: Any, **options: Any) -> str | None:
    """``k026 - 0101#`` -> ``K26-101``; ``None`` when not a crystal id."""

    parsed = parse_crystal_id(value, **options)
    return parsed.canonical if parsed is not None else None


def is_crystal_id(value: Any, *, exact: bool = False, **options: Any) -> bool:
    """``exact`` checks the text as written (no spacing/dash/``#`` folding)."""

    if not exact:
        return parse_crystal_id(value, **options) is not None
    return isinstance(value, str) and _re(crystal_id_pattern(**options)).fullmatch(value) is not None


def find_crystal_ids(
    text: Any,
    *,
    prefix: PrefixMode = "required",
    suffixed: Literal["core", "skip"] = "core",
    grammar: IdentifierGrammar | None = None,
) -> list[str]:
    """Crystal ids in free text as written; a ``-n`` suffixed token -> core id or skipped."""

    core = crystal_id_pattern(prefix=prefix, grammar=grammar)
    pattern = _re(rf"(?<![A-Z0-9])({core})((?:-\d+)*)(?![A-Z0-9])")
    return [
        match.group(1)
        for match in pattern.finditer(str(text or ""))
        if suffixed == "core" or not match.group(2)
    ]


def normalize_crystal_label_id(value: Any, *, grammar: IdentifierGrammar | None = None) -> str:
    """A located crystal label id -> its formal id (``K026-0101-2`` -> ``K26-101``).

    Leading zeros are dropped and a trailing ``-n`` stays evidence only
    (``L26-8-1`` is ``L26-8``); text that is not a prefixed id is returned compacted.
    """

    text = compact_crystal_text(value)
    parsed = parse_crystal_id(text, suffix=True, grammar=grammar)
    return parsed.canonical if parsed is not None else text



_RANGE_MARK = "-‐‑‒–—−~至到"


def parse_furnace_list(value: Any, *, grammar: IdentifierGrammar | None = None) -> list[int] | None:
    """One furnace-list cell read by the grammar's declaration; ``None`` = unreadable.

    Declared text notes are dropped; every other non-alphanumeric character
    separates; a range mark separates too unless ranges are written (then a
    bounded ``60-62`` expands).  A word with one misread letter folds it back
    (``l23`` -> 123); two or more misread letters mark a formula (``B2O3``,
    ``KIO3``) and a number outside the declared digits is a note -- both are
    dropped, as is a declared note word; anything else makes the cell unreadable.
    """

    g = _g(grammar)
    if isinstance(value, int) and not isinstance(value, bool):
        value = [value]
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(i, int) and not isinstance(i, bool) for i in value):
            return list(value)
        value = ",".join(str(item) for item in value)
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFKC", value)
    for pattern in g.furnace_annotations:
        text = _re(pattern).sub(" ", text)
    marks = re.escape(_RANGE_MARK)
    spans = _re(rf"(\d+)\s*[{marks}]\s*(\d+)" if g.furnace_ranges_written else "(?!)")
    output: list[int] = []
    cursor = 0
    for span in [*spans.finditer(text), None]:
        for token in re.split(rf"[^\w]+|_|[{marks}]", text[cursor : span.start() if span else None]):
            token = token.rstrip("号炉")
            confusions = dict(g.digit_confusions)
            misread = sum(char in confusions for char in token)
            folded = "".join(confusions.get(char, char) for char in token) if misread <= 1 else token
            if folded.isascii() and folded.isdigit():
                if g.furnace_digits[0] <= len(folded) <= g.furnace_digits[1]:
                    output.append(int(folded))
            elif folded and misread <= 1 and not any(
                _re(note).fullmatch(folded) for note in g.furnace_note_tokens
            ):
                return None
        if span is not None:
            start, end = int(span[1]), int(span[2])
            if end < start or end - start > g.furnace_range_limit:
                return None
            output.extend(range(start, end + 1))
            cursor = span.end()
    return output or None


def furnace_list_prompt_rule_zh(*, grammar: IdentifierGrammar | None = None) -> str:
    """How a reader turns one furnace cell into ``furnace_nos``, from the declaration."""

    if _g(grammar).furnace_ranges_written:
        return "空格、逗号或顿号隔开的独立数字不能与后面的连续范围合并，范围只展开其明确起点和终点"
    return (
        "炉号栏只逐个写整数，不写范围也不写小数：数字之间的任何符号（- . 、 , / + ~ 空格等）"
        "都是分隔符，furnace_nos 从左到右逐个输出写出的整数，不得展开成连续炉号"
    )



def _waybill_re(grammar: IdentifierGrammar | None) -> re.Pattern[str]:
    body = "|".join(
        rf"{re.escape(item.prefix)}[ \t-]*(?:\d[ \t-]*){{{item.digits - 1}}}\d"
        for item in _g(grammar).waybill_formats
    )
    return _re(rf"(?<![A-Z0-9])(?:{body or '(?!)'})(?![ \t-]*\d)(?![A-Z0-9])")


def find_waybills(text: Any, *, grammar: IdentifierGrammar | None = None) -> list[str]:
    """Waybills written in free text (typeset spaces/dashes allowed), canonical."""

    matches = _waybill_re(grammar).finditer(unicodedata.normalize("NFKC", str(text or "")))
    return list(dict.fromkeys(fold_waybill_text(m.group(0)) for m in matches))


def fold_waybill_text(value: Any) -> str:
    """The one waybill folding: NFKC, upper case, whitespace and dashes dropped."""

    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    return re.sub(r"[\s-]+", "", text).upper()


def canonical_waybill(value: Any, *, grammar: IdentifierGrammar | None = None) -> str | None:
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not text or _waybill_re(grammar).fullmatch(text) is None:
        return None
    return fold_waybill_text(text)


def waybill_from_digits(digits: Any, *, grammar: IdentifierGrammar | None = None) -> str | None:
    """Bare digits of exactly one carrier's length -> that carrier's waybill."""

    text = re.sub(r"\D", "", str(digits or ""))
    formats = [item for item in _g(grammar).waybill_formats if item.digits == len(text)]
    return f"{formats[0].prefix}{text}" if len(formats) == 1 else None


def waybill_from_text(value: Any, *, grammar: IdentifierGrammar | None = None) -> str | None:
    """The first waybill in one field: written with its prefix, else bare digits.

    A prefixed waybill anywhere in the text wins; otherwise each digit run
    (typeset spaces/dashes allowed) of exactly one carrier's length counts.
    NFKC first, so full-width digits fold to the same canonical waybill.
    """

    text = unicodedata.normalize("NFKC", str(value or ""))
    if found := find_waybills(text, grammar=grammar):
        return found[0]
    for match in re.finditer(r"\d(?:[ \t-]*\d)*", text):
        if waybill := waybill_from_digits(match.group(0), grammar=grammar):
            return waybill
    return None


def waybill_prefixes(*, grammar: IdentifierGrammar | None = None) -> tuple[str, ...]:
    return tuple(item.prefix for item in _g(grammar).waybill_formats)



def customer_po_number_pattern(*, grammar: IdentifierGrammar | None = None) -> str:
    """Regex source of a bare customer PO number (any configured customer)."""

    return f"(?:{'|'.join(item.number for item in _g(grammar).customer_po_formats) or '(?!)'})"


def is_customer_po_number(value: Any, *, grammar: IdentifierGrammar | None = None) -> bool:
    return _re(customer_po_number_pattern(grammar=grammar), 0).fullmatch(str(value or "").strip()) is not None


def find_customer_po_numbers(*values: Any, grammar: IdentifierGrammar | None = None) -> list[str]:
    """Customer PO numbers in free text (label optional), sorted and unique."""

    text = "\n".join(str(value or "") for value in values)
    found: set[str] = set()
    for item in _g(grammar).customer_po_formats:
        found.update(_re(rf"(?:\b{item.label})?({item.number})(?=[^0-9]|$)").findall(text))
    return sorted(found)


_STORABLE_CUSTOMER_PO_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")


def is_storable_customer_po_number(value: Any) -> bool:
    """A customer PO exactly as the customer wrote it（061 ``sales_orders`` 列的存储口径）.

    Storage gate for ``sales_orders.customer_po_number``: any customer (no
    configured-format gate), ``[A-Za-z0-9_-]`` only, at most 40 characters
    after stripping surrounding whitespace.
    """

    return _STORABLE_CUSTOMER_PO_RE.fullmatch(str(value or "").strip()) is not None


# ---------------------------------------------------------------- asset codes

_ASSET_CODE_FOLD = str.maketrans({"＃": "#", "－": "-", "～": "~"})


def _asset_code_re(grammar: IdentifierGrammar | None) -> re.Pattern[str] | None:
    g = _g(grammar)
    if not g.asset_code_series:
        return None
    series = "".join(sorted({re.escape(value.upper()) for value in g.asset_code_series}))
    low, high = g.asset_code_digits
    return _re(rf"([{series}])(\d{{{low},{high}}})")


def canonical_asset_code(value: Any, *, grammar: IdentifierGrammar | None = None) -> str | None:
    """``b 444#`` -> ``B444``; ``None`` when the text is not one asset code."""

    pattern = _asset_code_re(grammar)
    if pattern is None:
        return None
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).translate(_ASSET_CODE_FOLD)
    match = pattern.fullmatch(text.rstrip("#"))
    return f"{match.group(1).upper()}{int(match.group(2))}" if match else None


def asset_code_range(value: Any, *, grammar: IdentifierGrammar | None = None) -> list[str] | None:
    """``B401-405`` / ``B401~B405`` -> every code; ``None`` when not a bounded range of one series."""

    g = _g(grammar)
    pattern = _asset_code_re(g)
    if pattern is None:
        return None
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).translate(_ASSET_CODE_FOLD)
    parts = re.split(r"[-~至到]", text, maxsplit=1)
    if len(parts) != 2:
        return None
    head, tail = parts
    start = pattern.fullmatch(head.rstrip("#"))
    if start is None:
        return None
    tail = tail.rstrip("#")
    end_number = tail[1:] if tail[:1].upper() == start.group(1).upper() else tail
    if not end_number.isdigit():
        return None
    first, last = int(start.group(2)), int(end_number)
    if not 0 <= last - first <= g.asset_code_range_limit:
        return None
    return [f"{start.group(1).upper()}{number}" for number in range(first, last + 1)]


def asset_codes_in(text: Any, *, grammar: IdentifierGrammar | None = None) -> list[str]:
    """Every canonical asset code a free text names, in order, deduplicated.

    ``发出 B444# 与 C12、C13`` -> ``['B444', 'C12', 'C13']``; a code hiding in a
    longer token (``AB444``) names nothing.  Readers that scan evidence or
    source text for asset codes use this instead of a local ``[ABC]\\d`` regex,
    so the accepted series/digit shapes stay owned by the grammar.
    """

    pattern = _asset_code_re(_g(grammar))
    if pattern is None:
        return []
    normalized = unicodedata.normalize("NFKC", str(text or "")).translate(_ASSET_CODE_FOLD).upper()
    found: list[str] = []
    for match in re.finditer(rf"(?<![A-Z0-9]){pattern.pattern}(?:#)?(?![A-Z0-9])", normalized):
        code = f"{match.group(1).upper()}{int(match.group(2))}"
        if code not in found:
            found.append(code)
    return found


# -------------------------------------------------- return receipts / bank refs


def canonical_return_receipt(value: Any, *, grammar: IdentifierGrammar | None = None) -> str:
    """One return-case receipt/tracking number, canonical (empty stays empty).

    NFKC, upper case, every non-alphanumeric dropped; the first declared
    format caps the length.  Callers keep their own emptiness handling.
    """

    fmt = (_g(grammar).return_receipt_formats or (ReturnReceiptFormat(),))[0]
    text = _re(r"[^0-9A-Z]").sub("", unicodedata.normalize("NFKC", str(value or "")).upper())
    return text[: fmt.max_length]


def canonical_bank_reference(value: Any, *, grammar: IdentifierGrammar | None = None) -> str:
    """One bank transaction/acceptance reference, canonical (empty stays empty).

    NFKC, upper case, whitespace dropped (``-`` and other marks are identity
    and stay); the first declared format caps the length.
    """

    fmt = (_g(grammar).bank_reference_formats or (BankReferenceFormat(),))[0]
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).strip().upper())
    return text[: fmt.max_length]


# ------------------------------------------------------------ invoice numbers


def _invoice_format(
    allow_hyphen: bool, grammar: IdentifierGrammar | None
) -> InvoiceNumberFormat:
    g = _g(grammar)
    for item in g.invoice_formats:
        if item.allow_hyphen == allow_hyphen:
            return item
    return InvoiceNumberFormat(allow_hyphen=allow_hyphen)


def _clean_invoice_number(value: Any, fmt: InvoiceNumberFormat) -> str:
    charset = r"[^0-9A-Z-]" if fmt.allow_hyphen else r"[^0-9A-Z]"
    return _re(charset, 0).sub("", str(value or "").strip().upper())


def canonical_invoice_number(
    value: Any, *, allow_hyphen: bool = False, grammar: IdentifierGrammar | None = None
) -> str | None:
    """One invoice number in canonical form (upper case, foreign marks dropped).

    The declared format whose ``allow_hyphen`` matches the keyword supplies
    the length bounds; ``allow_hyphen=True`` also keeps ``-`` in the canonical
    form.  ``None`` when the result is shorter than the minimum (or longer
    than the maximum); the caller keeps its own error class and message.
    """

    fmt = _invoice_format(allow_hyphen, grammar)
    normalized = _clean_invoice_number(value, fmt)
    if len(normalized) < fmt.min_length:
        return None
    if fmt.max_length is not None and len(normalized) > fmt.max_length:
        return None
    return normalized


def find_invoice_numbers(
    text: Any, *, grammar: IdentifierGrammar | None = None
) -> list[str]:
    """Invoice numbers in free text, canonical and unique, in order of appearance.

    A candidate is a run of the invoice charset that is long enough for at
    least one declared format and carries at least one digit (a pure-letter
    run is a word, not an invoice number); it is canonicalized by the first
    declared format that accepts it.
    """

    g = _g(grammar)
    if not g.invoice_formats:
        return []
    minimum = min(item.min_length for item in g.invoice_formats)
    runs = _re(rf"(?<![0-9A-Z-])([0-9A-Z-]{{{minimum},}})(?![0-9A-Z-])")
    found: list[str] = []
    for match in runs.finditer(str(text or "")):
        run = match.group(1)
        if not any(char.isdigit() for char in run):
            continue
        for item in g.invoice_formats:
            canonical = canonical_invoice_number(run, allow_hyphen=item.allow_hyphen, grammar=g)
            if canonical is not None:
                if canonical not in found:
                    found.append(canonical)
                break
    return found
