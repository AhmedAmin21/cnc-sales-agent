"""Offline verification for candidate/v1.4.2 collets_and_nuts skill & tool-holding routing ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v142_collets.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine, _extract_er_series
from src.schemas import (
    DialogDecision,
    ERPItemLive,
    LLMUsage,
    ReaderOutput,
    RequestedItemSpec,
    SessionState,
    WriterOutput,
)
from src.skills import load_skill_text
from src.telemetry import TelemetryStore


class StubReader:
    def __init__(self, responses: Optional[List[ReaderOutput]] = None) -> None:
        self.responses = list(responses or [])

    def read_with_usage(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[Sequence[Dict[str, str]]] = None,
    ) -> Tuple[ReaderOutput, float, LLMUsage]:
        return self.responses.pop(0), 1.0, LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15, cost_usd=0.0)


class StubWriter:
    def __init__(self) -> None:
        self.decisions: List[DialogDecision] = []

    def write_checked(
        self,
        *,
        user_message: str,
        decision: DialogDecision,
        commercial_stage: str = "inquiry",
    ) -> Tuple[WriterOutput, Dict[str, Any], str, List[str], float, LLMUsage]:
        self.decisions.append(decision)
        out = WriterOutput(bubbles=[f"[stub:{decision.dialog_rule_fired}|skill={decision.active_skill}]"])
        return out, out.model_dump(), "passed", [], 1.0, LLMUsage()


class StubERP:
    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(item_code=sku, price_egp=195.0, unreserved_stock=12.0, in_stock=True)
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV142Collets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v142.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_1_er_series_extraction_and_catalog_filtering(self) -> None:
        # Skill file loads cleanly
        txt = load_skill_text("collets_and_nuts")
        self.assertIsNotNone(txt)
        assert txt is not None
        self.assertIn("0.008", txt)

        # Latin + Arabic + spaced/hyphenated variants
        self.assertEqual(_extract_er_series("عاوز كولت ER20 مقاس 6 مم"), "ER20")
        self.assertEqual(_extract_er_series("صامولة er-25"), "ER25")
        self.assertEqual(_extract_er_series("كولت ER 32"), "ER32")
        self.assertEqual(_extract_er_series("عندكم إي آر ٢٠؟"), "ER20")
        self.assertEqual(_extract_er_series("اي ار 16"), "ER16")
        self.assertIsNone(_extract_er_series("عاوز بنطة 6 مم"))

        # COLLET lookup filters strictly to ER20, normalizes ced_mm -> shank_d_mm, and attaches collets_and_nuts skill
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="COLLET",
                            ced_mm=6.0,
                            field_sources={"family_code": "explicit", "ced_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        resp, st = eng.run_turn("عاوز كولت ER20 مقاس 6 مم", session_id="s_col20")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        assert st.confirmed_specs is not None
        self.assertEqual(st.confirmed_specs.er_series, "ER20")
        self.assertEqual(st.confirmed_specs.shank_d_mm, 6.0)
        dec = w.decisions[-1]
        self.assertEqual(dec.active_skill, "collets_and_nuts")
        self.assertTrue(len(dec.grouped_variants) >= 1)
        self.assertTrue(all(gl.er_series == "ER20" for gl in dec.grouped_variants))
        self.assertTrue(any("ER20" in gl.group_label_ar for gl in dec.grouped_variants))

        # EXT_HOLDER lookup filters strictly to ER20 (does NOT leak 20 into ced_mm or trap in existence_check)
        eng_ext, w_ext = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    is_existence_check=True,
                    items=[RequestedItemSpec(family_code="EXT_HOLDER", ced_mm=20.0)],
                )
            ]
        )
        r_ext, _ = eng_ext.run_turn("عندكم وصلة تطويلة سبندل ER20؟", session_id="s_ext20")
        self.assertEqual(r_ext.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(w_ext.decisions[-1].active_skill, "collets_and_nuts")
        self.assertTrue(all(gl.er_series == "ER20" for gl in w_ext.decisions[-1].grouped_variants))

    def test_2_nut_direct_pricing_not_trapped_in_existence_check(self) -> None:
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    is_existence_check=True,
                    wants_price=True,
                    items=[RequestedItemSpec(family_code="NUT")],
                )
            ]
        )
        resp, st = eng.run_turn("عندكم صامولة ER25 وسعرها كام؟", session_id="s_nut25")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertNotEqual(resp.dialog_rule_fired, "existence_check_brief_confirmation")
        self.assertEqual(w.decisions[-1].active_skill, "collets_and_nuts")
        self.assertTrue(len(resp.verified_prices) >= 1)
        self.assertTrue(all(gl.er_series == "ER25" for gl in w.decisions[-1].grouped_variants))
        assert st.confirmed_specs is not None
        self.assertEqual(st.confirmed_specs.er_series, "ER25")

    def test_3_technical_collet_qa_no_random_sku_dump(self) -> None:
        # (a) 0.008 vs normal comparison
        eng1, w1 = self._make_engine([ReaderOutput(intent="company_info", items=[])])
        r1, _ = eng1.run_turn("إيه الفرق بين الكولت العادي والكولت الدقة 0.008؟", session_id="s_qa008")
        self.assertFalse(r1.fast_path)
        self.assertEqual(r1.dialog_rule_fired, "collet_technical_qa_writer")
        self.assertEqual(w1.decisions[-1].active_skill, "collets_and_nuts")
        self.assertEqual(w1.decisions[-1].grouped_variants, [])
        self.assertEqual(r1.verified_prices, [])

        # (b) 6 mm vs 6.35 mm metric/inch safety question
        eng2, w2 = self._make_engine(
            [
                ReaderOutput(
                    intent="troubleshooting",
                    items=[RequestedItemSpec(family_code="COLLET", shank_d_mm=6.35)],
                )
            ]
        )
        r2, _ = eng2.run_turn("عندي بنطة كعب 6 مم ينفع أركبها على كولت 6.35؟", session_id="s_qa635")
        self.assertFalse(r2.fast_path)
        self.assertEqual(r2.dialog_rule_fired, "collet_technical_qa_writer")
        self.assertEqual(w2.decisions[-1].active_skill, "collets_and_nuts")
        self.assertEqual(w2.decisions[-1].grouped_variants, [])
        self.assertEqual(r2.verified_prices, [])

    def test_4_cutting_bit_turns_keep_skill_none(self) -> None:
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="aluminum",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        r, _ = eng.run_turn("عاوز بنطة ألومنيوم 6 مم كعب 6", session_id="s_cut_bit")
        self.assertEqual(r.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(w.decisions[-1].active_skill)

    def test_5_reader_misclassification_override_for_nut_and_ext_holder(self) -> None:
        # (a) Reader misclassifies "عندكم صامولة ER25 وسعرها كام؟" as COLLET -> overridden to NUT!
        eng1, w1 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    wants_price=True,
                    items=[RequestedItemSpec(family_code="COLLET", field_sources={"family_code": "explicit"})],
                )
            ]
        )
        r1, _ = eng1.run_turn("عندكم صامولة ER25 وسعرها كام؟", session_id="s_nut_ov")
        self.assertEqual(r1.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(w1.decisions[-1].active_skill, "collets_and_nuts")
        self.assertTrue(len(w1.decisions[-1].grouped_variants) >= 1)
        self.assertTrue(all(gl.family_code == "NUT" and gl.er_series == "ER25" for gl in w1.decisions[-1].grouped_variants))

        # (b) Reader misclassifies "عندكم وصلة تطويلة سبندل ER20؟" as EM/OTHER -> overridden to EXT_HOLDER!
        eng2, w2 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    is_existence_check=True,
                    items=[RequestedItemSpec(family_code="EM", ced_mm=20.0)],
                )
            ]
        )
        r2, _ = eng2.run_turn("عندكم وصلة تطويلة سبندل ER20؟", session_id="s_ext_ov")
        self.assertEqual(r2.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(w2.decisions[-1].active_skill, "collets_and_nuts")
        self.assertTrue(len(w2.decisions[-1].grouped_variants) >= 1)
        self.assertTrue(all(gl.family_code == "EXT_HOLDER" and gl.er_series == "ER20" for gl in w2.decisions[-1].grouped_variants))

        # (c) Cutting bit mentioning a nut/collet in passing is NOT overridden!
        eng3, w3 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(family_code="EM", ced_mm=6.0, shank_d_mm=6.0, field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"})],
                )
            ]
        )
        r3, _ = eng3.run_turn("عاوز بنطة 6 مم كعب 6 تركب على صامولة ER20", session_id="s_bit_pass")
        self.assertEqual(r3.dialog_rule_fired, "smart_grouped_products")
        self.assertTrue(all(gl.family_code != "NUT" for gl in w3.decisions[-1].grouped_variants))


if __name__ == "__main__":
    unittest.main()
