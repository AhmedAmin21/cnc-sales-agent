"""Offline positive + negative verification for candidate/v1.4.7 Run 1 safe guards ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v147_part1_safe_guards.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import (
    CoreEngine,
    _detect_all_tool_holding_families,
    _extract_collet_slash_shorthand,
    _is_marble_dry_cutting_ask,
)
from src.schemas import (
    AmbiguousNumber,
    DialogDecision,
    ERPItemLive,
    LLMUsage,
    ReaderOutput,
    RequestedItemSpec,
    SessionState,
    WriterOutput,
)
from src.telemetry import TelemetryStore


class StubReader:
    def __init__(self, responses: Optional[List[ReaderOutput]] = None) -> None:
        self.responses = list(responses or [])
        self.calls = 0

    def read_with_usage(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[Sequence[Dict[str, str]]] = None,
    ) -> Tuple[ReaderOutput, float, LLMUsage]:
        self.calls += 1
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
        out = WriterOutput(
            bubbles=[f"[stub:{decision.dialog_rule_fired}|skill={decision.active_skill}]"],
            images=decision.images_to_attach,
        )
        return out, out.model_dump(), "passed", [], 1.0, LLMUsage()


class StubERP:
    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(
                    item_code=sku,
                    price_egp=275.0,
                    unreserved_stock=15.0,
                    in_stock=True,
                    image_url=f"https://erp.cncleaders.com/files/{sku}.jpg",
                )
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV147Part1SafeGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubReader, StubWriter]:
        r = StubReader(responses or [])
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v147_p1.sqlite3")
        eng = CoreEngine(
            reader=r,  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, r, w

    def test_1_collet_slash_shorthand_positive_and_negative_guard(self) -> None:
        # Positive helper checks
        self.assertEqual(_extract_collet_slash_shorthand("و عايز اعرف كولت مقاس 12 /32 سعره كام"), (12.0, "ER32"))
        self.assertEqual(_extract_collet_slash_shorthand("كولت 6/20"), (6.0, "ER20"))
        self.assertEqual(_extract_collet_slash_shorthand("كولت 8 / 25"), (8.0, "ER25"))
        # Negative guard: cutting-bit specs WITHOUT كولت/صامولة MUST NOT fire
        self.assertIsNone(_extract_collet_slash_shorthand("عاوز بنطة V45/15 كعب 12.7"))
        self.assertIsNone(_extract_collet_slash_shorthand("بنطة ALV90/16 كلادينج"))
        self.assertIsNone(_extract_collet_slash_shorthand("بنطة اندميل 6/20 كعب 6"))

        # End-to-end: even if Reader emits ambiguous_numbers=[12, 32] and empty items,
        # engine clears ambiguity and resolves live ER32 bore 12 with collets_and_nuts skill!
        eng, _, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    wants_price=True,
                    items=[],
                    ambiguous_numbers=[
                        AmbiguousNumber(raw_text="12 /32", values=[12.0, 32.0], candidate_meanings=["bore", "er"])
                    ],
                )
            ]
        )
        resp, _ = eng.run_turn("و عايز اعرف كولت مقاس 12 /32 سعره كام", session_id="s_slash_12_32")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w.decisions), 1)
        dec = w.decisions[0]
        self.assertEqual(dec.active_skill, "collets_and_nuts")
        self.assertEqual(dec.ambiguous_numbers, [])
        self.assertTrue(any(gl.family_code == "COLLET" and gl.er_series == "ER32" and gl.shank_d_mm == 12.0 for gl in dec.grouped_variants))

    def test_2_mixed_spanner_extraction_positive_and_negative_guard(self) -> None:
        msg = "يا باشا كان عندي بنطة منكم مكتوب عليها 6*22 اتنين سلاح كربيد ألماني بس ناسي اسمها، عندكم منها؟ وعايز معاها مفتاح ربط للصامولة."
        # Verify "مفتاح ربط للصامولة" detects SPANNER only (not spurious NUT!)
        fams = _detect_all_tool_holding_families(msg)
        self.assertIn("SPANNER", fams)
        self.assertNotIn("NUT", fams)

        # Simulate Reader returning ONLY the 6x22 carbide bit (omitting SPANNER)
        eng, _, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    is_existence_check=True,
                    items=[
                        RequestedItemSpec(
                            tool_material="C",
                            ced_mm=6.0,
                            cel_mm=22.0,
                            flutes=2,
                            field_sources={"tool_material": "explicit", "ced_mm": "explicit", "cel_mm": "explicit", "flutes": "explicit"},
                        )
                    ],
                )
            ]
        )
        resp, _ = eng.run_turn(msg, session_id="s_mixed_spanner")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w.decisions), 1)
        dec = w.decisions[0]
        shown_fams = {gl.family_code for gl in dec.grouped_variants}
        self.assertIn("SPANNER", shown_fams)
        self.assertNotIn("NUT", shown_fams)
        self.assertTrue(any(sku.startswith("SNW-") for sku in dec.verified_skus))

    def test_3_marble_dry_cutting_guard_positive_and_wet_negative_guard(self) -> None:
        # Positive: dry marble/granite blocks existence_check drill dump and returns verified wet-only notice
        eng_dry, _, w_dry = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    is_existence_check=True,
                    items=[RequestedItemSpec(workpiece="marble_granite", operation="drilling", field_sources={"workpiece": "explicit"})],
                )
            ]
        )
        r_dry, _ = eng_dry.run_turn(
            "عايز بنطة حفر على رخام وجرانيت، بس المكنة عندي معندهاش حوض مية، شغال ناشف",
            session_id="s_marble_dry",
        )
        self.assertTrue(r_dry.fast_path)
        self.assertEqual(r_dry.dialog_rule_fired, "marble_dry_cutting_guard_fast_path")
        self.assertEqual(len(w_dry.decisions), 0)
        self.assertIn("تبريد مية مستمر", r_dry.bubbles[0])
        self.assertIn("ناشف", r_dry.bubbles[0])
        self.assertNotIn("1.5", r_dry.bubbles[0])

        # Negative 1: wet marble/granite request MUST still search M&G_TOOL normally!
        self.assertFalse(_is_marble_dry_cutting_ask("عايز بنطة حفر على رخام وجرانيت 6 مم بمية", [], {}))
        eng_wet, _, w_wet = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            workpiece="marble_granite",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            field_sources={"workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        r_wet, _ = eng_wet.run_turn("عايز بنطة حفر على رخام وجرانيت 6 مم بمية", session_id="s_marble_wet")
        self.assertEqual(r_wet.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w_wet.decisions), 1)
        self.assertTrue(any(gl.family_code == "M&G_TOOL" for gl in w_wet.decisions[0].grouped_variants))

        # Negative 2: dry plastic ("بلاستيك ناشف") MUST NOT trigger marble dry guard
        self.assertFalse(_is_marble_dry_cutting_ask("عاوز بنطة احفر بيها في بلاستيك ناشف", [], {}))

    def test_4_cladding_90_prioritizes_alv_with_t2_flat_tip_fact(self) -> None:
        msg = "شغال في كلادينج وعايز بنطة تفريز عشان أتني اللوح زاوية قايمة 90 درجة، بس ميكونش الحرف حاد عشان الألومنيوم ميشقش."
        # Even if Reader outputs generic V family and recommendation_incomplete
        eng, _, w = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[
                        RequestedItemSpec(
                            family_code="V",
                            workpiece="cladding",
                            angle_deg=90.0,
                            field_sources={"family_code": "inferred", "workpiece": "explicit", "angle_deg": "explicit"},
                        )
                    ],
                )
            ]
        )
        resp, _ = eng.run_turn(msg, session_id="s_cladding_90")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w.decisions), 1)
        dec = w.decisions[0]
        self.assertIn("CW-101933", dec.verified_skus)
        self.assertTrue(all(gl.family_code == "ALV" for gl in dec.grouped_variants))
        self.assertIsNotNone(dec.short_fact_ar)
        assert dec.short_fact_ar is not None
        self.assertIn("T2", dec.short_fact_ar)
        self.assertIn("2 مم", dec.short_fact_ar)

    def test_5_product_followup_qa_carries_confirmed_workpiece(self) -> None:
        eng, _, w = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="wood", operation="cutting", field_sources={"workpiece": "explicit", "operation": "explicit"})],
                ),
                ReaderOutput(intent="product_followup"),
            ]
        )
        _, st1 = eng.run_turn("عاوز حاجة أقطع بيها خشب طبيعي", session_id="s_wp_qa")
        r2, _ = eng.run_turn("البنط الصلب دي كويسة؟", session_id="s_wp_qa", state=st1)
        self.assertEqual(r2.dialog_rule_fired, "product_followup_qa_no_relist")
        qa_dec = w.decisions[-1]
        self.assertEqual(qa_dec.already_confirmed_specs.get("workpiece"), "wood")
        assert qa_dec.followup_context is not None
        self.assertEqual(qa_dec.followup_context.get("confirmed_workpiece"), "wood")

    def test_6_cutting_bit_skill_none_and_safety_stop_intact(self) -> None:
        # Safety stop still $0.00 Pre-Reader Fast-Path
        eng_s, r_s, w_s = self._make_engine([])
        rs, _ = eng_s.run_turn("البنطة بتطلع دخان وشرار جامد", session_id="s_safe_intact")
        self.assertTrue(rs.fast_path)
        self.assertEqual(rs.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertEqual(r_s.calls, 0)
        self.assertEqual(len(w_s.decisions), 0)

        # Standard cutting bit keeps skill=None
        eng_c, _, w_c = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="EM",
                            workpiece="mdf",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            cel_mm=22.0,
                            field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit", "cel_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        rc, _ = eng_c.run_turn("عايز بنطة قطع 6 مم كعب 6 سلاح 22 للـ MDF", session_id="s_cut_intact")
        self.assertEqual(rc.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(w_c.decisions[0].active_skill)


if __name__ == "__main__":
    unittest.main()
