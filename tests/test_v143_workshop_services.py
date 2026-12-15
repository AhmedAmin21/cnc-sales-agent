"""Offline verification for candidate/v1.4.3 workshop_services skill & compound/nuanced service routing ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v143_workshop_services.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine, _detect_workshop_service_topics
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
                sku: ERPItemLive(item_code=sku, price_egp=210.0, unreserved_stock=10.0, in_stock=True)
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV143WorkshopServices(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v143.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_1_skill_file_strictly_grounded_in_company_facts(self) -> None:
        txt = load_skill_text("workshop_services")
        self.assertIsNotNone(txt)
        assert txt is not None
        self.assertIn("تقصير", txt)
        self.assertIn("عمود", txt)
        self.assertIn("الشارع الحربي", txt)
        self.assertIn("الموقف", txt)
        # Strictly NO unverified old WhatsApp chat rules
        self.assertNotIn("120", txt)
        self.assertNotIn("يدوى", txt)
        self.assertNotIn("يدوي", txt)

    def test_2_compound_service_question_does_not_drop_bit_shortening(self) -> None:
        # Even if Reader only sets company_topic="resharpening", engine must detect BOTH topics
        # and route to Writer with workshop_services skill instead of single-topic fast-path.
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="company_info",
                    company_topic="resharpening",
                )
            ]
        )
        res, _ = eng.run_turn("بتعملوا سن للبنط أو تقصير لطول البنطة؟", session_id="s_compound")
        self.assertFalse(res.fast_path)
        self.assertEqual(res.dialog_rule_fired, "workshop_services_writer")
        self.assertEqual(len(w.decisions), 1)
        dec = w.decisions[0]
        self.assertEqual(dec.active_skill, "workshop_services")
        self.assertEqual(dec.grouped_variants, [])
        assert dec.company_fact_snippet is not None
        self.assertIn("resharpening", dec.company_fact_snippet)
        self.assertIn("bit_shortening", dec.company_fact_snippet)

    def test_3_nuanced_resharpening_custom_mfg_and_shipping_timing(self) -> None:
        # (a) Nuanced resharpening ("ينفع اسن بنط ال4مم"), even if Reader marks direct_product
        eng1, w1 = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    company_topic="resharpening",
                    items=[RequestedItemSpec(ced_mm=4.0, field_sources={"ced_mm": "explicit"})],
                )
            ]
        )
        r1, _ = eng1.run_turn("ينفع اسن بنط ال4مم", session_id="s_resharp4")
        self.assertFalse(r1.fast_path)
        self.assertEqual(r1.dialog_rule_fired, "workshop_services_writer")
        self.assertEqual(w1.decisions[0].active_skill, "workshop_services")
        self.assertEqual(w1.decisions[0].grouped_variants, [])
        assert w1.decisions[0].company_fact_snippet is not None
        self.assertIn("resharpening", w1.decisions[0].company_fact_snippet)

        # (b) Custom manufacturing ("طيب هحتاج تسعير تصنيع 6mm\n10mm\n12mm\n16mm"),
        #     even if Reader misclassifies as quotation_request due to "تسعير"
        eng2, w2 = self._make_engine(
            [
                ReaderOutput(
                    intent="quotation_request",
                    wants_price=True,
                    items=[
                        RequestedItemSpec(ced_mm=6.0, field_sources={"ced_mm": "explicit"}),
                        RequestedItemSpec(ced_mm=10.0, field_sources={"ced_mm": "explicit"}),
                        RequestedItemSpec(ced_mm=12.0, field_sources={"ced_mm": "explicit"}),
                        RequestedItemSpec(ced_mm=16.0, field_sources={"ced_mm": "explicit"}),
                    ],
                )
            ]
        )
        r2, _ = eng2.run_turn("طيب هحتاج تسعير تصنيع 6mm\n10mm\n12mm\n16mm", session_id="s_custom")
        self.assertFalse(r2.fast_path)
        self.assertEqual(r2.dialog_rule_fired, "workshop_services_writer")
        self.assertEqual(w2.decisions[0].active_skill, "workshop_services")
        self.assertEqual(w2.decisions[0].grouped_variants, [])
        assert w2.decisions[0].company_fact_snippet is not None
        self.assertIn("custom_manufacturing", w2.decisions[0].company_fact_snippet)

        # (c) Shipping timing edge question ("لو شحنا انهاردة يوصل بكرة ولا بعد بكرة بأمر الله")
        eng3, w3 = self._make_engine(
            [
                ReaderOutput(
                    intent="company_info",
                    company_topic="shipping",
                )
            ]
        )
        r3, _ = eng3.run_turn("لو شحنا انهاردة يوصل بكرة ولا بعد بكرة بأمر الله", session_id="s_ship_edge")
        self.assertFalse(r3.fast_path)
        self.assertEqual(r3.dialog_rule_fired, "workshop_services_writer")
        self.assertEqual(w3.decisions[0].active_skill, "workshop_services")
        self.assertEqual(w3.decisions[0].grouped_variants, [])
        assert w3.decisions[0].company_fact_snippet is not None
        self.assertIn("shipping", w3.decisions[0].company_fact_snippet)

    def test_4_simple_single_topic_company_fast_paths_unchanged(self) -> None:
        # Simple shipping (A05 T3), location/hours (A17), and direct resharpening (A18) stay Fast-Path
        eng, w = self._make_engine(
            [
                ReaderOutput(intent="company_info", company_topic="shipping"),
                ReaderOutput(intent="company_info", company_topic="location_hours"),
                ReaderOutput(intent="company_info", company_topic="resharpening"),
            ]
        )
        r_ship, _ = eng.run_turn("هو الشحن لطنطا بيكون إزاي؟", session_id="s_fp1")
        self.assertTrue(r_ship.fast_path)
        self.assertEqual(r_ship.dialog_rule_fired, "company_shipping_fast_path")

        r_loc, _ = eng.run_turn("عنوانكم فين ومواعيد الشغل إمتى؟", session_id="s_fp2")
        self.assertTrue(r_loc.fast_path)
        self.assertEqual(r_loc.dialog_rule_fired, "company_location_hours_fast_path")

        r_rs, _ = eng.run_turn("عندي 4 بنط كربيد عايز أسنهم", session_id="s_fp3")
        self.assertTrue(r_rs.fast_path)
        self.assertEqual(r_rs.dialog_rule_fired, "company_resharpening_fast_path")
        self.assertEqual(len(w.decisions), 0)

    def test_5_cutting_bit_turns_keep_skill_none_and_no_flute_false_positive(self) -> None:
        # "سن واحد" means 1-flute, MUST NOT trigger resharpening or workshop_services!
        topics = _detect_workshop_service_topics(
            "عايز بنطة ألومنيوم سن واحد 6 مم كعب 6",
            ReaderOutput(intent="direct_product"),
        )
        self.assertEqual(topics, [])

        eng, w = self._make_engine(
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
        res, _ = eng.run_turn("عايز بنطة ألومنيوم سن واحد 6 مم كعب 6", session_id="s_cut_bit")
        self.assertEqual(res.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w.decisions), 1)
        self.assertIsNone(w.decisions[0].active_skill)


if __name__ == "__main__":
    unittest.main()
