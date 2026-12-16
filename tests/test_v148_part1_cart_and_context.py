"""Offline positive + negative verification for candidate/v1.4.8 Run 1 ($0.00 LLM spend).

Covers:
- Positive 1: Aluminum 4x660 confirmed -> ER25 spanner 180 queried -> additive quotation produces BOTH SKUs (2820 EGP).
- Positive 2: Beechwood 4x135 confirmed -> ALV90 cladding 275 queried -> additive quotation produces BOTH SKUs (815 EGP),
  and repeating "ضيف بنطة الكلادينج كمان" does NOT overwrite beechwood qty to 1.
- Positive 3: Oak 3x145 + ER32 collet 140 + ER32 hex nut 150 -> "اه بس ضيف على الفاتورة 3 بنط اللي اتفقنا عليها..."
  preserves all 3 SKUs (725 EGP) and NEVER multiplies the nut qty by 3.
- Positive 4: price_objection_cheaper_tier_writer registers displayed CW/TCT (245 EGP) in session.displayed_products,
  follow-up "هاخد البنطة كربيد ملحوم" stays on CW/TCT (not solid carbide), and confirmed ER20 persists into
  follow-up "والكولت دقة 0.008".
- Negative 1: Single-item quotation does NOT duplicate the SKU when confirmed twice.
- Negative 2: Updating quantity of the SAME SKU updates quantity in place (2 -> 4).
- Negative 3: Unconfirmed browsed items are NOT leaked into the cart on a fresh topic switch.
- Negative 4: Standard cutting-bit turns still keep skill=None.

Runnable with: .venv/Scripts/python.exe -W ignore -m unittest -v tests/test_v148_part1_cart_and_context.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.engine import CoreEngine
from src.schemas import (
    CustomerInfo,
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
    PRICE_MAP: Dict[str, float] = {
        # Flow 1: Aluminum 6mm + ER25 spanner
        "C-100109": 660.0,
        "C-100215": 620.0,
        "SNW-101132": 180.0,
        # Flow 2: Beechwood 6mm + ALV90 cladding
        "H-100102": 135.0,
        "CW-101933": 275.0,
        # Flow 3: Oak 8mm roughing + ER32 collet + ER32 hex nut
        "H-100609": 145.0,
        "H-102599": 195.0,
        "ERC-100200": 140.0,
        "ERHN-100286": 150.0,
        "ERHN-100179": 200.0,
        # Flow 4: MDF solid carbide + CW cheaper tier + ER20 collets/nuts
        "C-101386": 665.0,
        "C-101962": 550.0,
        "CW-100829": 245.0,
        "CW-102430": 245.0,
        "ERC-102269": 125.0,
        "ERC-100142": 95.0,
        "ERHN-100127": 130.0,
        "ERSN-102815": 110.0,
    }
    IN_STOCK_ONLY: Optional[set] = None

    def __init__(self, in_stock_only: Optional[set] = None) -> None:
        self.in_stock_only = in_stock_only

    def fetch_items_live(
        self, item_codes: Sequence[str]
    ) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        out: Dict[str, ERPItemLive] = {}
        for sku in item_codes:
            if self.in_stock_only is not None:
                in_s = sku in self.in_stock_only
            else:
                in_s = sku in self.PRICE_MAP
            out[sku] = ERPItemLive(
                item_code=sku,
                price_egp=self.PRICE_MAP.get(sku, 350.0) if in_s else None,
                unreserved_stock=20.0 if in_s else 0.0,
                in_stock=in_s,
            )
        return out, None, 1.0

    def normalize_egyptian_phone(self, phone: str) -> str:
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        return digits

    def create_draft_quotation(
        self,
        *,
        cart: Sequence[Any],
        customer: CustomerInfo,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return {"quotation_id": "SAL-QTN-TEST-001", "docstatus": 0, "dry_run": True}


class TestV148Part1CartAndContext(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_engine(
        self,
        responses: Optional[List[ReaderOutput]] = None,
        *,
        in_stock_only: Optional[set] = None,
    ) -> Tuple[CoreEngine, StubWriter]:
        w = StubWriter()
        tel = TelemetryStore(db_path=self.tmp_path / "test_v148_p1.sqlite3")
        eng = CoreEngine(
            reader=StubReader(responses or []),  # type: ignore[arg-type]
            erp_client=StubERP(in_stock_only=in_stock_only),  # type: ignore[arg-type]
            telemetry=tel,
            writer=w,
        )
        return eng, w

    # ------------------------------------------------------------------
    # POSITIVE TESTS (4 Flows)
    # ------------------------------------------------------------------

    def test_pos_1_aluminum_4x660_plus_er25_spanner_180_equals_2820(self) -> None:
        """wa_r5sxfhy: 4x aluminum bits (2640) + ER25 spanner (180) queried mid-flow -> 2820 EGP summary."""
        readers = [
            # T1: aluminum 6mm shank 6
            ReaderOutput(
                intent="direct_product",
                items=[
                    RequestedItemSpec(
                        family_code="ALEM",
                        workpiece="aluminum",
                        operation="cutting",
                        ced_mm=6.0,
                        shank_d_mm=6.0,
                        board_thickness_mm=6.0,
                        field_sources={
                            "family_code": "explicit",
                            "workpiece": "explicit",
                            "operation": "explicit",
                            "ced_mm": "explicit",
                            "shank_d_mm": "explicit",
                            "board_thickness_mm": "explicit",
                        },
                    )
                ],
            ),
            # T2: confirm cel 25, qty 4 for quotation
            ReaderOutput(
                intent="quotation_request",
                quantity=4,
                referenced_attributes={"cel_mm": 25.0},
                items=[
                    RequestedItemSpec(
                        family_code="ALEM",
                        cel_mm=25.0,
                        quantity=4,
                        field_sources={"cel_mm": "explicit", "quantity": "explicit"},
                    )
                ],
            ),
            # T3: wait before quotation, ask for ER25 spanner availability & price
            ReaderOutput(
                intent="direct_product",
                wants_price=True,
                items=[
                    RequestedItemSpec(
                        family_code="SPANNER",
                        er_series="ER25",
                        field_sources={"family_code": "explicit", "er_series": "explicit"},
                    )
                ],
            ),
            # T4: add spanner to the 4 aluminum bits + full customer info
            ReaderOutput(
                intent="quotation_request",
                quantity=4,  # Reader might extract 4 from "الـ 4 بنط الألومنيوم" — MUST NOT apply 4 to spanner!
                customer_info=CustomerInfo(
                    full_name="عميل تجريبي واحد",
                    phone="01100000001",
                    address="العاشر من رمضان",
                ),
                items=[
                    RequestedItemSpec(
                        family_code="SPANNER",
                        er_series="ER25",
                        field_sources={"family_code": "explicit"},
                    )
                ],
            ),
        ]
        eng, _ = self._make_engine(readers, in_stock_only={"C-100109", "C-100215", "SNW-101132"})

        r1, st1 = eng.run_turn(
            "عايز بنطة أقطع بيها ألومنيوم سمك 6 ملي، قطر 6 ملي كعب 6.",
            session_id="s_f1",
        )
        self.assertEqual(r1.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(len(st1.quotation_cart), 0)

        r2, st2 = eng.run_turn(
            "سلاح 25 اعمللي عرض سعر بـ 4 قطع منها.",
            session_id="s_f1",
            state=st1,
        )
        self.assertEqual(r2.dialog_rule_fired, "quotation_collect_customer_info")
        self.assertEqual(len(st2.quotation_cart), 1)
        self.assertEqual(st2.quotation_cart[0].sku, "C-100109")
        self.assertEqual(st2.quotation_cart[0].qty, 4)
        self.assertEqual(st2.quotation_cart[0].line_total, 2640.0)

        r3, st3 = eng.run_turn(
            "استنى ثواني قبل عرض السعر، عندكم مفتاح ربط لصامولة ER25؟ وبكام؟",
            session_id="s_f1",
            state=st2,
        )
        self.assertEqual(r3.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual([p.sku for p in st3.displayed_products], ["SNW-101132"])
        # Cart MUST remain untouched while browsing spanner
        self.assertEqual(len(st3.quotation_cart), 1)

        r4, st4 = eng.run_turn(
            "ممتاز، خلاص ضيف المفتاح على الـ 4 بنط الألومنيوم وابعتلي عرض السعر باسم عميل تجريبي واحد – 01100000001 – العاشر من رمضان.",
            session_id="s_f1",
            state=st3,
        )
        self.assertEqual(r4.dialog_rule_fired, "quotation_draft_summary_confirm")
        cart_by_sku = {c.sku: (c.qty, c.unit_price, c.line_total) for c in st4.quotation_cart}
        self.assertEqual(cart_by_sku["C-100109"], (4, 660.0, 2640.0))
        self.assertEqual(cart_by_sku["SNW-101132"], (1, 180.0, 180.0))
        self.assertEqual(len(st4.quotation_cart), 2)
        summary_text = "\n".join(r4.bubbles)
        self.assertIn("2820", summary_text)
        self.assertIn("2640", summary_text)
        self.assertIn("180", summary_text)

    def test_pos_2_beechwood_4x135_plus_alv90_275_and_repeat_add_no_qty_overwrite(self) -> None:
        """wa_5cptq3o: 4x beechwood (540) + 1x ALV90 cladding (275) = 815 EGP; repeating add never overwrites qty to 1."""
        readers = [
            # T1: 4 beechwood bits
            ReaderOutput(
                intent="direct_product",
                quantity=4,
                items=[
                    RequestedItemSpec(
                        family_code="EM",
                        workpiece="natural_wood",
                        operation="cutting",
                        ced_mm=6.0,
                        shank_d_mm=6.0,
                        board_thickness_mm=18.0,
                        quantity=4,
                        field_sources={
                            "workpiece": "explicit",
                            "operation": "explicit",
                            "ced_mm": "explicit",
                            "shank_d_mm": "explicit",
                            "board_thickness_mm": "explicit",
                            "quantity": "explicit",
                        },
                    )
                ],
            ),
            # T2: quotation request
            ReaderOutput(intent="quotation_request"),
            # T3: wait before quotation, ask for ALV90 cladding
            ReaderOutput(
                intent="direct_product",
                wants_price=True,
                items=[
                    RequestedItemSpec(
                        family_code="ALV",
                        workpiece="cladding",
                        angle_deg=90.0,
                        field_sources={
                            "family_code": "explicit",
                            "workpiece": "explicit",
                            "angle_deg": "explicit",
                        },
                    )
                ],
            ),
            # T4: add 1 cladding bit to the 4 beechwood bits + customer info
            ReaderOutput(
                intent="quotation_request",
                quantity=1,  # Quantity 1 belongs ONLY to ALV90 — MUST NOT overwrite H-100102 qty 4!
                customer_info=CustomerInfo(
                    full_name="عميل تجريبي اتنين",
                    phone="01000000002",
                    address="دمياط الجديدة",
                ),
                items=[
                    RequestedItemSpec(
                        family_code="ALV",
                        quantity=1,
                        field_sources={"family_code": "explicit", "quantity": "explicit"},
                    )
                ],
            ),
            # T5: repeat "ضيف بنطة الكلادينج كمان" — must NOT duplicate ALV90 or overwrite H-100102 qty!
            ReaderOutput(
                intent="quotation_request",
                quantity=1,
                items=[
                    RequestedItemSpec(
                        family_code="ALV",
                        quantity=1,
                        field_sources={"family_code": "explicit", "quantity": "explicit"},
                    )
                ],
            ),
        ]
        eng, _ = self._make_engine(readers, in_stock_only={"H-100102", "CW-101933"})

        r1, st1 = eng.run_turn(
            "عايز 4 بنط حلزوني 6 ملي كعب 6 لتقطيع خشب زان 18 ملي.",
            session_id="s_f2",
        )
        self.assertEqual(r1.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual(st1.last_confirmed_qty, 4)

        r2, st2 = eng.run_turn("تمام اعمللي بيهم عرض سعر", session_id="s_f2", state=st1)
        self.assertEqual(r2.dialog_rule_fired, "quotation_collect_customer_info")
        self.assertEqual([(c.sku, c.qty, c.line_total) for c in st2.quotation_cart], [("H-100102", 4, 540.0)])

        r3, st3 = eng.run_turn(
            "استنى قبل عرض السعر، عندكم بنطة V زاوية 90 للكلادينج؟ وبكام؟",
            session_id="s_f2",
            state=st2,
        )
        self.assertEqual(r3.dialog_rule_fired, "smart_grouped_products")
        self.assertEqual([p.sku for p in st3.displayed_products], ["CW-101933"])

        r4, st4 = eng.run_turn(
            "ضيف واحدة منها على الـ 4 بنط الزان، وابعتلي عرض السعر كله باسم عميل تجريبي اتنين – 01000000002 – دمياط الجديدة.",
            session_id="s_f2",
            state=st3,
        )
        self.assertEqual(r4.dialog_rule_fired, "quotation_draft_summary_confirm")
        cart4 = {c.sku: (c.qty, c.unit_price, c.line_total) for c in st4.quotation_cart}
        self.assertEqual(cart4, {"H-100102": (4, 135.0, 540.0), "CW-101933": (1, 275.0, 275.0)})
        self.assertIn("815", "\n".join(r4.bubbles))

        # Repeat additive turn: MUST keep beechwood qty=4 and ALV90 qty=1 (no duplicate, no overwrite!)
        r5, st5 = eng.run_turn("ضيف بنطة الكلادينج كمان على عرض السعر", session_id="s_f2", state=st4)
        self.assertEqual(r5.dialog_rule_fired, "quotation_draft_summary_confirm")
        cart5 = {c.sku: (c.qty, c.unit_price, c.line_total) for c in st5.quotation_cart}
        self.assertEqual(cart5, {"H-100102": (4, 135.0, 540.0), "CW-101933": (1, 275.0, 275.0)})

    def test_pos_3_oak_3x145_plus_er32_collet_140_plus_er32_hex_nut_150_equals_725(self) -> None:
        """wa_xvsg1wv: 3x roughing bits (435) + ER32 collet (140) + ER32 hex nut (150) = 725 EGP; NEVER 3x150."""
        readers = [
            # T1: oak 8mm shank 8 heavy cutting
            ReaderOutput(
                intent="direct_product",
                items=[
                    RequestedItemSpec(
                        family_code="REM",
                        workpiece="natural_wood",
                        operation="cutting",
                        ced_mm=8.0,
                        shank_d_mm=8.0,
                        board_thickness_mm=22.0,
                        field_sources={
                            "workpiece": "explicit",
                            "operation": "explicit",
                            "ced_mm": "explicit",
                            "shank_d_mm": "explicit",
                            "board_thickness_mm": "explicit",
                        },
                    )
                ],
            ),
            # T2: cheapest 3 pcs + ER32 collet + ER32 nut
            ReaderOutput(
                intent="product_followup",
                quantity=3,
                items=[
                    RequestedItemSpec(
                        family_code="REM",
                        quantity=3,
                        field_sources={"quantity": "explicit"},
                    ),
                    RequestedItemSpec(
                        family_code="COLLET",
                        er_series="ER32",
                        field_sources={"family_code": "explicit", "er_series": "explicit"},
                    ),
                    RequestedItemSpec(
                        family_code="NUT",
                        er_series="ER32",
                        field_sources={"family_code": "explicit", "er_series": "explicit"},
                    ),
                ],
            ),
            # T3: "الصامولة السداسبة" (typo for السداسية)
            ReaderOutput(
                intent="product_followup",
                items=[RequestedItemSpec(family_code="NUT", er_series="ER32", field_sources={"family_code": "explicit"})],
            ),
            # T4: "اه بس ضيف على الفاتورة 3 بنط اللي اتفقنا عليها باسم..."
            ReaderOutput(
                intent="quotation_request",
                quantity=3,
                affirms_previous=True,
                customer_info=CustomerInfo(
                    full_name="ورشة تجريبية",
                    phone="01000000003",
                    address="المنصورة",
                ),
                items=[RequestedItemSpec(family_code="REM", quantity=3, field_sources={"quantity": "explicit"})],
            ),
        ]
        eng, _ = self._make_engine(
            readers,
            in_stock_only={"H-100609", "H-102599", "ERC-100200", "ERHN-100286", "ERHN-100179"},
        )

        r1, st1 = eng.run_turn(
            "سلام عليكم، عايز بنطة تقطيع خشب أرو سمك 22 ملي، قطر 8 ملي كعب 8، حاجة تستحمل الشغل التقيل.",
            session_id="s_f3",
        )
        self.assertEqual(r1.dialog_rule_fired, "smart_grouped_products")

        r2, st2 = eng.run_turn(
            "ماشي خلاص هاخد 3 قطع من أرخص واحدة، وزودلي معاهم كولت يركب عليها وصامولة ER32.",
            session_id="s_f3",
            state=st1,
        )
        self.assertEqual(r2.dialog_rule_fired, "mixed_confirmed_and_addon_writer")
        # Both 3x cheapest REM8 (H-100609) and single ER32 collet (ERC-100200, qty=1!) are already in cart!
        cart2 = {c.sku: (c.qty, c.line_total) for c in st2.quotation_cart}
        self.assertEqual(cart2["H-100609"], (3, 435.0))
        self.assertEqual(cart2["ERC-100200"], (1, 140.0))

        r3, st3 = eng.run_turn("الصامولة السداسبة", session_id="s_f3", state=st2)
        self.assertEqual(r3.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        cart3 = {c.sku: (c.qty, c.line_total) for c in st3.quotation_cart}
        self.assertEqual(cart3["H-100609"], (3, 435.0))
        self.assertEqual(cart3["ERC-100200"], (1, 140.0))
        self.assertEqual(cart3["ERHN-100286"], (1, 150.0))

        r4, st4 = eng.run_turn(
            "اه بس ضيف على الفاتورة 3 بنط اللي اتفقنا عليها باسم ورشة تجريبية – 01000000003 – المنصورة",
            session_id="s_f3",
            state=st3,
        )
        self.assertEqual(r4.dialog_rule_fired, "quotation_draft_summary_confirm")
        cart4 = {c.sku: (c.qty, c.unit_price, c.line_total) for c in st4.quotation_cart}
        self.assertEqual(
            cart4,
            {
                "H-100609": (3, 145.0, 435.0),
                "ERC-100200": (1, 140.0, 140.0),
                "ERHN-100286": (1, 150.0, 150.0),
            },
        )
        summary_txt = "\n".join(r4.bubbles)
        self.assertIn("725", summary_txt)
        self.assertNotIn("3 × 150", summary_txt)

    def test_pos_4_cheaper_tier_cw_persists_and_er20_persists_into_008_followup(self) -> None:
        """wa_ccqgcmn: cheaper CW (245 EGP) registered in displayed_products + ER20 persists into 0.008 collet."""
        st0 = SessionState(
            session_id="s_f4",
            active_intent="direct_product",
            confirmed_specs=RequestedItemSpec(
                family_code="SEM",
                tool_material="C",
                workpiece="mdf",
                operation="cutting",
                ced_mm=6.0,
                board_thickness_mm=18.0,
            ),
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="C-101962",
                    item_name="C-SEM6-2F-D6-60-28-ZJ",
                    family_code="SEM",
                    family_name_ar="بنطة قطع سن عدل كربيد",
                    material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 28.0, "family_code": "SEM"},
                    price_egp=550.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=2,
                    sku="C-101386",
                    item_name="C-SEM6-2F-D6-60-32-ZJ",
                    family_code="SEM",
                    family_name_ar="بنطة قطع سن عدل كربيد",
                    material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 32.0, "family_code": "SEM"},
                    price_egp=665.0,
                    available_qty=10.0,
                ),
            ],
        )
        readers = [
            # T2: price objection asking for cheaper option
            ReaderOutput(intent="product_followup"),
            # T3: take 5 of this cheaper bit + add collet 6mm & ER20 nut
            ReaderOutput(
                intent="product_followup",
                quantity=5,
                items=[
                    RequestedItemSpec(family_code="SEM", quantity=5, field_sources={"quantity": "explicit"}),
                    RequestedItemSpec(
                        family_code="COLLET",
                        shank_d_mm=6.0,
                        er_series="ER20",
                        field_sources={"family_code": "explicit", "shank_d_mm": "explicit", "er_series": "explicit"},
                    ),
                    RequestedItemSpec(
                        family_code="NUT",
                        er_series="ER20",
                        field_sources={"family_code": "explicit", "er_series": "explicit"},
                    ),
                ],
            ),
            # T4: select brazed carbide CW + 0.008 collet (WITHOUT repeating ER20!)
            ReaderOutput(
                intent="product_followup",
                items=[
                    RequestedItemSpec(
                        family_code="SEM",
                        tool_material="CW",
                        field_sources={"tool_material": "explicit"},
                    ),
                    RequestedItemSpec(
                        family_code="COLLET",
                        field_sources={"family_code": "explicit"},
                    ),
                ],
            ),
        ]
        eng, w = self._make_engine(
            readers,
            in_stock_only={"C-101962", "C-101386", "CW-100829", "CW-102430", "ERC-102269", "ERC-100142", "ERHN-100127", "ERSN-102815"},
        )

        # T2: price objection -> cheaper CW/TCT registered into displayed_products!
        r2, st2 = eng.run_turn(
            "لا يا هندسة السعر ده عالي عليا أوي، مفيش حاجة أرخص شوية؟",
            session_id="s_f4",
            state=st0,
        )
        self.assertEqual(r2.dialog_rule_fired, "price_objection_cheaper_tier_writer")
        self.assertTrue(st2.displayed_products)
        self.assertTrue(all(p.material_code in ("CW", "TCT") for p in st2.displayed_products))
        self.assertTrue(all(p.price_egp == 245.0 for p in st2.displayed_products))

        # T3: "هاخد البنطة دي 5 بنط + كولت 6 ملي وصامولة ER20" -> keeps CW 245 (NOT solid carbide!) + persists ER20!
        r3, st3 = eng.run_turn(
            "ماشي هاخد البنطة دي 5 بنط، وزودلي معاهم كولت 6 ملي وصامولة ER20 عشان الصامولة اللي عندي باظت.",
            session_id="s_f4",
            state=st2,
        )
        self.assertEqual(r3.dialog_rule_fired, "mixed_confirmed_and_addon_writer")
        dec3 = w.decisions[-1]
        self.assertIn(245.0, dec3.verified_prices)
        self.assertNotIn(550.0, dec3.verified_prices)
        self.assertNotIn(665.0, dec3.verified_prices)
        self.assertIsNotNone(st3.confirmed_specs)
        self.assertEqual(st3.confirmed_specs.er_series, "ER20")

        # T4: "هاخد البنطة كربيد ملحوم والكولت دقة 0.008" -> resolves CW 245 + ER20 0.008 (125), NEVER solid carbide or ER32/25!
        r4, st4 = eng.run_turn(
            "هاخد البنطة كربيد ملحوم والكولت دقة 0.008",
            session_id="s_f4",
            state=st3,
        )
        reply4 = "\n".join(r4.bubbles)
        self.assertIn("245", reply4)
        self.assertIn("125", reply4)
        self.assertIn("ER20", reply4)
        self.assertNotIn("550", reply4)
        self.assertNotIn("665", reply4)
        self.assertNotIn("ER32", reply4)
        self.assertNotIn("ER25", reply4)
        cart4 = {c.sku: (c.qty, c.unit_price) for c in st4.quotation_cart}
        self.assertIn("ERC-102269", cart4)
        self.assertEqual(cart4["ERC-102269"], (1, 125.0))
        self.assertTrue(any(sku.startswith("CW-") and qty == 5 and price == 245.0 for sku, (qty, price) in cart4.items()))

    # ------------------------------------------------------------------
    # NEGATIVE NON-REGRESSION GUARDS (4 Guards)
    # ------------------------------------------------------------------

    def test_neg_1_single_item_quotation_no_duplicate_sku_when_confirmed_twice(self) -> None:
        """Negative Guard 1: confirming the same single-item quotation twice never duplicates the SKU."""
        st = SessionState(
            session_id="s_neg1",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="C-100109",
                    item_name="C-ALEM6-1F-D6-UM-50-25-YK25",
                    family_code="ALEM",
                    family_name_ar="بنطة ألومنيوم كربيد",
                    material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 25.0, "family_code": "ALEM"},
                    price_egp=660.0,
                    available_qty=15.0,
                )
            ],
            last_resolved_product=DisplayedProduct(
                position=1,
                sku="C-100109",
                item_name="C-ALEM6-1F-D6-UM-50-25-YK25",
                family_code="ALEM",
                family_name_ar="بنطة ألومنيوم كربيد",
                material_code="C",
                specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 25.0, "family_code": "ALEM"},
                price_egp=660.0,
                available_qty=15.0,
            ),
            last_confirmed_qty=2,
        )
        readers = [
            ReaderOutput(intent="quotation_request", quantity=2),
            ReaderOutput(
                intent="quotation_request",
                quantity=2,
                customer_info=CustomerInfo(full_name="عميل تجريبي", phone="01100000009", address="القاهرة"),
            ),
        ]
        eng, _ = self._make_engine(readers)
        _, st1 = eng.run_turn("اعمللي عرض سعر بـ 2 منها", session_id="s_neg1", state=st)
        self.assertEqual(len(st1.quotation_cart), 1)
        r2, st2 = eng.run_turn(
            "اسمي عميل تجريبي – 01100000009 – القاهرة، ابعتلي عرض السعر بالـ 2 قطعة",
            session_id="s_neg1",
            state=st1,
        )
        self.assertEqual(r2.dialog_rule_fired, "quotation_draft_summary_confirm")
        self.assertEqual(len(st2.quotation_cart), 1)
        self.assertEqual(st2.quotation_cart[0].sku, "C-100109")
        self.assertEqual(st2.quotation_cart[0].qty, 2)
        self.assertEqual(st2.quotation_cart[0].line_total, 1320.0)

    def test_neg_2_updating_same_sku_quantity_updates_in_place(self) -> None:
        """Negative Guard 2: updating quantity of the SAME SKU updates in place (2 -> 4), zero duplicates."""
        st = SessionState(
            session_id="s_neg2",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="C-100109",
                    item_name="C-ALEM6-1F-D6-UM-50-25-YK25",
                    family_code="ALEM",
                    family_name_ar="بنطة ألومنيوم كربيد",
                    material_code="C",
                    specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 25.0, "family_code": "ALEM"},
                    price_egp=660.0,
                    available_qty=15.0,
                )
            ],
            last_resolved_product=DisplayedProduct(
                position=1,
                sku="C-100109",
                item_name="C-ALEM6-1F-D6-UM-50-25-YK25",
                family_code="ALEM",
                family_name_ar="بنطة ألومنيوم كربيد",
                material_code="C",
                specs={"ced_mm": 6.0, "shank_d_mm": 6.0, "cel_mm": 25.0, "family_code": "ALEM"},
                price_egp=660.0,
                available_qty=15.0,
            ),
            last_confirmed_qty=2,
        )
        readers = [
            ReaderOutput(intent="quotation_request", quantity=2),
            ReaderOutput(intent="quotation_request", quantity=4),
        ]
        eng, _ = self._make_engine(readers)
        _, st1 = eng.run_turn("اعمللي عرض سعر بـ 2 قطعة", session_id="s_neg2", state=st)
        self.assertEqual([(c.sku, c.qty, c.line_total) for c in st1.quotation_cart], [("C-100109", 2, 1320.0)])

        _, st2 = eng.run_turn("خليهم 4 قطع في عرض السعر", session_id="s_neg2", state=st1)
        self.assertEqual(len(st2.quotation_cart), 1)
        self.assertEqual([(c.sku, c.qty, c.line_total) for c in st2.quotation_cart], [("C-100109", 4, 2640.0)])

    def test_neg_3_unconfirmed_browsed_items_not_leaked_on_topic_switch(self) -> None:
        """Negative Guard 3: unconfirmed browsed item is NOT leaked into cart after fresh topic switch."""
        readers = [
            # T1: browse aluminum 6mm (unconfirmed — only browsing)
            ReaderOutput(
                intent="direct_product",
                quantity=3,
                items=[
                    RequestedItemSpec(
                        family_code="ALEM",
                        workpiece="aluminum",
                        operation="cutting",
                        ced_mm=6.0,
                        shank_d_mm=6.0,
                        field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                    )
                ],
            ),
            # T2: fresh topic switch to ER25 spanner (unconfirmed browsing)
            ReaderOutput(
                intent="direct_product",
                topic_switch=True,
                wants_price=True,
                items=[
                    RequestedItemSpec(
                        family_code="SPANNER",
                        er_series="ER25",
                        field_sources={"family_code": "explicit", "er_series": "explicit"},
                    )
                ],
            ),
            # T3: confirm ONLY the spanner for quotation
            ReaderOutput(
                intent="quotation_request",
                quantity=1,
                customer_info=CustomerInfo(full_name="عميل تجريبي تالت", phone="01100000008", address="الجيزة"),
            ),
        ]
        eng, _ = self._make_engine(readers, in_stock_only={"C-100109", "SNW-101132"})
        _, st1 = eng.run_turn("عايز 3 بنط ألومنيوم 6 ملي كعب 6", session_id="s_neg3")
        self.assertEqual(st1.quotation_cart, [])

        _, st2 = eng.run_turn("بقولك سيبك من الألومنيوم، عندكم مفتاح ربط ER25 وبكام؟", session_id="s_neg3", state=st1)
        self.assertEqual(st2.quotation_cart, [])
        self.assertEqual([p.sku for p in st2.displayed_products], ["SNW-101132"])

        r3, st3 = eng.run_turn(
            "تمام ابعتلي عرض سعر بمفتاح واحد باسم عميل تجريبي تالت – 01100000008 – الجيزة",
            session_id="s_neg3",
            state=st2,
        )
        self.assertEqual(r3.dialog_rule_fired, "quotation_draft_summary_confirm")
        self.assertEqual([(c.sku, c.qty, c.line_total) for c in st3.quotation_cart], [("SNW-101132", 1, 180.0)])

    def test_neg_4_standard_cutting_bit_turns_keep_skill_none(self) -> None:
        """Negative Guard 4: standard cutting-bit search keeps active_skill=None (zero extra token overhead)."""
        readers = [
            ReaderOutput(
                intent="direct_product",
                items=[
                    RequestedItemSpec(
                        family_code="ALEM",
                        workpiece="aluminum",
                        operation="cutting",
                        ced_mm=6.0,
                        shank_d_mm=6.0,
                        field_sources={"family_code": "explicit", "workpiece": "explicit", "ced_mm": "explicit", "shank_d_mm": "explicit"},
                    )
                ],
            )
        ]
        eng, w = self._make_engine(readers, in_stock_only={"C-100109"})
        r1, _ = eng.run_turn("عايز بنطة ألومنيوم 6 ملي كعب 6", session_id="s_neg4")
        self.assertEqual(r1.dialog_rule_fired, "smart_grouped_products")
        self.assertIsNone(w.decisions[-1].active_skill)

    # ------------------------------------------------------------------
    # FLOW-3 DEDUP & MULTI-POSITION DESCRIPTOR NARROWING TESTS
    # ------------------------------------------------------------------

    def test_pos_5_duplicate_addon_collet_sku_still_upserts_erc100200(self) -> None:
        """Flow 3 T2: duplicate COLLET specs yielding ERC-100200 twice still dedupe & upsert ERC-100200 (1x140)."""
        st1 = SessionState(
            session_id="s_f3_dup",
            active_intent="direct_product",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="H-102599",
                    item_name="HSS-REM8-3F-D8-UM-100-40-CH-M2",
                    family_code="REM",
                    family_name_ar="بنطة تكسير مشرشرة",
                    material_code="HSS",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 40.0, "family_code": "REM"},
                    price_egp=165.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=2,
                    sku="H-100609",
                    item_name="HSS-REM8-2F-D8-UM-100-40-M2",
                    family_code="REM",
                    family_name_ar="بنطة تكسير مشرشرة",
                    material_code="HSS",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 30.0, "family_code": "REM"},
                    price_egp=145.0,
                    available_qty=10.0,
                ),
            ],
        )
        # Simulate Reader emitting TWO COLLET items (both matching ERC-100200!)
        t2_reader = ReaderOutput(
            intent="product_followup",
            quantity=3,
            referenced_displayed_positions=[2],
            items=[
                RequestedItemSpec(family_code="REM", quantity=3, field_sources={"quantity": "explicit"}),
                RequestedItemSpec(family_code="COLLET", er_series="ER32", field_sources={"family_code": "explicit", "er_series": "explicit"}),
                RequestedItemSpec(family_code="COLLET", shank_d_mm=8.0, er_series="ER32", field_sources={"family_code": "explicit", "shank_d_mm": "explicit", "er_series": "explicit"}),
                RequestedItemSpec(family_code="NUT", er_series="ER32", field_sources={"family_code": "explicit", "er_series": "explicit"}),
            ],
        )
        eng, _ = self._make_engine(
            [t2_reader],
            in_stock_only={"H-100609", "ERC-100200", "ERHN-100286", "ERHN-100179"},
        )
        r2, st2 = eng.run_turn(
            "ماشي خلاص هاخد 3 قطع من أرخص واحدة، وزودلي معاهم كولت يركب عليها وصامولة ER32.",
            session_id="s_f3_dup",
            state=st1,
        )
        self.assertEqual(r2.dialog_rule_fired, "mixed_confirmed_and_addon_writer")
        # Displayed SKUs must be deduplicated (ERC-100200 appears ONCE)
        disp_skus = [p.sku for p in st2.displayed_products]
        self.assertEqual(disp_skus.count("ERC-100200"), 1)
        # Cart MUST contain both 3x H-100609 (435) AND 1x ERC-100200 (140)!
        cart2 = {c.sku: (c.qty, c.line_total) for c in st2.quotation_cart}
        self.assertEqual(cart2["H-100609"], (3, 435.0))
        self.assertEqual(cart2["ERC-100200"], (1, 140.0))

    def test_pos_6_multi_pos_ref_narrows_standard_hex_nut_and_preserves_725_total(self) -> None:
        """Flow 3 T3-T4: multi-position ref [4, 5] on 'الصامولة السداسبة' narrows to 150 EGP -> 725 EGP total."""
        st2 = SessionState(
            session_id="s_f3_mp",
            active_intent="product_followup",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="H-100609",
                    item_name="HSS-REM8-2F-D8-UM-100-40-M2",
                    family_code="REM",
                    family_name_ar="بنطة تكسير مشرشرة",
                    material_code="HSS",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 30.0, "family_code": "REM"},
                    price_egp=145.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=2,
                    sku="ERC-100200",
                    item_name="ER32-Collet-D8",
                    family_code="COLLET",
                    family_name_ar="كولت ER32",
                    material_code="ERC",
                    specs={"shank_d_mm": 8.0, "er_series": "ER32", "family_code": "COLLET"},
                    price_egp=140.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=4,
                    sku="ERHN-100179",
                    item_name="ER32-HN-0.008",
                    family_code="NUT",
                    family_name_ar="صامولة كولت ER32",
                    material_code="ERHN",
                    specs={"er_series": "ER32", "family_code": "NUT"},
                    price_egp=200.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=5,
                    sku="ERHN-100286",
                    item_name="ER32-HN",
                    family_code="NUT",
                    family_name_ar="صامولة كولت ER32",
                    material_code="ERHN",
                    specs={"er_series": "ER32", "family_code": "NUT"},
                    price_egp=150.0,
                    available_qty=10.0,
                ),
            ],
            quotation_cart=[
                # Already confirmed in T2
                __import__("src.schemas", fromlist=["CartItem"]).CartItem(
                    sku="H-100609",
                    item_name="HSS-REM8-2F-D8-UM-100-40-M2",
                    label_ar="بنطة تكسير مشرشرة 8 مم كعب 8 سلاح 30",
                    qty=3,
                    unit_price=145.0,
                    line_total=435.0,
                ),
                __import__("src.schemas", fromlist=["CartItem"]).CartItem(
                    sku="ERC-100200",
                    item_name="ER32-Collet-D8",
                    label_ar="كولت ER32 مقاس 8 مم",
                    qty=1,
                    unit_price=140.0,
                    line_total=140.0,
                ),
            ],
        )
        readers = [
            # T3: Reader emits BOTH positions [4, 5] for "الصامولة السداسبة"
            ReaderOutput(
                intent="product_followup",
                referenced_displayed_positions=[4, 5],
            ),
            # T4: additive quotation with customer info
            ReaderOutput(
                intent="quotation_request",
                quantity=3,
                affirms_previous=True,
                customer_info=CustomerInfo(
                    full_name="ورشة تجريبية",
                    phone="01000000005",
                    address="المنصورة",
                ),
            ),
        ]
        eng, _ = self._make_engine(readers)
        r3, st3 = eng.run_turn("الصامولة السداسبة", session_id="s_f3_mp", state=st2)
        self.assertEqual(r3.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        cart3 = {c.sku: (c.qty, c.unit_price, c.line_total) for c in st3.quotation_cart}
        self.assertEqual(
            cart3,
            {
                "H-100609": (3, 145.0, 435.0),
                "ERC-100200": (1, 140.0, 140.0),
                "ERHN-100286": (1, 150.0, 150.0),
            },
        )

        r4, st4 = eng.run_turn(
            "اه بس ضيف على الفاتورة 3 بنط اللي اتفقنا عليها باسم ورشة تجريبية – 01000000005 – المنصورة",
            session_id="s_f3_mp",
            state=st3,
        )
        self.assertEqual(r4.dialog_rule_fired, "quotation_draft_summary_confirm")
        self.assertIn("725", "\n".join(r4.bubbles))
        self.assertEqual(len(st4.quotation_cart), 3)

    def test_neg_5_precision_nut_selects_200_and_comparison_still_routes_to_qa(self) -> None:
        """Negative Guard 5: 'الصامولة الدقيقة 0.008' selects 200 EGP; 'ايه الفرق بينهم' stays on Q&A."""
        st_pair = SessionState(
            session_id="s_f3_prec",
            active_intent="product_followup",
            displayed_products=[
                DisplayedProduct(
                    position=4,
                    sku="ERHN-100179",
                    item_name="ER32-HN-0.008",
                    family_code="NUT",
                    family_name_ar="صامولة كولت ER32",
                    material_code="ERHN",
                    specs={"er_series": "ER32", "family_code": "NUT"},
                    price_egp=200.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=5,
                    sku="ERHN-100286",
                    item_name="ER32-HN",
                    family_code="NUT",
                    family_name_ar="صامولة كولت ER32",
                    material_code="ERHN",
                    specs={"er_series": "ER32", "family_code": "NUT"},
                    price_egp=150.0,
                    available_qty=10.0,
                ),
            ],
        )
        # Part A: Precision nut request MUST select 200 EGP (ERHN-100179), NOT 150!
        eng_a, _ = self._make_engine(
            [ReaderOutput(intent="product_followup", referenced_displayed_positions=[4, 5])]
        )
        r_prec, st_prec = eng_a.run_turn("هاخد الصامولة الدقيقة 0.008", session_id="s_f3_prec_a", state=st_pair)
        self.assertEqual(r_prec.dialog_rule_fired, "displayed_reference_resolved_fast_path")
        self.assertIn("200", "\n".join(r_prec.bubbles))
        self.assertNotIn("150", "\n".join(r_prec.bubbles))
        self.assertEqual([(c.sku, c.unit_price) for c in st_prec.quotation_cart], [("ERHN-100179", 200.0)])

        # Part B: Comparison question MUST still route to displayed_reference_qa_writer (never narrow/fast-path!)
        eng_b, w_b = self._make_engine(
            [ReaderOutput(intent="product_followup", referenced_displayed_positions=[4, 5])]
        )
        r_cmp, _ = eng_b.run_turn("ايه الفرق بينهم؟", session_id="s_f3_prec_b", state=st_pair)
        self.assertEqual(r_cmp.dialog_rule_fired, "displayed_reference_qa_writer")
        self.assertEqual(len(w_b.decisions[-1].resolved_products), 2)

    def test_pos_7_flow3_t2_item_qty_and_haakhod_never_hijacked_by_collet_qa(self) -> None:
        """Commit A Guard 1: Flow 3 T2 with top-level quantity=None & items[0].quantity=3 + 'هاخد/زودلي' MUST NOT hit collet_technical_qa_writer."""
        st1 = SessionState(
            session_id="s_f3_qag",
            active_intent="direct_product",
            displayed_products=[
                DisplayedProduct(
                    position=1,
                    sku="H-102599",
                    item_name="HSS-REM8-3F-D8-UM-100-40-CH-M2",
                    family_code="REM",
                    family_name_ar="بنطة تكسير مشرشرة",
                    material_code="HSS",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 40.0, "family_code": "REM"},
                    price_egp=165.0,
                    available_qty=10.0,
                ),
                DisplayedProduct(
                    position=2,
                    sku="H-100609",
                    item_name="HSS-REM8-2F-D8-UM-100-40-M2",
                    family_code="REM",
                    family_name_ar="بنطة تكسير مشرشرة",
                    material_code="HSS",
                    specs={"ced_mm": 8.0, "shank_d_mm": 8.0, "cel_mm": 30.0, "family_code": "REM"},
                    price_egp=145.0,
                    available_qty=10.0,
                ),
            ],
        )
        # Exact Reader variance observed live: top-level quantity=None, items[0].quantity=3!
        t2_reader = ReaderOutput(
            intent="product_followup",
            quantity=None,
            items=[
                RequestedItemSpec(family_code="REM", quantity=3, field_sources={"quantity": "explicit"}),
                RequestedItemSpec(family_code="COLLET", er_series="ER32", field_sources={"family_code": "explicit", "er_series": "explicit"}),
                RequestedItemSpec(family_code="NUT", er_series="ER32", field_sources={"family_code": "explicit", "er_series": "explicit"}),
            ],
        )
        eng, _ = self._make_engine(
            [t2_reader],
            in_stock_only={"H-100609", "ERC-100200", "ERHN-100286", "ERHN-100179"},
        )
        r2, st2 = eng.run_turn(
            "ماشي خلاص هاخد 3 قطع من أرخص واحدة، وزودلي معاهم كولت يركب عليها وصامولة ER32.",
            session_id="s_f3_qag",
            state=st1,
        )
        self.assertNotEqual(r2.dialog_rule_fired, "collet_technical_qa_writer")
        self.assertEqual(r2.dialog_rule_fired, "mixed_confirmed_and_addon_writer")
        cart2 = {c.sku: (c.qty, c.line_total) for c in st2.quotation_cart}
        self.assertEqual(cart2["H-100609"], (3, 435.0))
        self.assertEqual(cart2["ERC-100200"], (1, 140.0))

    def test_pos_8_er_series_scoped_to_tool_holding_never_leaks_onto_cutting_bit(self) -> None:
        """Commit A Guard 2: confirmed ER20 inherits onto COLLET ONLY, never onto SEM/EM cutting bit."""
        from src.engine import apply_number_and_unit_guard

        st_er = SessionState(
            session_id="s_er_scope",
            confirmed_specs=RequestedItemSpec(
                family_code="SEM",
                workpiece="mdf",
                ced_mm=6.0,
                er_series="ER20",
                field_sources={"er_series": "explicit"},
            ),
        )
        r_out = ReaderOutput(
            intent="direct_product",
            items=[
                RequestedItemSpec(family_code="SEM", tool_material="CW", ced_mm=6.0, field_sources={"family_code": "explicit", "tool_material": "explicit"}),
                RequestedItemSpec(family_code="COLLET", shank_d_mm=6.0, field_sources={"family_code": "explicit", "shank_d_mm": "explicit"}),
            ],
        )
        guarded, _, _ = apply_number_and_unit_guard(
            r_out, ["هاخد البنطة كربيد ملحوم والكولت دقة 0.008"], state=st_er
        )
        sem_item = [it for it in guarded.items if it.family_code == "SEM"][0]
        collet_item = [it for it in guarded.items if it.family_code == "COLLET"][0]
        self.assertIsNone(sem_item.er_series)
        self.assertEqual(collet_item.er_series, "ER20")


if __name__ == "__main__":
    unittest.main()
