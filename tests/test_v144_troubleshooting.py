"""Offline verification for candidate/v1.4.4 troubleshooting_deep skill & routing ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v144_troubleshooting.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine, _is_non_emergency_troubleshooting_complaint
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
        out = WriterOutput(bubbles=[f"[stub:{decision.dialog_rule_fired}|skill={decision.active_skill}]"])
        return out, out.model_dump(), "passed", [], 1.0, LLMUsage()


class StubERP:
    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(item_code=sku, price_egp=210.0, unreserved_stock=10.0, in_stock=True)
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV144Troubleshooting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubReader, StubWriter]:
        r = StubReader(responses or [])
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v144.sqlite3")
        eng = CoreEngine(
            reader=r,  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, r, w

    def test_1_skill_file_loads_and_covers_core_diagnostics(self) -> None:
        txt = load_skill_text("troubleshooting_deep")
        self.assertIsNotNone(txt)
        assert txt is not None
        self.assertIn("كعب 8 مم", txt)
        self.assertIn("0.008", txt)
        self.assertIn("220 فولت", txt)
        self.assertIn("بتتلم", txt)
        self.assertIn("ممنوع تماماً", txt)

    def test_2_smoke_and_burn_hits_pre_reader_safety_stop_at_zero_cost(self) -> None:
        eng, r, w = self._make_engine([])
        resp, _ = eng.run_turn(
            "البنطة بتحرق الخشب وبتطلع دخان وأنا شغال على خشب طبيعي، أعمل إيه؟",
            session_id="s_safety_smoke",
        )
        self.assertTrue(resp.fast_path)
        self.assertEqual(resp.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertEqual(r.calls, 0)
        self.assertEqual(len(w.decisions), 0)
        self.assertEqual(resp.usage.cost_usd, 0.0)
        self.assertIn("وقف الماكينة فوراً", resp.bubbles[0])

    def test_3_snapping_dulling_and_chatter_attach_troubleshooting_deep_with_no_sku_dump(self) -> None:
        # (a) 6mm shank 6 breaking — even if Reader classifies as direct_product
        eng1, _, w1 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(ced_mm=6.0, shank_d_mm=6.0, field_sources={"ced_mm": "explicit", "shank_d_mm": "explicit"})],
                )
            ]
        )
        r1, _ = eng1.run_turn("6 ملي كعب 6 بتكسر في الشغل", session_id="s_snap6")
        self.assertFalse(r1.fast_path)
        self.assertEqual(r1.dialog_rule_fired, "troubleshooting_carbide_snap")
        self.assertEqual(w1.decisions[0].active_skill, "troubleshooting_deep")
        self.assertEqual(w1.decisions[0].grouped_variants, [])

        # (b) Rapid dulling — even if Reader classifies as product_followup
        eng2, _, w2 = self._make_engine([ReaderOutput(intent="product_followup")])
        r2, _ = eng2.run_turn("ضعيفه في شغلي وبتتلم بسرعه", session_id="s_dull")
        self.assertFalse(r2.fast_path)
        self.assertEqual(r2.dialog_rule_fired, "troubleshooting_rapid_dulling")
        self.assertEqual(w2.decisions[0].active_skill, "troubleshooting_deep")
        self.assertEqual(w2.decisions[0].grouped_variants, [])

        # (c) Chatter / rough surface
        eng3, _, w3 = self._make_engine(
            [ReaderOutput(intent="troubleshooting", troubleshooting_symptom="رعشة واهتزاز")]
        )
        r3, _ = eng3.run_turn("في رعشة واهتزاز جامد في الشغل والسطح طالع مش نضيف", session_id="s_chatter")
        self.assertFalse(r3.fast_path)
        self.assertEqual(r3.dialog_rule_fired, "troubleshooting_rough_surface_chatter")
        self.assertEqual(w3.decisions[0].active_skill, "troubleshooting_deep")
        self.assertEqual(w3.decisions[0].grouped_variants, [])

    def test_4_cutting_bit_turns_keep_skill_none_and_no_false_positives(self) -> None:
        # Chamfer bit name "كسر سوكة" and preventive "عشان متتكسرش" MUST NOT trigger troubleshooting
        self.assertFalse(_is_non_emergency_troubleshooting_complaint("عاوز بنطة حلايا كسر سوكة 6 مم"))
        self.assertFalse(_is_non_emergency_troubleshooting_complaint("عاوز بنطة 6 مم كعب 8 عشان متتكسرش في الشغل"))

        eng, _, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="aluminum",
                            flutes=1,
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            field_sources={
                                "family_code": "explicit",
                                "workpiece": "explicit",
                                "flutes": "explicit",
                                "ced_mm": "explicit",
                                "shank_d_mm": "explicit",
                            },
                        )
                    ],
                )
            ]
        )
        res, _ = eng.run_turn("عايز بنطة ألومنيوم 1 ريشة 6 مم كعب 6", session_id="s_normal_bit")
        self.assertEqual(res.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w.decisions), 1)
        self.assertIsNone(w.decisions[0].active_skill)


if __name__ == "__main__":
    unittest.main()
