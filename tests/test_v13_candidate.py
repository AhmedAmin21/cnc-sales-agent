"""Offline verification for candidate/v1.3 (6 isolated ports from v1.2, $0.00 LLM spend).
Tests all 6 ports + explicit rule-precedence non-conflict guarantees.
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v13_candidate.py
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
from src.writer import split_bubbles_deterministic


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
        out = WriterOutput(bubbles=[f"[stub:{decision.dialog_rule_fired}]"])
        return out, out.model_dump(), "passed", [], 1.0, LLMUsage()


class StubERP:
    def __init__(self, in_stock: bool = True) -> None:
        self.in_stock = in_stock

    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(
                    item_code=sku,
                    price_egp=200.0,
                    unreserved_stock=10.0 if self.in_stock else 0.0,
                    in_stock=self.in_stock,
                )
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV13Candidate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v13.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_commit1_context_isolation_safety_and_family_switch(self) -> None:
        stale = SessionState(
            session_id="s_iso",
            confirmed_specs=RequestedItemSpec(
                family_code="ALEM",
                workpiece="acrylic",
                ced_mm=20.0,
                shank_d_mm=6.0,
                field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit"},
            ),
            displayed_products=[
                DisplayedProduct(position=1, sku="C-100215", item_name="C-ALEM6", family_code="ALEM", material_code="C", price_egp=200.0, available_qty=5.0)
            ],
        )
        # (a) Safety stop clears product state
        eng_s, _ = self._make_engine()
        rs, s_after = eng_s.run_turn("المكنة ولعت", session_id="s_iso", state=stale)
        self.assertEqual(rs.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertIsNone(s_after.confirmed_specs)
        self.assertEqual(s_after.displayed_products, [])

        # (b) Incompatible family switch ALEM -> PROFILE strips non-explicit inherited slots
        eng_f, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[
                        RequestedItemSpec(
                            family_code="PROFILE",
                            operation="profiling",
                            ced_mm=20.0,
                            workpiece="acrylic",
                            field_sources={"family_code": "explicit", "operation": "explicit", "ced_mm": "context", "workpiece": "context"},
                        )
                    ],
                )
            ]
        )
        _, sf = eng_f.run_turn("عاوز بنطة حلية للأبواب", session_id="s_iso2", state=stale)
        assert sf.confirmed_specs is not None
        self.assertIsNone(sf.confirmed_specs.ced_mm)
        self.assertIsNone(sf.confirmed_specs.workpiece)
        self.assertEqual(sf.confirmed_specs.family_code, "PROFILE")

    def test_commit2_depth_min_cel_filtering_and_rigidity_ordering(self) -> None:
        eng, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="acrylic",
                            flutes=1,
                            board_thickness_mm=20.0,
                            field_sources={"family_code": "inferred", "workpiece": "explicit", "board_thickness_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        resp, st = eng.run_turn("عاوز بنطة بلاستيك أنزل بيها 20 ملم", session_id="s_depth")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertTrue(len(st.displayed_products) >= 2)
        for dp in st.displayed_products:
            self.assertGreaterEqual(float(dp.specs["cel_mm"]), 20.0)
        ceds = [float(dp.specs["ced_mm"]) for dp in st.displayed_products if dp.specs.get("ced_mm") is not None]
        self.assertGreaterEqual(ceds[0], ceds[-1])

    def test_commit3_product_followup_qa_no_relist(self) -> None:
        disp_state = SessionState(
            session_id="s_qa",
            displayed_products=[
                DisplayedProduct(position=1, sku="H-100108", item_name="HSS-EM6", family_code="EM", family_name_ar="بنطة تقطيع صلب", material_code="HSS", specs={"ced_mm": 6.0, "cel_mm": 22.0}, price_egp=145.0, available_qty=8.0),
                DisplayedProduct(position=2, sku="H-100110", item_name="HSS-EM8", family_code="EM", family_name_ar="بنطة تقطيع صلب", material_code="HSS", specs={"ced_mm": 8.0, "cel_mm": 25.0}, price_egp=195.0, available_qty=8.0),
            ],
        )
        eng, writer = self._make_engine([ReaderOutput(intent="product_followup")])
        resp, _ = eng.run_turn("البنط الصلب دي كويسة؟", session_id="s_qa", state=disp_state)
        self.assertEqual(resp.dialog_rule_fired, "product_followup_qa_no_relist")
        dec = writer.decisions[-1]
        self.assertEqual(dec.grouped_variants, [])
        assert dec.followup_context is not None
        self.assertTrue(dec.followup_context["do_not_relist_table"])
        self.assertIn("صلب", dec.followup_context["same_material_note_ar"])

    def test_commit4_depth_aware_browse_escape(self) -> None:
        # Prior turn confirmed board_thickness_mm=20.0 -> Turn 2 "شوف اللي عندك" MUST NOT re-ask thickness & filters by cel >= 20
        prior_depth = SessionState(
            session_id="s_browse_depth",
            confirmed_specs=RequestedItemSpec(
                family_code="ALEM",
                workpiece="acrylic",
                board_thickness_mm=20.0,
                field_sources={"family_code": "inferred", "workpiece": "explicit", "board_thickness_mm": "explicit"},
            ),
        )
        eng, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="acrylic",
                            board_thickness_mm=20.0,
                            field_sources={"family_code": "context", "workpiece": "context", "board_thickness_mm": "context"},
                        )
                    ],
                )
            ]
        )
        resp, _ = eng.run_turn("شوف اللي عندك", session_id="s_browse_depth", state=prior_depth)
        self.assertEqual(resp.dialog_rule_fired, "browse_escape_or_anti_repeat_fast_path")
        self.assertTrue(resp.fast_path)
        self.assertNotIn("سمك اللوح", resp.bubbles[0])

    def test_commit5_strict_metric_inch_shank_and_roughing_only_note(self) -> None:
        # (a) Explicit shank_d_mm=3.0 MUST NEVER silently treat 3.175 as exact match
        eng1, w1 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="aluminum",
                            ced_mm=2.0,
                            shank_d_mm=3.0,
                            field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        eng1.run_turn("عايز بنطة ألومنيوم 2 مم كعب 3", session_id="s_shank3")
        dec1 = w1.decisions[-1]
        # Either exact shank 3.0 exists OR metric_inch_mismatch is explicitly flagged — NEVER silently 3.175!
        matched_shanks = {gl.shank_d_mm for gl in dec1.grouped_variants if gl.shank_d_mm is not None}
        if 3.0 not in matched_shanks:
            self.assertTrue(
                any(u.get("field") == "shank_d_mm" and u.get("requested_value") == 3.0 for u in dec1.exact_spec_unavailable)
            )
            if 3.175 in matched_shanks:
                self.assertTrue(any(u.get("metric_inch_mismatch") is True for u in dec1.exact_spec_unavailable))

        # (b) Roughing-only (REM) when customer asked for "تقطيع وتنعيم" -> attaches 1-line limitation note
        eng2, w2 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="REM",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        eng2.run_turn("عايز بنطة مشرشرة 6 مم كعب 6 لتقطيع وتنعيم الخشب", session_id="s_rem_fin")
        dec2 = w2.decisions[-1]
        self.assertTrue(any("تخشين" in s or "مشرشرة" in s for s in dec2.secondary_answers_ar))

    def test_commit6_once_per_session_fact_cap_and_bubble_splitter(self) -> None:
        # (a) Never fires 12 mm depth warning before depth is mentioned; fires plastic_1f_tip ONCE per session
        eng, writer = self._make_engine(
            [
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="acrylic", field_sources={"workpiece": "explicit"})],
                ),
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="acrylic", ced_mm=6.0, field_sources={"workpiece": "context", "ced_mm": "explicit"})],
                ),
            ]
        )
        _, s1 = eng.run_turn("عايز بنطة بلاستيك ميحرقش البنطة", session_id="s_fact")
        self.assertEqual(s1.shown_facts, ["plastic_1f_tip"])
        self.assertIsNotNone(writer.decisions[-1].short_fact_ar)
        self.assertNotIn("12 مم", writer.decisions[-1].short_fact_ar or "")

        # Turn 2 mentions "ميحرقش" again -> fact MUST NOT repeat!
        _, s2 = eng.run_turn("قطر 6 مم بس ميحرقش البلاستيك", session_id="s_fact", state=s1)
        self.assertEqual(s2.shown_facts, ["plastic_1f_tip"])
        self.assertIsNone(writer.decisions[-1].short_fact_ar)

        # (b) Deterministic post-Writer Python bubble splitter splits long list + closing question cleanly
        long_single = (
            "المتاح عندنا لبنط الألومنيوم سن واحد:\n"
            "- قطر 8 مم، كعب 8، سلاح 22: 1045 ج.م\n"
            "- قطر 6 مم، كعب 6، سلاح 22: 635 ج.م\n"
            "- قطر 6 مم، كعب 6، سلاح 25: 660 ج.م\n"
            "- قطر 5 مم، كعب 6، سلاح 22: 635 ج.م\n"
            "محتاج أنهي واحدة فيهم وكام قطعة؟"
        )
        split = split_bubbles_deterministic([long_single])
        self.assertEqual(len(split), 2)
        self.assertIn("1045 ج.م", split[0])
        self.assertIn("635 ج.م", split[0])
        self.assertEqual(split[1], "محتاج أنهي واحدة فيهم وكام قطعة؟")

        # Short single bubble stays 1 bubble
        short_single = "بنطة 6 مم كعب 6: 220 ج.م. محتاج كام قطعة؟"
        self.assertEqual(split_bubbles_deterministic([short_single]), [short_single])

    def test_commit7_evaluative_qa_non_conflict_and_persisted_wants_finishing(self) -> None:
        # (a) "البنط الصلب دي كويسة" with EMPTY displayed_products -> product_followup_qa_no_relist (NOT browse_escape!)
        empty_disp = SessionState(
            session_id="s_eval_qa",
            confirmed_specs=RequestedItemSpec(workpiece="natural_wood", shank_d_mm=8.0, board_thickness_mm=25.0),
            last_asked_missing_sig="ced_mm",
        )
        eng1, w1 = self._make_engine(
            [ReaderOutput(intent="recommendation_incomplete", items=[RequestedItemSpec(tool_material="HSS")])]
        )
        r1, _ = eng1.run_turn("البنط الصلب دي كويسة", session_id="s_eval_qa", state=empty_disp)
        self.assertEqual(r1.dialog_rule_fired, "product_followup_qa_no_relist")
        self.assertEqual(w1.decisions[-1].grouped_variants, [])
        assert w1.decisions[-1].followup_context is not None
        self.assertIn("الصلب", w1.decisions[-1].followup_context["same_material_note_ar"])

        # (b) "عاوز بنطة كويسة للخشب" -> MUST NOT trigger Q&A (routes to normal intake, zero conflict!)
        eng2, _ = self._make_engine(
            [ReaderOutput(intent="recommendation_incomplete", items=[RequestedItemSpec(workpiece="natural_wood")])]
        )
        r2, _ = eng2.run_turn("عاوز بنطة كويسة للخشب", session_id="s_no_conflict")
        self.assertEqual(r2.dialog_rule_fired, "bundle_missing_specs_one_message")

        # (c) wants_finishing=True persisted from Turn 1 still attaches REM roughing-only note on later turn,
        # and resets cleanly on safety stop & incompatible family switch!
        eng3, w3 = self._make_engine(
            [
                ReaderOutput(intent="recommendation_incomplete", items=[RequestedItemSpec(workpiece="natural_wood")]),
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="REM",
                            tool_material="HSS",
                            ced_mm=8.0,
                            shank_d_mm=8.0,
                            field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                ),
            ]
        )
        _, s_t1 = eng3.run_turn("عايز حاجة أقطع ونعم بها في الخشب الطبيعي", session_id="s_fin")
        self.assertTrue(s_t1.wants_finishing)

        _, s_t2 = eng3.run_turn("هات 8 مم كعب 8", session_id="s_fin", state=s_t1)
        self.assertTrue(any("تخشين" in s or "مشرشرة" in s for s in w3.decisions[-1].secondary_answers_ar))

        # Safety stop resets wants_finishing
        _, s_safe = eng3.run_turn("المكنة ولعت", session_id="s_fin", state=s_t2)
        self.assertFalse(s_safe.wants_finishing)

    def test_commit8_reference_fast_path_does_not_hijack_questions(self) -> None:
        disp_acrylic = SessionState(
            session_id="s_ref_qa",
            displayed_products=[
                DisplayedProduct(position=1, sku="C-100397", item_name="C-ALEM8", family_code="ALEM", family_name_ar="بنطة ألومنيوم/أكريليك كربيد", material_code="C", specs={"ced_mm": 8.0, "cel_mm": 22.0, "shank_d_mm": 8.0}, price_egp=1045.0, available_qty=8.0, image_url="https://erp.cncleaders.com/files/c1.jpg"),
                DisplayedProduct(position=2, sku="C-100215", item_name="C-ALEM6", family_code="ALEM", family_name_ar="بنطة ألومنيوم/أكريليك كربيد", material_code="C", specs={"ced_mm": 6.0, "cel_mm": 22.0, "shank_d_mm": 6.0}, price_egp=635.0, available_qty=8.0, image_url="https://erp.cncleaders.com/files/c2.jpg"),
            ],
        )
        # (a) "ليه اول واحدة غالية كدا" -> reaches Writer (NOT displayed_reference_resolved_fast_path!)
        eng1, w1 = self._make_engine(
            [ReaderOutput(intent="product_followup", referenced_displayed_positions=[1], wants_price=True)]
        )
        r1, _ = eng1.run_turn("ليه اول واحدة غالية كدا", session_id="s_ref_qa", state=disp_acrylic)
        self.assertFalse(r1.fast_path)
        self.assertEqual(r1.dialog_rule_fired, "displayed_reference_qa_writer")
        self.assertEqual(w1.decisions[-1].resolved_products[0].sku, "C-100397")

        # (b) "البنط الصلب اللي انا اخترتها دي كويسة للشغل" -> reaches Writer (NOT fast-path!)
        disp_hss = SessionState(
            session_id="s_ref_hss",
            displayed_products=[
                DisplayedProduct(position=1, sku="H-100108", item_name="HSS-REM8-2F", family_code="REM", family_name_ar="بنطة تكسير مشرشرة صلب", material_code="HSS", specs={"ced_mm": 8.0, "cel_mm": 30.0, "shank_d_mm": 8.0, "flutes": 2}, price_egp=165.0, available_qty=6.0, image_url="https://erp.cncleaders.com/files/h1.jpg"),
            ],
        )
        eng2, _ = self._make_engine(
            [ReaderOutput(intent="product_followup", referenced_displayed_positions=[1])]
        )
        r2, _ = eng2.run_turn("البنط الصلب اللي انا اخترتها دي كويسة للشغل", session_id="s_ref_hss", state=disp_hss)
        self.assertFalse(r2.fast_path)
        self.assertIn(r2.dialog_rule_fired, ("displayed_reference_qa_writer", "product_followup_qa_no_relist"))

        # (c) Direct selection "هاخد ال 2 ريشة" & quantity+image "2 بس عاوز صورة" STILL resolve on Fast-Path!
        eng3, _ = self._make_engine(
            [
                ReaderOutput(intent="product_followup", referenced_displayed_positions=[1]),
                ReaderOutput(intent="product_followup", referenced_displayed_positions=[1], quantity=2, wants_images=True),
            ]
        )
        r3, s3 = eng3.run_turn("هاخد ال 2 ريشة", session_id="s_sel", state=disp_hss)
        self.assertTrue(r3.fast_path)
        self.assertEqual(r3.dialog_rule_fired, "displayed_reference_resolved_fast_path")

        r4, _ = eng3.run_turn("2 بس عاوز صورة", session_id="s_sel", state=s3)
        self.assertTrue(r4.fast_path)
        self.assertEqual(r4.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        self.assertEqual(len(r4.images), 1)
        self.assertIn("330", r4.bubbles[0])


if __name__ == "__main__":
    unittest.main()
