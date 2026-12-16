"""Offline verification for candidate/v1.4.5 profile_bits skill, visual index & dual-image attachment ($0.00 LLM spend).
Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v145_profile_bits.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config import ROOT_DIR
from src.engine import CoreEngine, load_profile_index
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
        out = WriterOutput(
            bubbles=[f"[stub:{decision.dialog_rule_fired}|skill={decision.active_skill}]"],
            images=decision.images_to_attach,
        )
        return out, out.model_dump(), "passed", [], 1.0, LLMUsage()


class StubERP:
    def fetch_items_live(self, item_codes: Sequence[str]) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        return (
            {
                sku: ERPItemLive(
                    item_code=sku,
                    price_egp=395.0,
                    unreserved_stock=12.0,
                    in_stock=True,
                    image_url=f"https://erp.cncleaders.com/files/{sku}.jpg",
                )
                for sku in item_codes
            },
            None,
            1.0,
        )


class TestV145ProfileBits(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(self, responses: Optional[List[ReaderOutput]] = None) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v145.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    def test_1_profile_index_and_skill_file_integrity(self) -> None:
        txt = load_skill_text("profile_bits")
        self.assertIsNotNone(txt)
        assert txt is not None
        self.assertIn("1-4Burin", txt)
        self.assertIn("Cutting Forms", txt)
        self.assertIn("Sharp Knife", txt)
        self.assertIn("V Engraving", txt)
        self.assertIn("صورة الرسم بالمقاسات", txt)

        rows = load_profile_index()
        self.assertEqual(len(rows), 128)
        for r in rows:
            self.assertTrue(r["in_catalog"])
            self.assertTrue(bool(r.get("erp_image_url")), f"Missing erp_image_url on {r['item_code']}")
            d_path = r.get("drawing_path")
            self.assertTrue(bool(d_path), f"Missing drawing_path on {r['item_code']}")
            self.assertTrue((ROOT_DIR / str(d_path)).is_file(), f"Missing drawing file: {d_path}")

    def test_2_four_workshop_profile_queries_attach_skill_and_dual_images(self) -> None:
        cases = [
            (
                "عاوز بنطة حلية ضلفة مطبخ كعب 12.7",
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(family_code="PROFILE", shank_d_mm=12.7, field_sources={"family_code": "explicit", "shank_d_mm": "explicit"})],
                ),
                None,
            ),
            (
                "عندكم بنطة ربع دايرة قطر 12 كعب 10؟",
                ReaderOutput(
                    intent="direct_product",
                    is_existence_check=True,
                    items=[RequestedItemSpec(family_code="PROFILE", ced_mm=12.0, shank_d_mm=10.0, field_sources={"ced_mm": "explicit", "shank_d_mm": "explicit"})],
                ),
                "CW-100801",
            ),
            (
                "عاوز ضهر حية مقاس 10 كعب 8",
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(family_code="BB", ced_mm=10.0, shank_d_mm=8.0, field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"})],
                ),
                "CW-100807",
            ),
            (
                "بنطة V زاوية 45 كعب 12.7",
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(family_code="V", angle_deg=45.0, shank_d_mm=12.7, field_sources={"family_code": "explicit", "angle_deg": "explicit", "shank_d_mm": "explicit"})],
                ),
                "CW-101937",
            ),
        ]
        for idx, (msg, ro, expected_sku) in enumerate(cases):
            eng, w = self._make_engine([ro])
            resp, st = eng.run_turn(msg, session_id=f"s_prof_{idx}")
            self.assertEqual(resp.dialog_rule_fired, "profile_index_matched_products", msg)
            self.assertEqual(len(w.decisions), 1)
            dec = w.decisions[0]
            self.assertEqual(dec.active_skill, "profile_bits", msg)
            self.assertGreaterEqual(len(dec.verified_skus), 1, msg)
            self.assertLessEqual(len(dec.verified_skus), 4, msg)
            if expected_sku:
                self.assertIn(expected_sku, dec.verified_skus, msg)
            # Dual visual assets (drawing + ERP photo)
            kinds = {im.kind for im in resp.images}
            self.assertIn("profile_drawing", kinds, msg)
            self.assertIn("erp_photo", kinds, msg)
            for im in resp.images:
                self.assertTrue(bool(im.drawing_path), msg)
                self.assertTrue(bool(im.erp_image_url), msg)
            self.assertTrue(bool(st.displayed_products[0].drawing_path), msg)

    def test_3_followup_photo_request_returns_both_drawing_and_erp_photo(self) -> None:
        eng, _ = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[RequestedItemSpec(family_code="BB", ced_mm=10.0, shank_d_mm=8.0, field_sources={"family_code": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"})],
                ),
                ReaderOutput(intent="product_followup", wants_images=True),
            ]
        )
        _, st1 = eng.run_turn("عاوز ضهر حية مقاس 10 كعب 8", session_id="s_prof_fu")
        r2, _ = eng.run_turn("ممكن صورة الرسم أو صورة البنطة؟", session_id="s_prof_fu", state=st1)
        self.assertEqual(r2.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        kinds = {im.kind for im in r2.images}
        self.assertIn("profile_drawing", kinds)
        self.assertIn("erp_photo", kinds)

    def test_4_broad_profile_ask_clarifies_without_random_sku_dump(self) -> None:
        for idx, msg in enumerate(["عاوز بنطة حلايا للخشب", "عاوز بنطة تشكيل أبواب"]):
            eng, w = self._make_engine(
                [
                    ReaderOutput(
                        intent="recommendation_incomplete",
                        items=[RequestedItemSpec(family_code="PROFILE", workpiece="wood", field_sources={"family_code": "explicit", "workpiece": "explicit"})],
                    )
                ]
            )
            resp, _ = eng.run_turn(msg, session_id=f"s_broad_{idx}")
            self.assertEqual(resp.dialog_rule_fired, "profile_broad_clarify_writer", msg)
            self.assertEqual(len(w.decisions), 1)
            self.assertEqual(w.decisions[0].active_skill, "profile_bits", msg)
            self.assertEqual(w.decisions[0].grouped_variants, [], msg)
            self.assertEqual(resp.images, [], msg)

    def test_5_standard_cutting_bit_turns_keep_skill_none(self) -> None:
        eng, w = self._make_engine(
            [
                ReaderOutput(
                    intent="direct_product",
                    items=[
                        RequestedItemSpec(
                            family_code="EM",
                            workpiece="mdf",
                            ced_mm=6.0,
                            shank_d_mm=6.0,
                            cel_mm=22.0,
                            field_sources={
                                "family_code": "explicit",
                                "workpiece": "explicit",
                                "ced_mm": "explicit",
                                "shank_d_mm": "explicit",
                                "cel_mm": "explicit",
                            },
                        )
                    ],
                )
            ]
        )
        resp, _ = eng.run_turn("عايز بنطة قطع 6 مم كعب 6 سلاح 22 للـ MDF", session_id="s_cut_none")
        self.assertEqual(resp.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(w.decisions), 1)
        self.assertIsNone(w.decisions[0].active_skill)


if __name__ == "__main__":
    unittest.main()
