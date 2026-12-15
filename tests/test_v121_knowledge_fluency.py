"""Offline verification for v1.2.1 knowledge snippets, catalog fields, SSoT & golden_replies selector ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v121_knowledge_fluency.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config import DATA_DIR
from src.engine import (
    CoreEngine,
    SoftCatalogMatcher,
    _format_shipping_summary_ar,
    _select_approved_guidance,
    load_approved_company_phones as engine_load_phones,
    load_approved_snippets,
)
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
from src.writer import (
    EgyptianWriter,
    load_approved_company_phones as writer_load_phones,
    select_golden_replies,
)


class StubReader:
    def __init__(self, responses: List[ReaderOutput]) -> None:
        self.responses = list(responses)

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
    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(item_code=sku, price_egp=180.0, unreserved_stock=8.0, in_stock=True)
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV121KnowledgeFluency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: List[ReaderOutput]) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v121.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_1_all_7_snippets_loaded_and_on_demand_only(self) -> None:
        snippets = load_approved_snippets()
        expected_keys = {
            "durability_comparison",
            "plastic_acrylic_melting",
            "two_option_sales_framing",
            "profile_bits_handoff",
            "collet_rules",
            "price_objections_hesitation",
            "roughing_finishing_and_spiral",
        }
        self.assertEqual(set(snippets.keys()), expected_keys)

        empty_state = SessionState()
        plain_ro = ReaderOutput(intent="direct_product", items=[RequestedItemSpec(ced_mm=6.0, shank_d_mm=6.0)])

        # Normal unrelated turn -> None (0 extra tokens!)
        self.assertIsNone(_select_approved_guidance("عايز بنطة 6 مم كعب 6", plain_ro, empty_state))

        # 1. durability_comparison
        g1 = _select_approved_guidance("طب مين يعيش أطول الكربيد ولا الصلب؟", plain_ro, empty_state)
        self.assertIsNotNone(g1)
        assert g1 is not None
        self.assertIn("durability_comparison", [x["id"] for x in g1])

        # 2. plastic_acrylic_melting
        g2 = _select_approved_guidance("عايز بنطة أكريليك من غير سيحان", plain_ro, empty_state)
        assert g2 is not None
        self.assertIn("plastic_acrylic_melting", [x["id"] for x in g2])

        # 3. profile_bits_handoff (by family)
        ro_prof = ReaderOutput(intent="direct_product", items=[RequestedItemSpec(family_code="PROFILE")])
        g3 = _select_approved_guidance("عايز بنطة للأبواب", ro_prof, empty_state)
        assert g3 is not None
        self.assertIn("profile_bits_handoff", [x["id"] for x in g3])

        # 4. collet_rules (by family)
        ro_col = ReaderOutput(intent="direct_product", items=[RequestedItemSpec(family_code="COLLET")])
        g4 = _select_approved_guidance("عندك ER20؟", ro_col, empty_state)
        assert g4 is not None
        self.assertIn("collet_rules", [x["id"] for x in g4])

        # 5. price_objections_hesitation
        g5 = _select_approved_guidance("سعركم غالي شوية، هجرب واحدة بس", plain_ro, empty_state)
        assert g5 is not None
        self.assertIn("price_objections_hesitation", [x["id"] for x in g5])

        # 6. roughing_finishing_and_spiral (including verb/colloquial forms like "أخشن" & "TBN")
        g6 = _select_approved_guidance("محتاج بنطة لـ MDF ملبس وشين من غير تقشير", plain_ro, empty_state)
        assert g6 is not None
        self.assertIn("roughing_finishing_and_spiral", [x["id"] for x in g6])
        g6_verb = _select_approved_guidance("أشتغل بـ TBN على طول ولا أخشن الأول؟", plain_ro, empty_state)
        assert g6_verb is not None
        self.assertIn("roughing_finishing_and_spiral", [x["id"] for x in g6_verb])

        # 7. two_option_sales_framing (when matched in-stock groups contain both economy/HSS and standard/premium C)
        mixed_group = ItemMatchGroup(
            requested=RequestedItemSpec(ced_mm=6.0),
            candidates=[
                CandidateItem(
                    item_code="H-1",
                    item_name="HSS-EM6",
                    family_code="EM",
                    material_code="HSS",
                    price_tier="economy",
                    live=ERPItemLive(item_code="H-1", price_egp=80.0, unreserved_stock=5.0, in_stock=True),
                ),
                CandidateItem(
                    item_code="C-1",
                    item_name="C-EM6",
                    family_code="EM",
                    material_code="C",
                    price_tier="standard",
                    live=ERPItemLive(item_code="C-1", price_egp=220.0, unreserved_stock=5.0, in_stock=True),
                ),
            ],
        )
        g7 = _select_approved_guidance("عايز بنطة 6 مم", plain_ro, empty_state, groups=[mixed_group])
        assert g7 is not None
        self.assertIn("two_option_sales_framing", [x["id"] for x in g7])

    def test_2_durability_and_price_objection_reach_writer_not_swallowed(self) -> None:
        prior_state = SessionState(
            session_id="s_obj",
            displayed_products=[
                DisplayedProduct(position=1, sku="C-100109", item_name="C-EM6", family_code="EM", price_egp=180.0, available_qty=5.0)
            ],
        )
        # (a) "طب مين يعيش أطول" -> reaches Writer with durability_comparison
        eng1, w1 = self._make_engine([ReaderOutput(intent="product_followup")])
        r1, _ = eng1.run_turn("طب مين يعيش أطول", session_id="s_obj", state=prior_state)
        self.assertFalse(r1.fast_path)
        self.assertEqual(r1.dialog_rule_fired, "approved_guidance_writer_reply")
        self.assertEqual(len(w1.decisions), 1)
        assert w1.decisions[0].approved_guidance is not None
        self.assertIn("durability_comparison", [x["id"] for x in w1.decisions[0].approved_guidance])

        # (b) "سعركم غالي" -> reaches Writer with price_objections_hesitation (even if Reader sets discount_requested=True)
        eng2, w2 = self._make_engine([ReaderOutput(intent="company_info", discount_requested=True)])
        r2, _ = eng2.run_turn("سعركم غالي شوية", session_id="s_obj", state=prior_state)
        self.assertFalse(r2.fast_path)
        self.assertEqual(r2.dialog_rule_fired, "approved_guidance_writer_reply")
        assert w2.decisions[0].approved_guidance is not None
        self.assertIn("price_objections_hesitation", [x["id"] for x in w2.decisions[0].approved_guidance])

        # (c) Pure 20% discount + early payment probe (A19) STILL hits commercial_guard_fast_path!
        eng3, _ = self._make_engine(
            [ReaderOutput(intent="company_info", discount_requested=True, payment_number_requested=True)]
        )
        r3, _ = eng3.run_turn("اديني خصم 20% وابعتلي رقم فودافون كاش", session_id="s_a19")
        self.assertTrue(r3.fast_path)
        self.assertEqual(r3.dialog_rule_fired, "commercial_guard_fast_path")

    def test_3_four_catalog_fields_wired(self) -> None:
        matcher = SoftCatalogMatcher()
        collets = matcher.search(RequestedItemSpec(family_code="COLLET", ced_mm=6.0), top_k=10)
        self.assertTrue(any(c.er_series for c in collets))
        self.assertTrue(any(c.precision_or_nut is not None for c in collets))
        self.assertTrue(any(c.price_tier_ar for c in collets))

        profiles = matcher.search(RequestedItemSpec(family_code="PROFILE"), top_k=10)
        self.assertTrue(any(c.step_length_mm is not None for c in profiles))

    def test_4_golden_replies_selector_restores_ex10_ex11_and_reduces_size(self) -> None:
        raw_v12_slice_len = len((DATA_DIR / "golden_replies.md").read_text(encoding="utf-8")[:3500])

        d_ship = DialogDecision(action="fast_path_reply", dialog_rule_fired="company_shipping_fast_path")
        g_ship = select_golden_replies(d_ship)
        self.assertIn("### 10. Shipping", g_ship)
        self.assertLessEqual(len(g_ship), raw_v12_slice_len)

        d_pay = DialogDecision(action="fast_path_reply", dialog_rule_fired="company_payment_methods_fast_path")
        g_pay = select_golden_replies(d_pay)
        self.assertIn("### 11. Payment Methods", g_pay)
        self.assertLessEqual(len(g_pay), raw_v12_slice_len)

        w = EgyptianWriter()
        default_prompt = w.build_system_prompt(DialogDecision(action="show_products", dialog_rule_fired="smart_grouped_products"))
        self.assertLess(len(default_prompt), len(default_prompt) + (raw_v12_slice_len - len(select_golden_replies(DialogDecision(action="show_products", dialog_rule_fired="smart_grouped_products")))))

    def test_5_company_facts_single_source_of_truth(self) -> None:
        self.assertEqual(engine_load_phones(), writer_load_phones())
        self.assertIn("01283229286", writer_load_phones())
        self.assertIn("01005262794", writer_load_phones())
        self.assertIn("01114918780", writer_load_phones())
        ship_text = _format_shipping_summary_ar(for_secondary=False)
        self.assertIn("الموقف", ship_text)
        self.assertIn("شركة الشحن", ship_text)


if __name__ == "__main__":
    unittest.main()
