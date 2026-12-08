"""Unit tests for belt_term_lexer lexical cleaning and exact char/byte offset alignment."""

from __future__ import annotations

import unittest

from conveyor_belt_query.belt_term_lexer import BeltTermLexer


class TestBeltTermLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = BeltTermLexer()

    def test_bom_cf_and_emoji_byte_alignment(self) -> None:
        raw = "\ufeff６层\u200bＮＮ２００\u200d阻燃输送带 6+4㎜ 🔥井下"
        res = self.lexer.lex(raw)
        self.assertTrue(res.had_bom)
        self.assertTrue(res.had_cf_controls)
        self.assertTrue(res.had_nfkc_changes)
        self.assertEqual(res.tokens[0].text, "6层")
        self.assertEqual(res.tokens[1].text, "NN200")
        self.assertEqual(res.tokens[3].text, "6+4mm")
        for idx, tok in enumerate(res.tokens):
            self.assertTrue(tok.verify_alignment(raw), f"Token {idx} misaligned: {tok}")
            self.assertEqual(res.slice_token_from_raw(idx), tok.raw_slice)
            self.assertEqual(res.slice_token_bytes_from_raw(idx), tok.raw_slice)

    def test_zero_width_inside_spec_code_preserves_original_span(self) -> None:
        raw = "ST\u200b2500 钢丝带 上8下6"
        res = self.lexer.lex(raw)
        self.assertEqual(res.tokens[0].text, "ST2500")
        self.assertEqual(res.tokens[0].raw_slice, "ST\u200b2500")
        self.assertEqual(res.tokens[0].char_start, 0)
        self.assertEqual(res.tokens[0].char_end, 7)
        self.assertEqual(res.tokens[0].byte_start, 0)
        self.assertEqual(res.tokens[0].byte_end, 9)
        self.assertTrue(res.tokens[0].verify_alignment(raw))

    def test_combining_diacritic_and_compatibility_symbols(self) -> None:
        raw = "cafe\u0301 5层EP300 10\u2060MPa ㎫"
        res = self.lexer.lex(raw)
        self.assertEqual(res.tokens[0].text, "café")
        self.assertEqual(res.tokens[0].raw_slice, "cafe\u0301")
        for tok in res.tokens:
            self.assertTrue(tok.verify_alignment(raw))

    def test_fullwidth_punctuation_and_mixed_whitespace(self) -> None:
        raw = "　EP300×5／MT914\t（井下）\n"
        res = self.lexer.lex(raw)
        texts = [t.text for t in res.tokens]
        self.assertIn("EP300*5", texts)
        self.assertIn("MT914", texts)
        for tok in res.tokens:
            self.assertTrue(tok.verify_alignment(raw))

    def test_removed_controls_records_exact_spans(self) -> None:
        raw = "\ufeffAB\u200bCD\u200d"
        res = self.lexer.lex(raw)
        self.assertEqual(len(res.removed_controls), 3)
        self.assertEqual(res.removed_controls[0].codepoint, "U+FEFF")
        self.assertEqual(res.removed_controls[1].byte_start, 5)
        self.assertEqual(res.removed_controls[1].byte_end, 8)
        self.assertEqual(res.tokens[0].text, "ABCD")

    def test_empty_and_type_error_handling(self) -> None:
        empty_res = self.lexer.lex("\ufeff\u200b   ")
        self.assertEqual(empty_res.normalized_query, "")
        self.assertEqual(empty_res.tokens, ())
        with self.assertRaises(TypeError):
            self.lexer.lex(123)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
