"""Offline positive + negative verification for candidate/v1.4.6 ($0.00 LLM spend).

Covers:
- Root 1: Unified Fast-Path Precedence Guard (multi-item add-ons, comparison repeat loop,
  workshop service vs chitchat, decorative profile browse vs cutting-bit browse, quotation hijack).
- Root 2: Cart Completeness Invariant, Mixed Collet+Nut override fix, collet bore inference
  ("يركب عليها"), and multi-bore collet missing ER (WA_R01).
- Negative (non-regression) tests ensuring fast-paths & skill=None invariants stay intact.

Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v146_routing_and_cart.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine
from src.schemas import (
    DialogDecision,
    DisplayedProduct,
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

    def read_with_usage(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[Sequence[Dict[str, str]]] = None,
    ) -> Tuple[ReaderOutput, float, LLMUsage]:
        return (
            self.responses.pop(0),
            1.0,
            LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15, cost_usd=0.0),
        )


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
    PRICE_MAP: Dict[str, float] = {
        "C-101962": 665.0,
        "C-102840": 850.0,
        "C-102529": 990.0,
        "ERC-102269": 465.0,
        "ERC-100142": 225.0,
        "ERHN-100115": 350.0,
        "ERHN-100127": 210.0,
        "ERSN-102815": 190.0,
        "ERC-100149": 280.0,
    }

    def fetch_items_live(
        self, item_codes: Sequence[str]
    ) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(
                    item_code=sku,
                    price_egp=self.PRICE_MAP.get(sku, 350.0),
                    unreserved_stock=20.0,
                    in_stock=True,
                )
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV146RoutingAndCart(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(
        self, responses: Optional[List[ReaderOutput]] = None
    ) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v146.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    # ------------------------------------------------------------------
    # POSITIVE TESTS (Root 1 + Root 2)
    # ------------------------------------------------------------------

    def test_pos_1_wa_op57h8m_t4_and_t5_mixed_addon_and_collet_nut(self) -> None:
        """wa_op57h8m T4 & T5: confirming bit + adding collet 6mm & ER20 nut preserves ALL items; T5 never hijacked to quotation."""
        st = SessionState(
            session_id="s_op57",
            active_intent="direct_product",
            confirmed_specs=RequestedItemSpec(
                family_code="SEM",
                tool_material="C",
                workpiece="MDF",
                operation="cutting",
                ced_mm=6.0,
                shank_d_mm=6.0,
                cel_mm=28.0,
                board_thickness_mm=18.0,
            ),
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="C-101962",
                    item_name="C-SEM6-2F-D6-60-28-CH",
                    family_code="SEM",
                    family_name_ar="بنطة قطع سن عدل كربيد",
                    material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 28.0, "family_code": "SEM"},
                    price_egp=665.0,
                    available_qty=15.0,
                )
            ],
        )

        # Simulate the exact Reader behavior from trace #273 (T4) and #274 (T5) where NUT mis-tagged collet
        t4_reader = ReaderOutput(
            intent="product_followup",
            quantity=2,
            referenced_displayed_positions=[1],
            items=[
                RequestedItemSpec(
                    family_code="SEM",
                    ced_mm=6.0,
                    shank_d_mm=6.0,
                    cel_mm=28.0,
                    quantity=2,
                    field_sources={"cel_mm": "explicit", "quantity": "explicit"},
                ),
                RequestedItemSpec(
                    family_code="NUT",  # Deliberately misclassified by Reader!
                    ced_mm=6.0,
                    er_series="ER20",
                    field_sources={"family_code": "explicit", "ced_mm": "explicit", "er_series": "explicit"},
                ),
                RequestedItemSpec(
                    family_code="NUT",
                    er_series="ER20",
                    field_sources={"family_code": "explicit", "er_series": "explicit"},
                ),
            ],
        )
        t5_reader = ReaderOutput(
            intent="quotation_request",  # Deliberate Reader hijack from trace #274!
            wants_price=True,
            items=[
                RequestedItemSpec(
                    family_code="NUT",  # Deliberately misclassified!
                    ced_mm=6.0,
                    er_series="ER20",
                    field_sources={"family_code": "explicit", "ced_mm": "explicit", "er_series": "explicit"},
                ),
                RequestedItemSpec(
                    family_code="NUT",
                    brand_or_alloy="ER20",
                    er_series="ER20",
                    field_sources={"family_code": "explicit", "brand_or_alloy": "explicit", "er_series": "explicit"},
                ),
            ],
        )

        eng, w = self._make_engine([t4_reader, t5_reader])

        # T4: mixed confirmed bit + collet 6mm + ER20 nut
        r4, st4 = eng.run_turn(
            "مااشي هاخد 2 من كعب 6 سلاح 28 وزودلي معاهم كولت 6 ملي وصامولة ER20 عشان الصامولة اللي عندي باظت.",
            session_id="s_op57",
            state=st,
        )
        self.assertEqual(r4.dialog_rule_fired, "mixed_confirmed_and_addon_writer")
        dec4 = w.decisions[-1]
        self.assertEqual(dec4.active_skill, "collets_and_nuts")
        fams4 = {gl.family_code for gl in dec4.grouped_variants}
        self.assertIn("SEM", fams4)
        self.assertIn("COLLET", fams4)
        self.assertIn("NUT", fams4)
        # Confirmed bit unit price (665) & line total (1330) + collet + nut prices all verified!
        self.assertIn(665.0, dec4.verified_prices)
        self.assertIn(1330.0, dec4.verified_prices)
        collet_gls = [gl for gl in dec4.grouped_variants if gl.family_code == "COLLET"]
        self.assertTrue(all(gl.er_series == "ER20" and gl.shank_d_mm == 6.0 for gl in collet_gls))
        nut_gls = [gl for gl in dec4.grouped_variants if gl.family_code == "NUT"]
        self.assertTrue(all(gl.er_series == "ER20" for gl in nut_gls))

        # T5: availability/price follow-up MUST NOT be hijacked by quotation_collect_customer_info!
        r5, st5 = eng.run_turn(
            "عندك كولت 6 ملي وصامولة er20",
            session_id="s_op57",
            state=st4,
        )
        self.assertNotEqual(r5.dialog_rule_fired, "quotation_collect_customer_info")
        self.assertNotEqual(r5.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        self.assertEqual(r5.dialog_rule_fired, "smart_grouped_products")
        dec5 = w.decisions[-1]
        self.assertEqual(dec5.active_skill, "collets_and_nuts")
        fams5 = {gl.family_code for gl in dec5.grouped_variants}
        self.assertIn("COLLET", fams5)
        self.assertIn("NUT", fams5)

        # T5b: Even if Reader classifies "عندك كولت 6 ملي وصامولة er20" as product_followup after T4 showed
        # both COLLET & NUT, multi-family guard MUST block displayed_reference_resolved_fast_path so NUT is never dropped!
        eng5b, w5b = self._make_engine(
            [
                ReaderOutput(
                    intent="product_followup",
                    wants_price=True,
                    items=[
                        RequestedItemSpec(family_code="COLLET", shank_d_mm=6.0, er_series="ER20", field_sources={"family_code": "explicit", "shank_d_mm": "explicit", "er_series": "explicit"}),
                        RequestedItemSpec(family_code="NUT", er_series="ER20", field_sources={"family_code": "explicit", "er_series": "explicit"}),
                    ],
                )
            ]
        )
        r5b, _ = eng5b.run_turn("عندك كولت 6 ملي وصامولة er20", session_id="s_op57b", state=st4)
        self.assertEqual(r5b.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(w5b.decisions[-1].active_skill, "collets_and_nuts")
        fams5b = {gl.family_code for gl in w5b.decisions[-1].grouped_variants}
        self.assertIn("COLLET", fams5b)
        self.assertIn("NUT", fams5b)

    def test_pos_2_wa_v6m3bg5_t4_and_t5_bore_inference_and_comparison(self) -> None:
        """wa_v6m3bg5 T4 & T5: infers 8mm bore for ER25 collet from confirmed bit AND T5 explains 850 vs 990 difference."""
        st = SessionState(
            session_id="s_v6m3",
            active_intent="direct_product",
            confirmed_specs=RequestedItemSpec(
                family_code="SEM",
                tool_material="C",
                workpiece="MDF",
                operation="cutting",
                ced_mm=8.0,
                shank_d_mm=8.0,
                board_thickness_mm=25.0,
            ),
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="C-102840",
                    item_name="C-SEM8-2F-D8-60-32-CH",
                    family_code="SEM",
                    family_name_ar="بنطة قطع سن عدل كربيد",
                    material_code="C",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 32.0, "oal_mm": 60.0, "flutes": 2, "family_code": "SEM"},
                    price_egp=850.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=2,
                    sku="C-102529",
                    item_name="C-SEM8-2F-D8-60-32-R",
                    family_code="SEM",
                    family_name_ar="بنطة قطع سن عدل كربيد",
                    material_code="C",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 32.0, "oal_mm": 60.0, "flutes": 2, "family_code": "SEM"},
                    price_egp=990.0,
                    available_qty=10.0,
                ),
            ],
        )

        # Simulate trace #289 (T4) and #290 (T5, with stale carried-over qty=2!)
        t4_reader = ReaderOutput(
            intent="product_followup",
            quantity=2,
            referenced_attributes={"cel_mm": 32},
            items=[
                RequestedItemSpec(
                    family_code="SEM",
                    ced_mm=8.0,
                    shank_d_mm=8.0,
                    cel_mm=32.0,
                    quantity=2,
                    field_sources={"cel_mm": "explicit", "quantity": "explicit"},
                ),
                RequestedItemSpec(
                    family_code="COLLET",
                    er_series="ER25",
                    exact_sku="ER25",  # Fake non-catalog SKU from trace #289!
                    field_sources={"family_code": "explicit", "er_series": "explicit", "exact_sku": "explicit"},
                ),
            ],
        )
        t5_reader = ReaderOutput(
            intent="product_followup",
            quantity=2,  # Stale carried-over quantity from T4!
            referenced_displayed_positions=[1, 2],
            items=[
                RequestedItemSpec(
                    family_code="SEM",
                    ced_mm=8.0,
                    shank_d_mm=8.0,
                    cel_mm=32.0,
                    quantity=2,
                    exact_sku="C-102840",
                    field_sources={"quantity": "context"},
                ),
                RequestedItemSpec(
                    family_code="SEM",
                    ced_mm=8.0,
                    shank_d_mm=8.0,
                    cel_mm=32.0,
                    quantity=2,
                    exact_sku="C-102529",
                    field_sources={"quantity": "context"},
                ),
            ],
        )

        eng, w = self._make_engine([t4_reader, t5_reader])

        # T4: preserves 850 & 990 bits AND resolves ER25 8mm collet via bore inference
        r4, st4 = eng.run_turn(
            "ماشي هاخد سلاح 32 و ابعتلي 2 منها وكولت ER25 يركب عليها",
            session_id="s_v6m3",
            state=st,
        )
        self.assertEqual(r4.dialog_rule_fired, "mixed_confirmed_and_addon_writer")
        dec4 = w.decisions[-1]
        self.assertEqual(dec4.active_skill, "collets_and_nuts")
        self.assertEqual(dec4.followup_context.get("inferred_collet_bore_mm"), 8.0)
        collets4 = [gl for gl in dec4.grouped_variants if gl.family_code == "COLLET"]
        self.assertTrue(len(collets4) >= 1)
        self.assertTrue(all(gl.er_series == "ER25" and gl.shank_d_mm == 8.0 for gl in collets4))
        self.assertIn(850.0, dec4.verified_prices)
        self.assertIn(990.0, dec4.verified_prices)

        # T5: "ايه الفرق بينهم" MUST route to displayed_reference_qa_writer with real catalog diffs (CH vs CR)
        r5, _ = eng.run_turn("ايه الفرق بينهم", session_id="s_v6m3", state=st4)
        self.assertEqual(r5.dialog_rule_fired, "displayed_reference_qa_writer")
        dec5 = w.decisions[-1]
        self.assertEqual(dec5.active_skill, "sales_and_objections")
        self.assertTrue(dec5.followup_context.get("is_comparison_question"))
        res_sum = dec5.followup_context.get("resolved_summary") or []
        alloys = {row.get("alloy_brand") for row in res_sum}
        sources = {row.get("source_type_ar") for row in res_sum}
        self.assertIn("CH", alloys)
        self.assertIn("CR", alloys)
        self.assertIn("مستوردة", sources)
        self.assertIn("تصنيع الرواد", sources)

    def test_pos_3_wa_r15_resharpening_not_hijacked_by_chitchat(self) -> None:
        """WA_R15: 'في سن بنط حضرتك' misclassified as chitchat MUST route to company_resharpening_fast_path."""
        eng, _ = self._make_engine([ReaderOutput(intent="chitchat")])
        r, _ = eng.run_turn("في سن بنط حضرتك", session_id="s_r15")
        self.assertEqual(r.dialog_rule_fired, "company_resharpening_fast_path")
        self.assertNotEqual(r.dialog_rule_fired, "chitchat_greeting_fast_path")
        self.assertIn("سن", r.bubbles[0])

    def test_pos_4_wa_o1mrkf0_t1_broad_profile_browse_not_hijacked(self) -> None:
        """wa_o1mrkf0 T1: multi-item PROFILE+BB browse MUST route to profile_broad_clarify_writer, NOT browse_escape."""
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    wants_images=True,
                    items=[
                        RequestedItemSpec(
                            family_code="PROFILE",
                            tool_material="HSS",
                            workpiece="natural_wood",
                            operation="profiling",
                            field_sources={"family_code": "explicit", "workpiece": "explicit"},
                        ),
                        RequestedItemSpec(
                            family_code="BB",
                            tool_material="HSS",
                            workpiece="natural_wood",
                            operation="profiling",
                            field_sources={"family_code": "explicit", "workpiece": "explicit"},
                        ),
                    ],
                )
            ]
        )
        r, _ = eng.run_turn(
            "سلام عليكم، عايز بنطة حلية ضلفة مطبخ أو ضهر حية، المكنة عندي CNC والخشب زان، ممكن تبعتلي الأشكال اللي عندكم؟",
            session_id="s_o1mr",
        )
        self.assertEqual(r.dialog_rule_fired, "profile_broad_clarify_writer")
        self.assertNotEqual(r.dialog_rule_fired, "browse_escape_or_anti_repeat_fast_path")
        dec = w.decisions[-1]
        self.assertEqual(dec.active_skill, "profile_bits")
        self.assertEqual(dec.grouped_variants, [])

    def test_pos_5_wa_r01_multi_bore_collet_missing_er_asks_er_first(self) -> None:
        """WA_R01: 4 collet bore sizes (12, 10, 6, 8) with no ER series asks ER first with collets_and_nuts skill."""
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    quantity=12,
                    items=[
                        RequestedItemSpec(family_code="COLLET", ced_mm=12.0, quantity=12, field_sources={"family_code": "explicit", "ced_mm": "explicit"}),
                        RequestedItemSpec(family_code="COLLET", ced_mm=10.0, quantity=12, field_sources={"family_code": "explicit", "ced_mm": "explicit"}),
                        RequestedItemSpec(family_code="COLLET", ced_mm=6.0, quantity=12, field_sources={"family_code": "explicit", "ced_mm": "explicit"}),
                        RequestedItemSpec(family_code="COLLET", ced_mm=8.0, quantity=12, field_sources={"family_code": "explicit", "ced_mm": "explicit"}),
                    ],
                )
            ]
        )
        r, _ = eng.run_turn("محتاج 12كولت لكل مقاس من دول\n12\n10\n6\n8", session_id="s_r01")
        self.assertEqual(r.dialog_rule_fired, "multi_bore_collet_missing_er_writer")
        dec = w.decisions[-1]
        self.assertEqual(dec.active_skill, "collets_and_nuts")
        self.assertEqual(dec.grouped_variants, [])
        self.assertEqual(dec.missing_fields, ["er_series"])

    # ------------------------------------------------------------------
    # NEGATIVE (NON-REGRESSION) TESTS
    # ------------------------------------------------------------------

    def test_neg_1_pure_greeting_still_hits_chitchat_fast_path(self) -> None:
        eng, _ = self._make_engine([])
        r, _ = eng.run_turn("السلام عليكم", session_id="s_neg_greet")
        self.assertEqual(r.dialog_rule_fired, "chitchat_greeting_fast_path")
        self.assertTrue(r.fast_path)

    def test_neg_2_simple_single_item_confirmation_still_hits_ref_fast_path(self) -> None:
        st = SessionState(
            session_id="s_neg_confirm",
            active_intent="direct_product",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="C-101962",
                    item_name="C-SEM6-2F-D6-60-28-CH",
                    family_code="SEM",
                    family_name_ar="بنطة قطع سن عدل كربيد",
                    material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 28.0, "family_code": "SEM"},
                    price_egp=665.0,
                    available_qty=15.0,
                )
            ],
        )
        eng, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="product_followup",
                    quantity=2,
                    referenced_attributes={"shank_d_mm": 6, "cel_mm": 28},
                    items=[
                        RequestedItemSpec(
                            family_code="SEM",
                            shank_d_mm=6.0,
                            cel_mm=28.0,
                            quantity=2,
                            field_sources={"shank_d_mm": "explicit", "cel_mm": "explicit", "quantity": "explicit"},
                        )
                    ],
                )
            ]
        )
        r, _ = eng.run_turn("هاخد 2 من كعب 6 سلاح 28", session_id="s_neg_confirm", state=st)
        self.assertEqual(r.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        self.assertTrue(r.fast_path)
        self.assertIn("1330", r.bubbles[0])

    def test_neg_3_standard_cutting_bit_browse_still_hits_browse_escape(self) -> None:
        eng, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[
                        RequestedItemSpec(
                            workpiece="natural_wood",
                            field_sources={"workpiece": "explicit"},
                        )
                    ],
                )
            ]
        )
        r, _ = eng.run_turn("عندك أقطار إيه للخشب؟", session_id="s_neg_browse")
        self.assertEqual(r.dialog_rule_fired, "browse_escape_or_anti_repeat_fast_path")
        self.assertTrue(r.fast_path)

    def test_neg_4_single_flute_sen_wahed_stays_cutting_bit_skill_none(self) -> None:
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="acrylic",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            flutes=1,
                            field_sources={"workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit", "flutes": "explicit"},
                        )
                    ],
                )
            ]
        )
        r, _ = eng.run_turn("عايز بنطة أكريليك سن واحد 6 مم كعب 6", session_id="s_neg_1f")
        self.assertEqual(r.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(w.decisions[-1].active_skill)

    def test_neg_5_standard_cutting_bit_keeps_skill_none(self) -> None:
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="SEM",
                            tool_material="C",
                            workpiece="MDF",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            cel_mm=28.0,
                            field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit", "cel_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        r, _ = eng.run_turn("عاوز بنطة 6 مم كعب 6 سلاح 28 للـ MDF", session_id="s_neg_std")
        self.assertEqual(r.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(w.decisions[-1].active_skill)


if __name__ == "__main__":
    unittest.main()
