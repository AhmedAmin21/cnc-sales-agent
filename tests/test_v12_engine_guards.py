"""Offline TestClient & unit verification for v1.2 deterministic engine guards ($0.00 LLM spend).
Uses strictly synthetic customer placeholders (no personal names/phones/addresses).
Runnable with: .venv/Scripts/python.exe -m unittest -v tests/test_v12_engine_guards.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import patch

from fastapi.testclient import TestClient

import src.api as api_mod
from src.engine import CoreEngine, _is_pre_reader_safety_emergency
from src.schemas import (
    CartItem,
    CustomerInfo,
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
    """Deterministic stub Reader — raises if called when Pre-Reader Fast-Path should have handled it."""

    def __init__(self, responses: Optional[List[ReaderOutput]] = None, forbid_call: bool = False) -> None:
        self.responses = list(responses or [])
        self.forbid_call = forbid_call
        self.calls: List[str] = []

    def read_with_usage(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[Sequence[Dict[str, str]]] = None,
    ) -> Tuple[ReaderOutput, float, LLMUsage]:
        self.calls.append(message)
        if self.forbid_call:
            raise AssertionError(f"StubReader must NOT be called for Pre-Reader Fast-Path message: {message!r}")
        if not self.responses:
            raise AssertionError(f"Unexpected StubReader call: {message!r}")
        return self.responses.pop(0), 1.0, LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15, cost_usd=0.0)


class StubWriter:
    """Deterministic stub Writer capturing the exact DialogDecision payload."""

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
    """Deterministic stub ERP client returning in-stock prices without network calls."""

    def __init__(self, in_stock: bool = True) -> None:
        self.in_stock = in_stock

    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        live: Dict[str, ERPItemLive] = {}
        for sku in item_codes:
            live[sku] = ERPItemLive(
                item_code=sku,
                price_egp=150.0,
                unreserved_stock=10.0 if self.in_stock else 0.0,
                in_stock=self.in_stock,
            )
        return live, None, 1.0

    def create_draft_quotation(
        self,
        *,
        cart: Sequence[CartItem],
        customer: CustomerInfo,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return {
            "ok": True,
            "dry_run": True,
            "quotation_id": "DRY-QTN-TEST-001",
            "docstatus": 0,
        }


class TestV12EngineGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(
        self,
        reader: StubReader,
        writer: Optional[StubWriter] = None,
        erp: Optional[StubERP] = None,
    ) -> Tuple[CoreEngine, StubWriter]:
        w = writer or StubWriter()
        e = erp or StubERP()
        tel = TelemetryStore(db_path=self.tmp_path / "test_telemetry.sqlite3")
        eng = CoreEngine(reader=reader, erp_client=e, telemetry=tel, writer=w)  # type: ignore[arg-type]
        return eng, w

    def test_1_pre_reader_safety_guard_and_false_positive_protection(self) -> None:
        # (a) Emergency trigger -> Pre-Reader Fast-Path (<5ms, 0 tokens, $0.00, Reader NEVER called)
        reader = StubReader(forbid_call=True)
        eng, _ = self._make_engine(reader)
        resp, _ = eng.run_turn("المكنه ولعت", session_id="s_safety_1")
        self.assertEqual(resp.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertTrue(resp.fast_path)
        self.assertEqual(resp.usage.total_tokens, 0)
        self.assertEqual(resp.usage.cost_usd, 0.0)
        self.assertEqual(resp.reader_latency_ms, 0.0)
        self.assertEqual(len(reader.calls), 0)
        self.assertIn("وقف", resp.bubbles[0])

        # (b) Preventive phrasing -> MUST NOT trigger safety stop!
        self.assertFalse(_is_pre_reader_safety_emergency("بلاستيك ناشف بس ميحرقش البنطة"))
        self.assertFalse(_is_pre_reader_safety_emergency("عايز بنطة عشان ميتحرقش الخشب"))
        self.assertFalse(_is_pre_reader_safety_emergency("تقطيع من غير حرق"))

        reader2 = StubReader(
            responses=[
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="acrylic", field_sources={"workpiece": "explicit"})],
                )
            ]
        )
        eng2, writer2 = self._make_engine(reader2)
        resp2, _ = eng2.run_turn("بلاستيك ناشف بس ميحرقش البنطة", session_id="s_safety_fp")
        self.assertNotEqual(resp2.dialog_rule_fired, "safety_stop_immediate_fast_path")
        self.assertEqual(len(reader2.calls), 1)
        self.assertFalse(writer2.decisions[-1].safety_stop_required)

    def test_2_pending_question_bare_number_slot_binding(self) -> None:
        reader = StubReader(
            responses=[
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[
                        RequestedItemSpec(
                            workpiece="acrylic",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            field_sources={"workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                ),
                # Simulate Reader misassigning bare "35" to cel_mm=35.0 on Turn 2
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(cel_mm=35.0, field_sources={"cel_mm": "explicit"})],
                ),
            ]
        )
        eng, _ = self._make_engine(reader)
        resp1, state1 = eng.run_turn("عايز بنطة أكريليك 6 مم كعب 6", session_id="s_slot")
        self.assertEqual(resp1.dialog_rule_fired, "bundle_missing_specs_one_message")
        self.assertEqual(state1.pending_spec_field, "board_thickness_mm")

        resp2, state2 = eng.run_turn("35", session_id="s_slot", state=state1)
        self.assertIsNone(state2.pending_spec_field)
        self.assertIsNotNone(state2.confirmed_specs)
        assert state2.confirmed_specs is not None
        self.assertEqual(state2.confirmed_specs.board_thickness_mm, 35.0)
        self.assertIsNone(state2.confirmed_specs.cel_mm)
        self.assertEqual(resp2.dialog_rule_fired, "smart_grouped_products")

    def test_3_post_quotation_context_reset(self) -> None:
        state = SessionState(
            session_id="s_post_q",
            active_intent="quotation_request",
            commercial_stage="quotation_draft",
            pending_quotation_confirmation=True,
            confirmed_specs=RequestedItemSpec(
                family_code="EM",
                workpiece="mdf",
                ced_mm=6.0,
                shank_d_mm=8.0,
                board_thickness_mm=18.0,
                field_sources={"workpiece": "explicit", "shank_d_mm": "explicit", "board_thickness_mm": "explicit"},
            ),
            quotation_cart=[
                CartItem(
                    sku="C-100109",
                    item_name="C-EM6-2F-D8-L60",
                    label_ar="بنطة تقطيع 6 مم",
                    qty=2,
                    unit_price=150.0,
                    line_total=300.0,
                )
            ],
            customer_info=CustomerInfo(
                full_name="Test Customer",
                phone="01000000000",
                address="Test City - Industrial Zone",
            ),
        )
        reader = StubReader(
            responses=[
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(workpiece="aluminum", flutes=1, ced_mm=3.0, field_sources={"workpiece": "explicit", "flutes": "explicit", "ced_mm": "explicit"}),
                        RequestedItemSpec(workpiece="aluminum", flutes=1, ced_mm=4.0, field_sources={"workpiece": "explicit", "flutes": "explicit", "ced_mm": "explicit"}),
                        RequestedItemSpec(workpiece="aluminum", flutes=1, ced_mm=6.0, field_sources={"workpiece": "explicit", "flutes": "explicit", "ced_mm": "explicit"}),
                    ],
                )
            ]
        )
        eng, _ = self._make_engine(reader)
        # Turn 1: confirm draft via Pre-Reader Fast-Path
        r1, state1 = eng.run_turn("ايوا", session_id="s_post_q", state=state)
        self.assertEqual(r1.dialog_rule_fired, "quotation_draft_created")
        self.assertEqual(state1.commercial_stage, "post_quotation")
        self.assertIsNotNone(state1.last_created_quotation)
        self.assertIsNone(state1.confirmed_specs)

        # Post-quotation explicit SKU request still works via last_created_quotation ($0.00 Fast-Path)
        r_sku, _ = eng.run_turn("ممكن كود البنطة", session_id="s_post_q", state=state1)
        self.assertEqual(r_sku.dialog_rule_fired, "explicit_sku_request_fast_path")
        self.assertIn("C-100109", r_sku.bubbles[0])

        # Turn 2: brand-new inquiry MUST NOT inherit old shank_d_mm=8 or board_thickness_mm=18
        r2, state2 = eng.run_turn("المونيوم 1 ريشة 3 و4 و6 ملي", session_id="s_post_q", state=state1)
        self.assertIsNotNone(state2.confirmed_specs)
        assert state2.confirmed_specs is not None
        self.assertIsNone(state2.confirmed_specs.shank_d_mm)
        self.assertIsNone(state2.confirmed_specs.board_thickness_mm)
        self.assertEqual(state2.confirmed_specs.workpiece, "aluminum")
        self.assertEqual(r2.dialog_rule_fired, "smart_grouped_products")

    def test_4_browse_escape_hatch_and_anti_repeat_guard(self) -> None:
        reader = StubReader(
            responses=[
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="acrylic", field_sources={"workpiece": "explicit"})],
                ),
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="acrylic", field_sources={"workpiece": "context"})],
                ),
            ]
        )
        eng, _ = self._make_engine(reader)
        r1, s1 = eng.run_turn("عايز بنطة للأكريليك", session_id="s_browse")
        self.assertEqual(r1.dialog_rule_fired, "bundle_missing_specs_one_message")
        self.assertIsNotNone(s1.last_asked_missing_sig)

        r2, _ = eng.run_turn("شوف اللي عندك", session_id="s_browse", state=s1)
        self.assertEqual(r2.dialog_rule_fired, "browse_escape_or_anti_repeat_fast_path")
        self.assertTrue(r2.fast_path)
        self.assertIn("الكعوب المتاحة حالياً في المخزن", r2.bubbles[0])

        # Pure anti-repeat without browse wording
        reader_rep = StubReader(
            responses=[
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="mdf", field_sources={"workpiece": "explicit"})],
                ),
                ReaderOutput(
                    intent="recommendation_incomplete",
                    items=[RequestedItemSpec(workpiece="mdf", field_sources={"workpiece": "context"})],
                ),
            ]
        )
        eng_rep, _ = self._make_engine(reader_rep)
        ra1, sa1 = eng_rep.run_turn("عايز بنطة MDF", session_id="s_rep")
        self.assertEqual(ra1.dialog_rule_fired, "bundle_missing_specs_one_message")
        ra2, _ = eng_rep.run_turn("مش متأكد بصراحة", session_id="s_rep", state=sa1)
        self.assertEqual(ra2.dialog_rule_fired, "browse_escape_or_anti_repeat_fast_path")
        self.assertTrue(ra2.fast_path)

    def test_5_stateful_troubleshooting_sku_grounding_and_handoff(self) -> None:
        prior_state = SessionState(
            session_id="s_tb",
            confirmed_specs=RequestedItemSpec(
                exact_sku="H-102655",
                workpiece="acrylic",
                field_sources={"exact_sku": "explicit", "workpiece": "explicit"},
            ),
        )
        reader = StubReader(
            responses=[
                # Simulate Reader wrongly guessing tool_material="C" and workpiece="aluminum" on Turn 1
                ReaderOutput(
                    intent="troubleshooting",
                    troubleshooting_symptom="broken_bit",
                    items=[
                        RequestedItemSpec(
                            exact_sku="H-102655",
                            tool_material="C",
                            workpiece="aluminum",
                            field_sources={"exact_sku": "context", "tool_material": "inferred", "workpiece": "inferred"},
                        )
                    ],
                )
            ]
        )
        eng, writer = self._make_engine(reader)

        # Turn 1: grounds tool_material="HSS" from catalog_clean.json, keeps workpiece="acrylic"
        _, s1 = eng.run_turn("البنطة H-102655 اتكسرت مني", session_id="s_tb", state=prior_state)
        self.assertEqual(s1.troubleshooting_turns, 1)
        self.assertIsNotNone(s1.confirmed_specs)
        assert s1.confirmed_specs is not None
        self.assertEqual(s1.confirmed_specs.tool_material, "HSS")
        self.assertEqual(s1.confirmed_specs.workpiece, "acrylic")
        self.assertEqual(writer.decisions[-1].already_confirmed_specs.get("tool_material"), "HSS")
        self.assertEqual(writer.decisions[-1].already_confirmed_specs.get("workpiece"), "acrylic")

        # Turn 2: bare "ايوا" -> escalates immediately to human technical support on Fast-Path ($0.00)
        r2, s2 = eng.run_turn("ايوا", session_id="s_tb", state=s1)
        self.assertEqual(r2.dialog_rule_fired, "troubleshooting_human_handoff_fast_path")
        self.assertTrue(r2.fast_path)
        self.assertEqual(r2.usage.total_tokens, 0)
        self.assertIn("الدعم الفني", r2.bubbles[0])
        self.assertEqual(s2.troubleshooting_turns, 2)

        # Frustration wording on Turn 1 -> immediate human handoff
        reader_f = StubReader(
            responses=[ReaderOutput(intent="troubleshooting", troubleshooting_symptom="broken_bit")]
        )
        eng_f, _ = self._make_engine(reader_f)
        rf, _ = eng_f.run_turn("حسبي الله البنطة خسرتني اللوح", session_id="s_frust")
        self.assertEqual(rf.dialog_rule_fired, "troubleshooting_human_handoff_fast_path")
        self.assertTrue(rf.fast_path)

    def test_6_exact_spec_unavailable_flag(self) -> None:
        reader = StubReader(
            responses=[
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="ALEM",
                            workpiece="aluminum",
                            ced_mm=20.0,
                            field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        eng, writer = self._make_engine(reader)
        resp, _ = eng.run_turn("عايز بنطة ألومنيوم قطر 20 مم", session_id="s_unavail")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        unavail = writer.decisions[-1].exact_spec_unavailable
        self.assertTrue(any(u["field"] == "ced_mm" and u["requested_value"] == 20.0 for u in unavail))

    def test_7_fastapi_testclient_end_to_end_and_v11_regressions(self) -> None:
        # (a) Schema coercion regression check (v1.1)
        coerced = RequestedItemSpec.model_validate(
            {"operation": "surfacing", "field_sources": {"quantity": "default"}}
        )
        self.assertEqual(coerced.family_code, "SURFACING")
        self.assertIsNone(coerced.operation)
        self.assertEqual(coerced.field_sources["quantity"], "inferred")

        # (b) FastAPI TestClient: Pre-Reader Safety + Pre-Reader Greeting ($0.00, 0 tokens)
        reader = StubReader(forbid_call=True)
        eng, _ = self._make_engine(reader)
        with patch.object(api_mod, "get_engine", return_value=eng):
            client = TestClient(api_mod.app)

            r_greet = client.post("/chat", json={"session_id": "tc_greet", "message": "السلام عليكم"})
            self.assertEqual(r_greet.status_code, 200)
            self.assertEqual(r_greet.json()["dialog_rule_fired"], "chitchat_greeting_fast_path")
            self.assertEqual(r_greet.json()["usage"]["total_tokens"], 0)

            r_safe = client.post("/chat", json={"session_id": "tc_safety", "message": "المكنه ولعت"})
            self.assertEqual(r_safe.status_code, 200)
            body = r_safe.json()
            self.assertEqual(body["dialog_rule_fired"], "safety_stop_immediate_fast_path")
            self.assertTrue(body["fast_path"])
            self.assertEqual(body["usage"]["total_tokens"], 0)
            self.assertEqual(body["usage"]["cost_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
