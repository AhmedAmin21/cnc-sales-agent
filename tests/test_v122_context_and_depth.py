"""Offline verification for v1.2.2 context isolation, PROFILE intake gate, deep-cut filtering/ordering, and same-material durability hint ($0.00 LLM spend).
Reproduces exact bugs diagnosed from wa_b6e3dvb (Traces #216, #217, #219).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v122_context_and_depth.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine, _select_approved_guidance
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
                sku: ERPItemLive(item_code=sku, price_egp=210.0, unreserved_stock=12.0, in_stock=True)
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV122ContextAndDepth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v122.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_1a_post_safety_context_reset(self) -> None:
        stale_state = SessionState(
            session_id="s_post_safety",
            confirmed_specs=RequestedItemSpec(
                family_code="ALEM",
                workpiece="acrylic",
                ced_mm=20.0,
                shank_d_mm=6.0,
                field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit"},
            ),
            displayed_products=[
                DisplayedProduct(position=1, sku="C-100215", item_name="C-ALEM6", family_code="ALEM", material_code="C", price_egp=210.0, available_qty=5.0)
            ],
        )
        eng, _ = self._make_engine()
        resp, state_after = eng.run_turn("المكنة ولعت", session_id="s_post_safety", state=stale_state)
        self.assertEqual(resp.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertIsNone(state_after.confirmed_specs)
        self.assertEqual(state_after.displayed_products, [])
        self.assertEqual(state_after.pending_question_fields, [])
        self.assertIsNone(state_after.pending_spec_field)

    def test_1b_family_switch_strips_inherited_context_slots(self) -> None:
        # Prior state had ALEM + acrylic + ced_mm=20.0 (exact Trace #219 setup)
        prior_state = SessionState(
            session_id="s_fam_switch",
            confirmed_specs=RequestedItemSpec(
                family_code="ALEM",
                workpiece="acrylic",
                ced_mm=20.0,
                flutes=1,
                field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "flutes": "explicit"},
            ),
        )
        # Simulate Reader copying ced_mm=20.0 & workpiece="acrylic" as "context" while switching to PROFILE
        reader_out = ReaderOutput(
            intent="direct_product",
            items=[
                RequestedItemSpec(
                    family_code="PROFILE",
                    operation="profiling",
                    ced_mm=20.0,
                    workpiece="acrylic",
                    field_sources={
                        "family_code": "explicit",
                        "operation": "explicit",
                        "ced_mm": "context",
                        "workpiece": "context",
                    },
                )
            ],
        )
        eng, writer = self._make_engine([reader_out])
        resp, state_after = eng.run_turn(
            "عاوز بنطه اعمل نقش و تزيين شبابيك و أبواب",
            session_id="s_fam_switch",
            state=prior_state,
        )
        # Stale ced_mm=20.0 & workpiece=acrylic MUST be stripped
        assert state_after.confirmed_specs is not None
        self.assertIsNone(state_after.confirmed_specs.ced_mm)
        self.assertIsNone(state_after.confirmed_specs.workpiece)
        self.assertEqual(state_after.confirmed_specs.family_code, "PROFILE")

        # Fix 2: Broad PROFILE ask MUST route to intake (ZERO premature prices) with profile_bits_handoff
        self.assertEqual(resp.dialog_rule_fired, "bundle_missing_specs_one_message")
        self.assertEqual(resp.verified_prices, [])
        dec = writer.decisions[-1]
        self.assertEqual(dec.action, "ask_missing_specs")
        self.assertNotIn("ced_mm", dec.already_confirmed_specs)
        self.assertNotIn("workpiece", dec.already_confirmed_specs)
        assert dec.approved_guidance is not None
        self.assertIn("profile_bits_handoff", [g["id"] for g in dec.approved_guidance])

    def test_3_deep_cut_min_cel_filtering_rigidity_ordering_and_stepdown_warning(self) -> None:
        # Depth 20 mm on ALEM acrylic with unspecified ced_mm
        reader_out = ReaderOutput(
            intent="direct_product",
            items=[
                RequestedItemSpec(
                    family_code="ALEM",
                    workpiece="acrylic",
                    flutes=1,
                    board_thickness_mm=20.0,
                    field_sources={
                        "family_code": "inferred",
                        "workpiece": "explicit",
                        "flutes": "inferred",
                        "board_thickness_mm": "explicit",
                    },
                )
            ],
        )
        eng, writer = self._make_engine([reader_out])
        resp, state_after = eng.run_turn(
            "عاوز بنطة بلاستيك ناشف أنزل بيها 20 ملم",
            session_id="s_deep20",
        )
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertTrue(len(state_after.displayed_products) > 0)

        # (a) Every displayed candidate MUST have cel_mm >= 20 mm (cel=17 mm filtered out!)
        for dp in state_after.displayed_products:
            cel = dp.specs.get("cel_mm")
            self.assertIsNotNone(cel)
            self.assertGreaterEqual(float(cel), 20.0)

        # (b) Deep-cut rigidity ordering: larger diameters ranked first (e.g. 8 mm before 6 mm before 5 mm)
        ceds = [float(dp.specs["ced_mm"]) for dp in state_after.displayed_products if dp.specs.get("ced_mm") is not None]
        self.assertTrue(len(ceds) >= 2)
        self.assertGreaterEqual(ceds[0], ceds[-1])
        self.assertGreaterEqual(ceds[0], 6.0)

        # (c) plastic_acrylic_melting injected with step-down warning for >= 12 mm depth
        dec = writer.decisions[-1]
        assert dec.approved_guidance is not None
        self.assertIn("plastic_acrylic_melting", [g["id"] for g in dec.approved_guidance])
        melting_snip = next(g for g in dec.approved_guidance if g["id"] == "plastic_acrylic_melting")
        self.assertTrue(any("مراحل خفيفة" in pt for pt in melting_snip["points_ar"]))

    def test_4_same_material_context_hint_on_durability_followup(self) -> None:
        # All displayed products are Carbide ("C")
        all_carbide_state = SessionState(
            session_id="s_same_mat",
            displayed_products=[
                DisplayedProduct(position=1, sku="C-100215", item_name="C-ALEM6", family_code="ALEM", material_code="C", specs={"ced_mm": 6.0, "cel_mm": 25.0}, price_egp=210.0, available_qty=8.0),
                DisplayedProduct(position=2, sku="C-100220", item_name="C-ALEM8", family_code="ALEM", material_code="C", specs={"ced_mm": 8.0, "cel_mm": 25.0}, price_egp=310.0, available_qty=8.0),
            ],
        )
        ro = ReaderOutput(intent="product_followup")
        guidance = _select_approved_guidance("طب مين يعيش أطول فيهم؟", ro, all_carbide_state)
        assert guidance is not None
        dur = next(g for g in guidance if g["id"] == "durability_comparison")
        self.assertTrue(any("كل البنط المعروضة حالياً كربيد مصمت" in pt for pt in dur["points_ar"]))


if __name__ == "__main__":
    unittest.main()
