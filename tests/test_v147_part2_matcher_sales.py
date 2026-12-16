"""Offline positive + negative verification for candidate/v1.4.7 Run 2 matcher, differentiators, price objection & melting Q&A ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v147_part2_matcher_sales.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine, SoftCatalogMatcher, group_candidates
from src.schemas import (
    CandidateItem,
    DialogDecision,
    DisplayedProduct,
    ERPItemLive,
    ItemMatchGroup,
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
    def __init__(self, price_map: Optional[Dict[str, float]] = None, default_price: float = 450.0) -> None:
        self.price_map = price_map or {}
        self.default_price = default_price
        self.calls = 0

    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        self.calls += 1
        out: Dict[str, ERPItemLive] = {}
        for sku in item_codes:
            p = self.price_map.get(sku, self.default_price)
            out[sku] = ERPItemLive(
                item_code=sku,
                price_egp=p,
                unreserved_stock=20.0,
                in_stock=True,
                image_url=f"https://erp.cncleaders.com/files/{sku}.jpg",
            )
        return out, None, 1.0


class TestV147Part2MatcherSales(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(
        self,
        responses: Optional[List[ReaderOutput]] = None,
        erp: Optional[StubERP] = None,
    ) -> Tuple[CoreEngine, StubReader, StubWriter, StubERP]:
        r = StubReader(responses or [])
        w = StubWriter()
        e = erp or StubERP()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v147_p2.sqlite3")
        eng = CoreEngine(
            reader=r,  # type: ignore[arg-type]
            erp_client=e,  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, r, w, e

    def test_1_acrylic_4mm_board_thickness_separation_and_fem_1f_search(self) -> None:
        # Simulate Reader misassigning "أكريليك 8 ملي" to cel_mm=8.0 and picking shank=6.0 from "كعب 4 أو 6"
        eng, _, w, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="acrylic",
                            flutes=1,
                            ced_mm=4.0,
                            shank_d_mm=6.0,
                            cel_mm=8.0,
                            field_sources={
                                "family_code": "inferred",
                                "workpiece": "explicit",
                                "flutes": "inferred",
                                "ced_mm": "explicit",
                                "shank_d_mm": "explicit",
                                "cel_mm": "explicit",
                            },
                        )
                    ],
                )
            ]
        )
        resp, st = eng.run_turn("عايز بنطة تقطيع أكريليك 8 ملي، قطر 4 ملي كعب 4 أو 6", session_id="s_acr4")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        assert st.confirmed_specs is not None
        self.assertEqual(st.confirmed_specs.board_thickness_mm, 8.0)
        self.assertIsNone(st.confirmed_specs.cel_mm)
        self.assertEqual(st.confirmed_specs.ced_mm, 4.0)
        self.assertEqual(st.confirmed_specs.shank_d_mm, 4.0)
        dec = w.decisions[0]
        # Finds 1-flute FEM & ALEM 4mm bits (C-101542 / C-102446 / etc.)
        self.assertTrue(any(gl.family_code == "FEM" and gl.ced_mm == 4.0 and gl.flutes == 1 for gl in dec.grouped_variants))
        self.assertEqual(dec.exact_spec_unavailable, [])

        # Negative guard: Aluminum cutting STILL prioritizes ALEM (does NOT boost FEM)
        matcher = SoftCatalogMatcher()
        al_cands = matcher.search(
            RequestedItemSpec(family_code="ALEM", workpiece="aluminum", flutes=1, ced_mm=4.0, shank_d_mm=4.0)
        )
        self.assertTrue(len(al_cands) >= 1)
        self.assertTrue(all(c.family_code == "ALEM" for c in al_cands))

    def test_2_compact_differentiator_ar_only_on_same_cel_different_prices(self) -> None:
        # 4 colliding 6x22 SEM variants at different prices MUST get compact differentiator_ar (<=25 chars)
        colliding = ItemMatchGroup(
            requested=RequestedItemSpec(family_code="SEM", ced_mm=6.0, cel_mm=22.0),
            candidates=[
                CandidateItem(
                    item_code="C-102880", item_name="C-SEM6-2F-D6-50-22-SH", family_code="SEM",
                    material_code="C", ced_mm=6.0, shank_d_mm=6.0, cel_mm=22.0, oal_mm=50.0, flutes=2,
                    live=ERPItemLive(item_code="C-102880", price_egp=370.0, unreserved_stock=10.0, in_stock=True),
                ),
                CandidateItem(
                    item_code="C-101787", item_name="C-SEM6-2F-D6-50-22-CH", family_code="SEM",
                    material_code="C", ced_mm=6.0, shank_d_mm=6.0, cel_mm=22.0, oal_mm=50.0, flutes=2,
                    live=ERPItemLive(item_code="C-101787", price_egp=420.0, unreserved_stock=10.0, in_stock=True),
                ),
                CandidateItem(
                    item_code="C-100625", item_name="C-SEM6-2F-D6-50-22-ZJ", family_code="SEM",
                    material_code="C", ced_mm=6.0, shank_d_mm=6.0, cel_mm=22.0, oal_mm=50.0, flutes=2,
                    live=ERPItemLive(item_code="C-100625", price_egp=500.0, unreserved_stock=10.0, in_stock=True),
                ),
                CandidateItem(
                    item_code="C-102698", item_name="C-SEM6-2F-D6-50-22-WF08", family_code="SEM",
                    material_code="C", ced_mm=6.0, shank_d_mm=6.0, cel_mm=22.0, oal_mm=50.0, flutes=2,
                    live=ERPItemLive(item_code="C-102698", price_egp=575.0, unreserved_stock=10.0, in_stock=True),
                ),
            ],
        )
        grouped, _, _, _, _ = group_candidates([colliding])
        self.assertEqual(len(grouped), 1)
        diffs = [v.get("differentiator_ar") for v in grouped[0].variants]
        self.assertTrue(all(isinstance(d, str) and 1 <= len(d) <= 25 for d in diffs), f"Bad diffs: {diffs}")
        self.assertEqual(len(set(diffs)), 4)

        # Negative guard: unique-length variants (cel=12 vs cel=22) MUST NOT add differentiator_ar noise!
        unique_len = ItemMatchGroup(
            requested=RequestedItemSpec(family_code="ALEM", ced_mm=4.0),
            candidates=[
                CandidateItem(
                    item_code="C-102446", item_name="C-ALEM4-1F-D4-UM-45-12-ZJ", family_code="ALEM",
                    material_code="C", ced_mm=4.0, shank_d_mm=4.0, cel_mm=12.0, oal_mm=45.0, flutes=1,
                    live=ERPItemLive(item_code="C-102446", price_egp=345.0, unreserved_stock=10.0, in_stock=True),
                ),
                CandidateItem(
                    item_code="C-102587", item_name="C-ALEM4-1F-D4-UM-45-17-ZJ", family_code="ALEM",
                    material_code="C", ced_mm=4.0, shank_d_mm=4.0, cel_mm=17.0, oal_mm=45.0, flutes=1,
                    live=ERPItemLive(item_code="C-102587", price_egp=370.0, unreserved_stock=10.0, in_stock=True),
                ),
            ],
        )
        grouped_u, _, _, _, _ = group_candidates([unique_len])
        self.assertTrue(all("differentiator_ar" not in v for v in grouped_u[0].variants))

    def test_3_price_objection_cheaper_tier_lookup_found_and_not_found(self) -> None:
        # Case A: Cheaper TCT/CW alternative (245 EGP) exists vs displayed 500 EGP solid carbide
        erp_with_cheaper = StubERP(price_map={"CW-102430": 245.0, "TCT-100217": 260.0}, default_price=500.0)
        st_disp = SessionState(
            session_id="s_obj1",
            confirmed_specs=RequestedItemSpec(workpiece="mdf", ced_mm=6.0, board_thickness_mm=18.0),
            displayed_products=[
                DisplayedProduct(
                    position=1, sku="C-100482", item_name="C-FEM6-2F-D6-DM-50-22-YK25",
                    family_code="FEM", family_name_ar="بنطة تشطيب", material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 22.0}, price_egp=500.0, available_qty=10.0,
                )
            ],
        )
        eng1, _, w1, _ = self._make_engine(
            [ReaderOutput(intent="product_followup", discount_requested=True)],
            erp=erp_with_cheaper,
        )
        r1, _ = eng1.run_turn(
            "لا يا هندسة السعر ده غالي عليا أوي، مفيش حاجة أرخص شوية؟",
            session_id="s_obj1",
            state=st_disp,
        )
        self.assertEqual(r1.dialog_rule_fired, "price_objection_cheaper_tier_writer")
        dec1 = w1.decisions[0]
        self.assertEqual(dec1.active_skill, "sales_and_objections")
        assert dec1.followup_context is not None
        self.assertTrue(dec1.followup_context.get("cheaper_tier_available"))
        alts = dec1.followup_context.get("cheaper_alternatives") or []
        self.assertGreaterEqual(len(alts), 1)
        self.assertIn(245.0, dec1.verified_prices)

        # Case B: No cheaper option exists (all alternatives >= 500 EGP) -> cheaper_tier_available=False
        erp_no_cheaper = StubERP(default_price=600.0)
        eng2, _, w2, _ = self._make_engine(
            [ReaderOutput(intent="product_followup")],
            erp=erp_no_cheaper,
        )
        r2, _ = eng2.run_turn("مفيش حاجة أرخص شوية؟", session_id="s_obj2", state=st_disp)
        self.assertEqual(r2.dialog_rule_fired, "price_objection_cheaper_tier_writer")
        assert w2.decisions[0].followup_context is not None
        self.assertFalse(w2.decisions[0].followup_context.get("cheaper_tier_available"))

    def test_4_acrylic_melting_qa_routes_to_troubleshooting_deep_without_erp(self) -> None:
        st_disp = SessionState(
            session_id="s_melt",
            confirmed_specs=RequestedItemSpec(workpiece="acrylic", ced_mm=4.0, board_thickness_mm=8.0),
            displayed_products=[
                DisplayedProduct(
                    position=1, sku="C-101542", item_name="C-FEM4-1F-D4-UM-45-12-ZJ",
                    family_code="FEM", family_name_ar="بنطة تشطيب", material_code="C",
                    specs={"ced_mm": 4.0, "shank_d_mm": 4.0, "cel_mm": 12.0}, price_egp=345.0, available_qty=20.0,
                )
            ],
        )
        # Even if Reader sets product_followup instead of troubleshooting
        eng, _, w, e = self._make_engine([ReaderOutput(intent="product_followup")], erp=StubERP())
        r, _ = eng.run_turn(
            "بس قولي قبل ما أطلب، هي لو الأكريليك بيسيح معايا أظبط السرعة إزاي؟",
            session_id="s_melt",
            state=st_disp,
        )
        self.assertEqual(r.dialog_rule_fired, "troubleshooting_aluminum_melting_sticking")
        self.assertEqual(e.calls, 0)  # ZERO ERP display call!
        self.assertEqual(w.decisions[0].active_skill, "troubleshooting_deep")
        self.assertEqual(w.decisions[0].grouped_variants, [])

    def test_5_safety_negative_guard_and_standard_cutting_bit_skill_none(self) -> None:
        # Safety stop stays Pre-Reader Fast-Path at $0.00, skill=None
        eng_s, r_s, w_s, e_s = self._make_engine([])
        rs, _ = eng_s.run_turn("البنطة بتحرق الخشب وبتطلع دخان وأنا شغال على خشب طبيعي، أعمل إيه؟", session_id="s_safe2")
        self.assertTrue(rs.fast_path)
        self.assertEqual(rs.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertEqual(r_s.calls, 0)
        self.assertEqual(len(w_s.decisions), 0)
        self.assertEqual(e_s.calls, 0)

        # Standard cutting bit keeps skill=None
        eng_c, _, w_c, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="EM", workpiece="mdf", ced_mm=6.0, shank_d_mm=6.0, cel_mm=22.0,
                            field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit", "cel_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        rc, _ = eng_c.run_turn("عايز بنطة قطع 6 مم كعب 6 سلاح 22 للـ MDF", session_id="s_cut2")
        self.assertEqual(rc.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(w_c.decisions[0].active_skill)


if __name__ == "__main__":
    unittest.main()
