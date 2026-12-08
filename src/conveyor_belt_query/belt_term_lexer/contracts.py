"""Public contracts for conveyor belt query lexical cleaning and offset tracking."""

from __future__ import annotations

from dataclasses import dataclass, field


FULLWIDTH_PUNCT_TRANSLATION = {
    "，": ",",
    "。": ".",
    "：": ":",
    "；": ";",
    "（": "(",
    "）": ")",
    "【": "[",
    "】": "]",
    "／": "/",
    "－": "-",
    "＋": "+",
    "×": "*",
    "　": " ",
}

TOKEN_KIND_SPEC_CODE = "SPEC_CODE"
TOKEN_KIND_STRENGTH = "STRENGTH"
TOKEN_KIND_COVER_THICK = "COVER_THICK"
TOKEN_KIND_PLY_COUNT = "PLY_COUNT"
TOKEN_KIND_STANDARD = "STANDARD"
TOKEN_KIND_RESISTANCE = "RESISTANCE"
TOKEN_KIND_DOMAIN_CJK = "DOMAIN_CJK"
TOKEN_KIND_UNIT = "UNIT"
TOKEN_KIND_WORD = "WORD"
TOKEN_KIND_SYMBOL = "SYMBOL"


@dataclass(frozen=True)
class RemovedControlSpan:
    """Records a stripped BOM or Unicode Cf/control character span in raw input."""

    codepoint: str
    category: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int


@dataclass(frozen=True)
class BeltToken:
    """Normalized lexical token anchored to exact character and UTF-8 byte spans."""

    text: str
    canonical_form: str
    token_kind: str
    raw_slice: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int

    def verify_alignment(self, raw_query: str) -> bool:
        """Verify that raw_slice matches both char indices and UTF-8 byte offsets."""
        raw_bytes = raw_query.encode("utf-8")
        char_slice = raw_query[self.char_start : self.char_end]
        byte_slice = raw_bytes[self.byte_start : self.byte_end].decode("utf-8")
        return char_slice == self.raw_slice and byte_slice == self.raw_slice


@dataclass(frozen=True)
class LexedBeltQuery:
    """Full lexical result preserving normalized query, tokens, and stripped control spans."""

    raw_query: str
    normalized_query: str
    tokens: tuple[BeltToken, ...] = field(default_factory=tuple)
    removed_controls: tuple[RemovedControlSpan, ...] = field(default_factory=tuple)
    had_bom: bool = False
    had_cf_controls: bool = False
    had_nfkc_changes: bool = False

    def slice_token_from_raw(self, index: int) -> str:
        """Slice original raw query using the indexed token's character bounds."""
        tok = self.tokens[index]
        return self.raw_query[tok.char_start : tok.char_end]

    def slice_token_bytes_from_raw(self, index: int) -> str:
        """Slice original UTF-8 bytes using the indexed token's byte bounds."""
        tok = self.tokens[index]
        raw_bytes = self.raw_query.encode("utf-8")
        return raw_bytes[tok.byte_start : tok.byte_end].decode("utf-8")
