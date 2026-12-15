"""Offline verification for candidate/v1.4 On-Demand Skills + sales_and_objections routing ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v14_skills.py
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import patch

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
from src.skills import build_skill_payload, load_skill_text
from src.telemetry import TelemetryStore
from src.writer import EgyptianWriter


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
    def __init__(self, only_sku_diam_8: bool = False) -> None:
        self.only_sku_diam_8 = only_sku_diam_8

    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        out: Dict[str, ERPItemLive] = {}
        for sku in item_codes:
            if self.only_sku_diam_8:
                # Only mark 8 mm SKUs as in stock to test single-option browse_escape deterministically
                in_stk = ("8" in sku) or sku.startswith("H-100")
            else:
                in_stk = True
            out[sku] = ERPItemLive(
                item_code=sku,
                price_egp=185.0,
                unreserved_stock=10.0 if in_stk else 0.0,
                in_stock=in_stk,
            )
        return out, None, 1.0


class TestV14Skills(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(
        self,
        responses: Optional[List[ReaderOutput]] = None,
        erp: Optional[StubERP] = None,
    ) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v14.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=erp or StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_1_skill_loader_and_zero_overhead_on_standard_turns(self) -> None:
        txt = load_skill_text("sales_and_objections")
        self.assertIsNotNone(txt)
        assert txt is not None
        self.assertIn("اعتراضات السعر", txt)
        self.assertIsNone(build_skill_payload(None))
        self.assertIsNone(build_skill_payload("nonexistent_skill"))
        self.assertIsNone(build_skill_payload("../etc/passwd"))

        # Verify standard catalog turn passes active_skill=None (0 extra tokens in Writer payload!)
        eng, writer = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="EM",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                        )
                    ],
                )
            ]
        )
        resp, _ = eng.run_turn("عايز اند ميل 6 مم كعب 6", session_id="s_std")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(writer.decisions[-1].active_skill)

        # Verify EgyptianWriter omits "active_skill" key from payload_json when active_skill is None
        captured_payloads: List[str] = []
        real_writer = EgyptianWriter()
        with patch.object(
            real_writer,
            "_call_llm",
            side_effect=lambda p: (captured_payloads.append(p) or ('{"bubbles": ["تمام"]}', LLMUsage())),
        ):
            real_writer.write_checked(
                user_message="عايز اند ميل 6 مم كعب 6",
                decision=DialogDecision(action="show_products", dialog_rule_fired="smart_grouped_products"),
            )
            real_writer.write_checked(
                user_message="ليه اول واحدة غالية كدا",
                decision=DialogDecision(
                    action="product_followup_qa",
                    dialog_rule_fired="displayed_reference_qa_writer",
                    active_skill="sales_and_objections",
                ),
            )
        p_std = json.loads(captured_payloads[0])
        p_skill = json.loads(captured_payloads[1])
        self.assertNotIn("active_skill", p_std)
        self.assertIn("active_skill", p_skill)
        self.assertEqual(p_skill["active_skill"]["skill_name"], "sales_and_objections")

    def test_2_explicit_recommendation_and_single_option_browse_escape(self) -> None:
        # (a) Explicit "رشحلي" with known natural_wood + depth + shank -> smart_grouped_products + sales_and_objections
        prior = SessionState(
            session_id="s_rec",
            confirmed_specs=RequestedItemSpec(
                workpiece="natural_wood",
                tool_material="HSS",
                board_thickness_mm=25.0,
                cel_mm=18.0,
                shank_d_mm=8.0,
                field_sources={"workpiece": "explicit", "board_thickness_mm": "explicit", "shank_d_mm": "explicit"},
            ),
        )
        eng1, w1 = self._make_engine([ReaderOutput(intent="recommendation_incomplete", items=[])])
        r1, _ = eng1.run_turn("رشحلي قطر القطع الأنسب", session_id="s_rec", state=prior)
        self.assertEqual(r1.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(w1.decisions[-1].active_skill, "sales_and_objections")

        # (b) Single-option browse_escape (only 1 diameter covers depth+shank) -> routes to smart_grouped_products + sales_and_objections!
        class SingleDiamERP(StubERP):
            def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
                # Mark ONLY first SKU in stock -> guaranteed 1 distinct in_stock_diams!
                first = item_codes[0] if item_codes else ""
                return (
                    {
                        sku: ERPItemLive(
                            item_code=sku,
                            price_egp=165.0,
                            unreserved_stock=5.0 if sku == first else 0.0,
                            in_stock=(sku == first),
                        )
                        for sku in item_codes
                    },
                    None,
                    1.0,
                )

        prior_single = SessionState(
            session_id="s_single",
            confirmed_specs=RequestedItemSpec(
                workpiece="natural_wood",
                tool_material="HSS",
                board_thickness_mm=25.0,
                shank_d_mm=8.0,
                field_sources={"workpiece": "explicit", "board_thickness_mm": "explicit", "shank_d_mm": "explicit"},
            ),
            last_asked_missing_sig="ced_mm",
        )
        eng2, w2 = self._make_engine(
            [ReaderOutput(intent="recommendation_incomplete", items=[])],
            erp=SingleDiamERP(),
        )
        r2, _ = eng2.run_turn("شوف اللي عندك", session_id="s_single", state=prior_single)
        self.assertEqual(r2.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(w2.decisions[-1].active_skill, "sales_and_objections")

    def test_3_price_objection_attaches_sales_and_objections_skill(self) -> None:
        disp = SessionState(
            session_id="s_price_obj",
            displayed_products=[
                DisplayedProduct(position=1, sku="C-100397", item_name="C-ALEM8", family_code="ALEM", family_name_ar="بنطة ألومنيوم/أكريليك كربيد", material_code="C", specs={"ced_mm": 8.0, "cel_mm": 22.0, "shank_d_mm": 8.0}, price_egp=1045.0, available_qty=8.0),
                DisplayedProduct(position=2, sku="C-100215", item_name="C-ALEM6", family_code="ALEM", family_name_ar="بنطة ألومنيوم/أكريليك كربيد", material_code="C", specs={"ced_mm": 6.0, "cel_mm": 22.0, "shank_d_mm": 6.0}, price_egp=635.0, available_qty=8.0),
            ],
        )
        eng, w = self._make_engine(
            [ReaderOutput(intent="product_followup", referenced_displayed_positions=[1], wants_price=True)]
        )
        r, _ = eng.run_turn("ليه اول واحدة غالية كدا", session_id="s_price_obj", state=disp)
        self.assertFalse(r.fast_path)
        self.assertEqual(r.dialog_rule_fired, "displayed_reference_qa_writer")
        self.assertEqual(w.decisions[-1].active_skill, "sales_and_objections")

    def test_4_material_comparison_without_dimensions_no_product_dump(self) -> None:
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(workpiece="mdf", field_sources={"workpiece": "explicit"})],
                )
            ]
        )
        r, _ = eng.run_turn(
            "إيه الفرق بين بنطة الفيديا والبنطة الكربيد المصمت في تقطيع الـ MDF؟",
            session_id="s_cmp",
        )
        self.assertFalse(r.fast_path)
        self.assertEqual(r.dialog_rule_fired, "material_comparison_qa_writer")
        self.assertEqual(w.decisions[-1].active_skill, "sales_and_objections")
        self.assertEqual(w.decisions[-1].grouped_variants, [])
        self.assertEqual(r.verified_prices, [])


if __name__ == "__main__":
    unittest.main()
