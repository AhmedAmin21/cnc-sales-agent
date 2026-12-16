"""Offline positive + negative verification for candidate/v1.4.8 Run 2 ($0.00 LLM spend).

Covers:
1. Compound Confirm + Technical Question Guard (wa_2363icv T4) + simple confirmation negative guard.
2. Multi-Service Workshop Guard (wa_r5sxfhy T4) + single-service resharpening negative guard.
3. out_of_catalog_fast_path wording polish (wa_d60bvbn T3 — covers CNC machines AND spare parts).
4. Wet Marble / Granite routing to M&G_TOOL + mandatory 100% water-cooling fact (wa_d60bvbn T1)
   + dry marble guard & regular wood/metal DRILL negative guards.
5. 3D Carving (TBN) protection from profile hijack even with "ضلفة باب" (wa_ccqgcmn T1)
   + genuine profile bit negative guard.

Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v148_part2_routing_and_domain.py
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
    def fetch_items_live(
        self, item_codes: Sequence[str]
    ) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(
                    item_code=sku,
                    price_egp=320.0,
                    unreserved_stock=15.0,
                    in_stock=True,
                    image_url=f"https://erp.cncleaders.com/files/{sku}.jpg",
                )
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV148Part2RoutingAndDomain(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(
        self, responses: Optional[List[ReaderOutput]] = None
    ) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v148_p2.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    # ------------------------------------------------------------------
    # 1. Compound Confirm + Technical Question Guard (wa_2363icv T4)
    # ------------------------------------------------------------------

    def test_1_compound_confirm_plus_3d_question_routes_to_writer_and_simple_confirm_stays_fast_path(self) -> None:
        """wa_2363icv T4: compound confirm + 3D question -> displayed_reference_qa_writer; simple confirm -> fast-path."""
        st_bn = SessionState(
            session_id="s_2363",
            active_intent="direct_product",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="CW-100810",
                    item_name="CW-SBN12-D12.7",
                    family_code="SBN",
                    family_name_ar="بنطة نص كورة كربيد ملحوم",
                    material_code="CW",
                    specs={"ced_mm": 12.0, "shank_d_mm": 12.7, "family_code": "SBN"},
                    price_egp=310.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=2,
                    sku="CW-100811",
                    item_name="CW-SBN16-D12.7",
                    family_code="SBN",
                    family_name_ar="بنطة نص كورة كربيد ملحوم",
                    material_code="CW",
                    specs={"ced_mm": 16.0, "shank_d_mm": 12.7, "family_code": "SBN"},
                    price_egp=340.0,
                    available_qty=10.0,
                ),
            ],
        )

        # Positive: confirmation + "وبالمناسبة لو هعمل أويمة 3D بارز وغائر..." -> Writer Q&A (NOT fast-path!)
        eng_p, w_p = self._make_engine(
            [
                ReaderOutput(
                    intent="product_followup",
                    quantity=1,
                    referenced_displayed_positions=[1],
                    items=[
                        RequestedItemSpec(family_code="SBN", quantity=1, field_sources={"quantity": "explicit"}),
                        RequestedItemSpec(family_code="TBN", operation="carving_3d", field_sources={"operation": "explicit"}),
                    ],
                )
            ]
        )
        r_comp, st_comp = eng_p.run_turn(
            "تمام هاخد واحدة من أول نوع، وبالمناسبة لو هعمل أويمة 3D بارز وغائر على نفس الترابيزة، أشتغل بيها ولا محتاج بنطة تانية؟",
            session_id="s_2363_pos",
            state=st_bn,
        )
        self.assertEqual(r_comp.dialog_rule_fired, "displayed_reference_qa_writer")
        self.assertFalse(r_comp.fast_path)
        self.assertTrue(w_p.decisions[-1].followup_context.get("is_compound_technical_question"))
        # Confirmed first item is preserved in cart even while answering the technical question!
        self.assertEqual([(c.sku, c.qty) for c in st_comp.quotation_cart], [("CW-100810", 1)])

        # Negative guard: simple confirmation WITHOUT extra technical question STILL hits fast-path!
        eng_n, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="product_followup",
                    quantity=1,
                    referenced_displayed_positions=[1],
                )
            ]
        )
        r_simple, _ = eng_n.run_turn(
            "هاخد واحدة من أول نوع",
            session_id="s_2363_neg",
            state=st_bn,
        )
        self.assertEqual(r_simple.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        self.assertTrue(r_simple.fast_path)

    # ------------------------------------------------------------------
    # 2. Multi-Service Workshop Guard (wa_r5sxfhy T4)
    # ------------------------------------------------------------------

    def test_2_multi_service_dull_and_shortening_routes_to_workshop_writer_and_single_stays_fast_path(self) -> None:
        """wa_r5sxfhy T4: dull bits ('متلمين') + shortening ('أقصرها') -> workshop_services_writer; single resharpening -> fast-path."""
        # Positive: 2 services ("متلمين" + "أقصرها") even if Reader tagged only company_topic="resharpening"
        eng_p, w_p = self._make_engine(
            [ReaderOutput(intent="company_info", company_topic="resharpening")]
        )
        r_multi, _ = eng_p.run_turn(
            "وبالمناسبة عندي 5 بنط كربيد متلمين وواحدة طويلة عايز أقصرها، بتعملوا الكلام ده في المصنع؟",
            session_id="s_ws_multi",
        )
        self.assertEqual(r_multi.dialog_rule_fired, "workshop_services_writer")
        dec = w_p.decisions[-1]
        self.assertEqual(dec.active_skill, "workshop_services")
        self.assertIn("resharpening", dec.company_fact_snippet)
        self.assertIn("bit_shortening", dec.company_fact_snippet)

        # Negative guard: single-service resharpening STILL hits company_resharpening_fast_path!
        eng_n, _ = self._make_engine(
            [ReaderOutput(intent="company_info", company_topic="resharpening")]
        )
        r_single, _ = eng_n.run_turn("في سن بنط حضرتك", session_id="s_ws_single")
        self.assertEqual(r_single.dialog_rule_fired, "company_resharpening_fast_path")
        self.assertTrue(r_single.fast_path)

    # ------------------------------------------------------------------
    # 3. out_of_catalog_fast_path Wording Polish (wa_d60bvbn T3)
    # ------------------------------------------------------------------

    def test_3_out_of_catalog_covers_cnc_machines_and_spare_parts(self) -> None:
        """wa_d60bvbn T3: CNC machine inquiry routes to out_of_catalog_fast_path covering machines + spare parts."""
        for idx, ro in enumerate(
            [
                ReaderOutput(intent="out_of_catalog"),
                # Even if Reader misclassifies as company_info, CNC machine sale detector catches it!
                ReaderOutput(intent="company_info"),
            ]
        ):
            eng, _ = self._make_engine([ro])
            r, _ = eng.run_turn(
                "بالمناسبة بتبيعوا مكن راوتر CNC جديد ولا بنط بس؟",
                session_id=f"s_ooc_{idx}",
            )
            self.assertEqual(r.dialog_rule_fired, "out_of_catalog_fast_path")
            self.assertTrue(r.fast_path)
            txt = "\n".join(r.bubbles)
            self.assertIn("مكن راوتر CNC", txt)
            self.assertIn("قطع غيار المكن", txt)

    # ------------------------------------------------------------------
    # 4. Wet Marble / Granite Routing + Dry & Wood-Drill Negative Guards
    # ------------------------------------------------------------------

    def test_4_wet_marble_routes_to_mg_tool_with_water_fact_and_negative_guards_hold(self) -> None:
        """wa_d60bvbn T1: wet marble remaps DRILL -> M&G_TOOL + 100% water fact; dry marble & wood DRILL stay protected."""
        # Positive: wet marble ask misclassified as DRILL -> M&G_TOOL + water-cooling fact
        eng_p, w_p = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="DRILL",
                            workpiece="marble",
                            ced_mm=6.0,
                            field_sources={"family_code": "inferred", "workpiece": "explicit", "ced_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        r_wet, _ = eng_p.run_turn("عايز بنطة حفر على رخام 6 ملي.", session_id="s_m_wet")
        self.assertEqual(r_wet.dialog_rule_fired, "smart_grouped_products")
        dec_wet = w_p.decisions[-1]
        self.assertTrue(dec_wet.grouped_variants)
        self.assertTrue(all(gl.family_code == "M&G_TOOL" for gl in dec_wet.grouped_variants))
        self.assertIsNotNone(dec_wet.short_fact_ar)
        self.assertIn("مية", str(dec_wet.short_fact_ar))

        # Negative Guard A: dry marble ("ناشف") MUST STILL hit marble_dry_cutting_guard_fast_path!
        eng_dry, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(family_code="DRILL", workpiece="marble", ced_mm=6.0)],
                )
            ]
        )
        r_dry, _ = eng_dry.run_turn("عايز بنطة حفر رخام 6 ملي على الناشف بدون مية", session_id="s_m_dry")
        self.assertEqual(r_dry.dialog_rule_fired, "marble_dry_cutting_guard_fast_path")
        self.assertTrue(r_dry.fast_path)

        # Negative Guard B: regular wood drilling MUST STILL use DRILL (NEVER M&G_TOOL)!
        eng_wood, w_wood = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="DRILL",
                            workpiece="natural_wood",
                            ced_mm=6.0,
                            field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        r_wood, _ = eng_wood.run_turn("بنطة تخريم خشب 6 مم", session_id="s_wood_drill")
        self.assertEqual(r_wood.dialog_rule_fired, "smart_grouped_products")
        fams_wood = {gl.family_code for gl in w_wood.decisions[-1].grouped_variants}
        self.assertNotIn("M&G_TOOL", fams_wood)

    # ------------------------------------------------------------------
    # 5. 3D Carving (TBN) Protection from Profile Hijack (wa_ccqgcmn T1)
    # ------------------------------------------------------------------

    def test_5_tbn_3d_carving_protected_from_profile_hijack_and_genuine_profile_stays_profile(self) -> None:
        """wa_ccqgcmn T1: 3D carving with 'ضلفة باب' searches TBN (zero profile drawings); genuine profile keeps profile_bits."""
        # Positive: "أويمة 3D بارز وغائر على ضلفة باب زان" (even if Reader outputs TBN or PROFILE!)
        for idx, fam_in in enumerate(("TBN", "PROFILE")):
            eng_p, w_p = self._make_engine(
                [
                    ReaderOutput(
                        intent="direct_product",
                        items=[
                            RequestedItemSpec(
                                family_code=fam_in,
                                operation="carving_3d",
                                workpiece="natural_wood",
                                ced_mm=6.0,
                                field_sources={"family_code": "explicit", "operation": "explicit", "ced_mm": "explicit"},
                            )
                        ],
                    )
                ]
            )
            r_3d, _ = eng_p.run_turn(
                "عايز بنطة 6 ملي أعمل بيها أويمة 3D بارز وغائر على ضلفة باب زان وتطلع التفاصيل دقيقة من غير ما أصنفر كتير.",
                session_id=f"s_3d_{idx}",
            )
            self.assertNotEqual(r_3d.dialog_rule_fired, "profile_index_matched_products")
            self.assertNotEqual(r_3d.dialog_rule_fired, "profile_broad_clarify_writer")
            self.assertEqual(r_3d.dialog_rule_fired, "smart_grouped_products")
            self.assertEqual(r_3d.images, [])
            dec_3d = w_p.decisions[-1]
            self.assertIsNone(dec_3d.active_skill)
            self.assertTrue(any(gl.family_code == "TBN" for gl in dec_3d.grouped_variants))

        # Negative guard: genuine profile request ("حلية ضلفة مطبخ كعب 12.7") MUST STILL hit profile_bits!
        eng_prof, w_prof = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="PROFILE",
                            shank_d_mm=12.7,
                            field_sources={"family_code": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        r_prof, _ = eng_prof.run_turn("عاوز بنطة حلية ضلفة مطبخ كعب 12.7", session_id="s_prof_ok")
        self.assertEqual(r_prof.dialog_rule_fired, "profile_index_matched_products")
        self.assertEqual(w_prof.decisions[-1].active_skill, "profile_bits")


if __name__ == "__main__":
    unittest.main()
