"""Lexical cleaner for coal mine conveyor belt queries with exact char/byte alignment."""

from __future__ import annotations

import re
import unicodedata

from conveyor_belt_query.belt_term_lexer.contracts import (
    FULLWIDTH_PUNCT_TRANSLATION,
    TOKEN_KIND_COVER_THICK,
    TOKEN_KIND_DOMAIN_CJK,
    TOKEN_KIND_PLY_COUNT,
    TOKEN_KIND_RESISTANCE,
    TOKEN_KIND_SPEC_CODE,
    TOKEN_KIND_STANDARD,
    TOKEN_KIND_STRENGTH,
    TOKEN_KIND_SYMBOL,
    TOKEN_KIND_UNIT,
    TOKEN_KIND_WORD,
    BeltToken,
    LexedBeltQuery,
    RemovedControlSpan,
)

_SPEC_TOKEN_RE = re.compile(
    r"(?:"
    r"(?:ST|EP|NN|CC|PVG|PVC)(?:[/-]?[A-Z])?\d{2,4}(?:\*\d{1,2}|x\d{1,2})?"
    r"|(?:MT/?T?\s?(?:914|668|113)|GB/?T?\s?7984)"
    r"|\d+(?:\.\d+)?\+\d+(?:\.\d+)?(?:mm)?"
    r"|\d+层"
    r"|\d+(?:\.\d+)?(?:kN/mm|N/mm|MPa|mm|Ω|ohm)"
    r"|\d+(?:\.\d+)?e\d+"
    r"|10\^\d+"
    r"|[A-Za-z\u00c0-\u024f0-9]+(?:[/-][A-Za-z\u00c0-\u024f0-9]+)*"
    r"|[\u4e00-\u9fff]+"
    r"|[^\s]"
    r")",
    re.IGNORECASE,
)

_RESISTANCE_RE = re.compile(r"^(?:\d+(?:\.\d+)?e\d+|10\^\d+|\d+(?:\.\d+)?(?:Ω|ohm))$", re.IGNORECASE)
_COVER_RE = re.compile(r"^\d+(?:\.\d+)?\+\d+(?:\.\d+)?(?:mm)?$", re.IGNORECASE)
_PLY_RE = re.compile(r"^\d+层$")
_STANDARD_RE = re.compile(r"^(?:MT/?T?\s?(?:914|668|113)|GB/?T?\s?7984)$", re.IGNORECASE)
_SPEC_CODE_RE = re.compile(r"^(?:ST|EP|NN|CC|PVG|PVC)(?:[/-]?[A-Z])?\d{2,4}", re.IGNORECASE)
_STRENGTH_RE = re.compile(r"^\d+(?:\.\d+)?(?:kN/mm|N/mm|MPa)$", re.IGNORECASE)
_UNIT_RE = re.compile(r"^\d+(?:\.\d+)?mm$", re.IGNORECASE)


def _build_utf8_byte_prefix(text: str) -> list[int]:
    """Compute cumulative UTF-8 byte offsets for every codepoint index in text."""
    offsets = [0]
    acc = 0
    for ch in text:
        acc += len(ch.encode("utf-8"))
        offsets.append(acc)
    return offsets


def _classify_token(text: str) -> str:
    if _STANDARD_RE.match(text):
        return TOKEN_KIND_STANDARD
    if _SPEC_CODE_RE.match(text):
        return TOKEN_KIND_SPEC_CODE
    if _COVER_RE.match(text):
        return TOKEN_KIND_COVER_THICK
    if _PLY_RE.match(text):
        return TOKEN_KIND_PLY_COUNT
    if _RESISTANCE_RE.match(text):
        return TOKEN_KIND_RESISTANCE
    if _STRENGTH_RE.match(text):
        return TOKEN_KIND_STRENGTH
    if _UNIT_RE.match(text):
        return TOKEN_KIND_UNIT
    if all("\u4e00" <= ch <= "\u9fff" for ch in text):
        return TOKEN_KIND_DOMAIN_CJK
    if len(text) == 1 and not text.isalnum():
        return TOKEN_KIND_SYMBOL
    return TOKEN_KIND_WORD


class BeltTermLexer:
    """Normalizes dirty underground queries while preserving exact char & byte spans."""

    def lex(self, raw_query: str) -> LexedBeltQuery:
        """Clean BOM/Cf/fullwidth characters and tokenize with exact original offsets."""
        if not isinstance(raw_query, str):
            raise TypeError("raw_query must be a string")

        byte_prefix = _build_utf8_byte_prefix(raw_query)
        norm_chars: list[str] = []
        char_spans: list[tuple[int, int]] = []
        removed: list[RemovedControlSpan] = []
        had_bom = False
        had_cf = False
        had_nfkc = False

        idx = 0
        total_len = len(raw_query)
        while idx < total_len:
            ch = raw_query[idx]
            cat = unicodedata.category(ch)

            if cat == "Cf" or (cat == "Cc" and ch not in ("\t", "\n", "\r")):
                if ch == "\ufeff":
                    had_bom = True
                if cat == "Cf":
                    had_cf = True
                removed.append(
                    RemovedControlSpan(
                        codepoint=f"U+{ord(ch):04X}",
                        category=cat,
                        char_start=idx,
                        char_end=idx + 1,
                        byte_start=byte_prefix[idx],
                        byte_end=byte_prefix[idx + 1],
                    )
                )
                idx += 1
                continue

            # Group a base character with any trailing combining marks so NFKC composes cleanly.
            end_idx = idx + 1
            while end_idx < total_len and unicodedata.category(raw_query[end_idx]) in ("Mn", "Mc", "Me"):
                end_idx += 1

            cluster = raw_query[idx:end_idx]
            mapped = FULLWIDTH_PUNCT_TRANSLATION.get(cluster, cluster)
            nfkc_cluster = unicodedata.normalize("NFKC", mapped)
            if nfkc_cluster != cluster:
                had_nfkc = True

            # Collapse tabs/newlines inside normalized stream to single space while preserving spans.
            if nfkc_cluster in ("\t", "\n", "\r"):
                nfkc_cluster = " "

            for out_ch in nfkc_cluster:
                norm_chars.append(out_ch)
                char_spans.append((idx, end_idx))

            idx = end_idx

        norm_stream = "".join(norm_chars)

        # Build whitespace-collapsed normalized_query for readability, while matching tokens on norm_stream.
        tokens: list[BeltToken] = []
        for match in _SPEC_TOKEN_RE.finditer(norm_stream):
            m_start, m_end = match.span()
            tok_text = match.group(0)
            orig_start = char_spans[m_start][0]
            orig_end = char_spans[m_end - 1][1]
            raw_slice = raw_query[orig_start:orig_end]
            tokens.append(
                BeltToken(
                    text=tok_text,
                    canonical_form=tok_text.upper() if tok_text.isascii() else tok_text,
                    token_kind=_classify_token(tok_text),
                    raw_slice=raw_slice,
                    char_start=orig_start,
                    char_end=orig_end,
                    byte_start=byte_prefix[orig_start],
                    byte_end=byte_prefix[orig_end],
                )
            )

        normalized_query = " ".join(tok.text for tok in tokens)
        return LexedBeltQuery(
            raw_query=raw_query,
            normalized_query=normalized_query,
            tokens=tuple(tokens),
            removed_controls=tuple(removed),
            had_bom=had_bom,
            had_cf_controls=had_cf,
            had_nfkc_changes=had_nfkc,
        )
