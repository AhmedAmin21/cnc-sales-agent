"""Typed Pydantic schemas for the full 3-Stage Pipeline (Reader, Engine, Writer, Telemetry)."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

IntentLiteral = Literal[
    "direct_product",
    "recommendation_incomplete",
    "recommendation_confused",
    "product_followup",
    "troubleshooting",
    "company_info",
    "quotation_request",
    "out_of_catalog",
    "chitchat",
]

FieldSource = Literal["explicit", "context", "inferred"]

ToolMaterialLiteral = Literal["C", "HSS", "CW", "TCT", "CM", "AMBIGUOUS_C_HSS"]

SortPreferenceLiteral = Literal[
    "longest_cel", "largest_ced", "cheapest", "smallest_ced"
]

CommercialStageLiteral = Literal["inquiry", "quotation_draft", "payment", "post_quotation"]

OperationLiteral = Literal[
    "cutting",
    "roughing",
    "carving_3d",
    "v_carving",
    "profiling",
    "drilling",
    "collet_accessory",
]

FaceFinishLiteral = Literal[
    "plain",
    "melamine_one_side",
    "melamine_two_sides",
    "veneer",
]


class CartItem(BaseModel):
    """Deterministic Python-computed quotation line item (never LLM-computed)."""

    sku: str
    item_name: str
    label_ar: str = ""
    qty: int = Field(ge=1)
    unit_price: float = Field(ge=0.0)
    line_total: float = Field(ge=0.0)


class CustomerInfo(BaseModel):
    """Customer details collected for Draft Quotation creation."""

    full_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None

    def missing_fields_ar(self) -> List[str]:
        missing: List[str] = []
        if not (self.full_name or "").strip():
            missing.append("الاسم بالكامل")
        if not (self.phone or "").strip():
            missing.append("رقم الموبايل")
        if not (self.address or "").strip():
            missing.append("العنوان بالتفصيل")
        return missing

    def is_complete(self) -> bool:
        return len(self.missing_fields_ar()) == 0


class LLMUsage(BaseModel):
    """Exact token & USD cost accounting for one or more LLM calls."""

    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "LLMUsage") -> "LLMUsage":
        return LLMUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cost_usd=round(self.cost_usd + other.cost_usd, 8),
        )


_VALID_OPERATIONS = frozenset(
    {
        "cutting",
        "roughing",
        "carving_3d",
        "v_carving",
        "profiling",
        "drilling",
        "collet_accessory",
    }
)
_OPERATION_SYNONYMS = {
    "cut": "cutting",
    "milling": "cutting",
    "slotting": "cutting",
    "grooving": "cutting",
    "rough": "roughing",
    "hogging": "roughing",
    "carving": "carving_3d",
    "3d_carving": "carving_3d",
    "3d": "carving_3d",
    "relief": "carving_3d",
    "finishing": "carving_3d",
    "engraving": "v_carving",
    "vcarving": "v_carving",
    "chamfering": "v_carving",
    "profile": "profiling",
    "molding": "profiling",
    "moulding": "profiling",
    "edge_profiling": "profiling",
    "drill": "drilling",
    "boring": "drilling",
    "collet": "collet_accessory",
    "accessory": "collet_accessory",
}
_SURFACING_SYNONYMS = frozenset(
    {"surfacing", "planing", "flattening", "facing", "leveling", "levelling", "spoilboard", "cleaning"}
)
_VALID_FIELD_SOURCES = frozenset({"explicit", "context", "inferred"})


class RequestedItemSpec(BaseModel):
    """Single requested cutting tool item with per-field provenance tracking."""

    family_code: Optional[str] = None
    tool_material: Optional[ToolMaterialLiteral] = None
    workpiece: Optional[str] = None
    operation: Optional[OperationLiteral] = None
    face_finish: Optional[FaceFinishLiteral] = None
    ced_mm: Optional[float] = None
    shank_d_mm: Optional[float] = None
    cel_mm: Optional[float] = None
    oal_mm: Optional[float] = None
    flutes: Optional[int] = None
    milling_direction: Optional[str] = None
    angle_deg: Optional[float] = None
    brand_or_alloy: Optional[str] = None
    er_series: Optional[str] = None
    board_thickness_mm: Optional[float] = None
    quantity: Optional[int] = None
    double_ended_requested: bool = False
    sort_preference: Optional[SortPreferenceLiteral] = None
    exact_sku: Optional[str] = None
    field_sources: Dict[str, FieldSource] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _coerce_llm_enums(cls, data: Any) -> Any:
        """Defensively coerce unknown LLM enum values so schema validation never crashes."""
        if not isinstance(data, dict):
            return data
        out = dict(data)

        # 1. Coerce field_sources values not in {"explicit", "context", "inferred"} -> "inferred"
        raw_sources = out.get("field_sources")
        if isinstance(raw_sources, dict):
            cleaned_sources: Dict[str, str] = {}
            for k, v in raw_sources.items():
                v_str = str(v).strip().lower() if v is not None else ""
                cleaned_sources[str(k)] = v_str if v_str in _VALID_FIELD_SOURCES else "inferred"
            out["field_sources"] = cleaned_sources

        # 2. Coerce unknown operation strings cleanly instead of crashing
        raw_op = out.get("operation")
        if isinstance(raw_op, str):
            norm_op = raw_op.strip().lower().replace("-", "_").replace(" ", "_")
            if not norm_op:
                out["operation"] = None
            elif norm_op in _VALID_OPERATIONS:
                out["operation"] = norm_op
            elif norm_op in _OPERATION_SYNONYMS:
                out["operation"] = _OPERATION_SYNONYMS[norm_op]
            elif norm_op in _SURFACING_SYNONYMS:
                if not out.get("family_code"):
                    out["family_code"] = "SURFACING"
                    if isinstance(out.get("field_sources"), dict):
                        out["field_sources"].setdefault("family_code", "inferred")
                out["operation"] = None
            else:
                out["operation"] = None

        return out

    def set_with_provenance(self, field_name: str, value: Any, source: FieldSource) -> bool:
        """Set a field only if an inferred value does NOT overwrite an explicit customer spec."""
        if value is None:
            return False
        existing_val = getattr(self, field_name, None)
        existing_src = self.field_sources.get(field_name)
        if existing_val is not None and existing_src == "explicit" and source == "inferred":
            return False
        setattr(self, field_name, value)
        self.field_sources[field_name] = source
        return True


class AmbiguousNumber(BaseModel):
    """Numeric token with two or more plausible workshop meanings — do not guess."""

    raw_text: str
    values: List[float] = Field(default_factory=list)
    possible_meanings: List[str] = Field(default_factory=list)
    reason_ar: str = ""


class ReaderOutput(BaseModel):
    """Strict Stage-1 AI Reader structured output."""

    intent: IntentLiteral
    topic_switch: bool = False
    items: List[RequestedItemSpec] = Field(default_factory=list)
    ambiguous_numbers: List[AmbiguousNumber] = Field(default_factory=list)
    referenced_displayed_positions: List[int] = Field(default_factory=list)
    referenced_attributes: Dict[str, Any] = Field(default_factory=dict)
    quantity: Optional[int] = None
    wants_price: bool = False
    wants_images: bool = False
    wants_list: bool = False
    is_existence_check: bool = False
    troubleshooting_symptom: Optional[str] = None
    company_topic: Optional[str] = None
    secondary_intents: List[str] = Field(default_factory=list)
    customer_info: Optional[CustomerInfo] = None
    affirms_previous: bool = False
    discount_requested: bool = False
    payment_number_requested: bool = False
    llm_error: Optional[str] = None


class DisplayedProduct(BaseModel):
    """Ordered displayed product tracked in SessionState for reference resolution."""

    position: int
    sku: str
    item_name: str
    family_code: str = ""
    family_name_ar: str = ""
    material_code: str = ""
    specs: Dict[str, Any] = Field(default_factory=dict)
    price_egp: Optional[float] = None
    available_qty: float = 0.0
    image_url: Optional[str] = None
    drawing_path: Optional[str] = None
    visual_desc_ar: Optional[str] = None


class SessionState(BaseModel):
    """Explicit structured conversation state (including Phase 4 Draft Quotation state)."""

    session_id: str = "default"
    active_intent: Optional[IntentLiteral] = None
    confirmed_specs: Optional[RequestedItemSpec] = None
    pending_question_fields: List[str] = Field(default_factory=list)
    pending_spec_field: Optional[str] = None
    last_asked_missing_sig: Optional[str] = None
    troubleshooting_turns: int = 0
    wants_finishing: bool = False
    shown_facts: List[str] = Field(default_factory=list)
    displayed_products: List[DisplayedProduct] = Field(default_factory=list)
    last_resolved_product: Optional[DisplayedProduct] = None
    last_confirmed_qty: Optional[int] = None
    quotation_cart: List[CartItem] = Field(default_factory=list)
    customer_info: CustomerInfo = Field(default_factory=CustomerInfo)
    pending_quotation_confirmation: bool = False
    created_quotation_id: Optional[str] = None
    last_created_quotation: Optional[Dict[str, Any]] = None
    commercial_stage: CommercialStageLiteral = "inquiry"
    recent_turns: List[Dict[str, str]] = Field(default_factory=list)


class ERPItemLive(BaseModel):
    """Live ERPNext read-only snapshot for one SKU."""

    item_code: str
    price_egp: Optional[float] = None
    currency: str = "EGP"
    price_valid_from: Optional[str] = None
    price_valid_upto: Optional[str] = None
    unreserved_stock: float = 0.0
    in_stock: bool = False
    image_path: Optional[str] = None
    image_url: Optional[str] = None
    disabled: bool = False
    erp_error: Optional[str] = None


class CandidateItem(BaseModel):
    """Catalog SKU scored by Soft Matcher and enriched with live ERPNext data."""

    item_code: str
    item_name: str
    family_code: str
    family_name_ar: str = ""
    material_code: str = ""
    tool_material_ar: str = ""
    ced_mm: Optional[float] = None
    cel_mm: Optional[float] = None
    shank_d_mm: Optional[float] = None
    oal_mm: Optional[float] = None
    flutes: Optional[int] = None
    milling_direction: Optional[str] = None
    alloy_brand: Optional[str] = None
    taper_angle_deg: Optional[float] = None
    er_series: Optional[str] = None
    precision_or_nut: Optional[Any] = None
    price_tier: Optional[str] = None
    is_double_ended: bool = False
    score: float = 0.0
    match_reasons: List[str] = Field(default_factory=list)
    live: Optional[ERPItemLive] = None


class ItemMatchGroup(BaseModel):
    """Matched candidates for one item in ReaderOutput.items."""

    requested: RequestedItemSpec
    candidates: List[CandidateItem] = Field(default_factory=list)
    out_of_stock: bool = False
    exact_out_of_stock: bool = False
    out_of_stock_requested_item: Optional[CandidateItem] = None
    alternatives: List[CandidateItem] = Field(default_factory=list)
    other_lengths_available: bool = False
    stock_shortfall: bool = False
    requested_qty: Optional[int] = None
    available_qty: Optional[float] = None
    erp_error: Optional[str] = None


class MatchResult(BaseModel):
    """Complete Stage-1 + Stage-2 match output."""

    reader_output: ReaderOutput
    stripped_hallucinated_numbers: List[Dict[str, Any]] = Field(default_factory=list)
    normalized_units: List[str] = Field(default_factory=list)
    groups: List[ItemMatchGroup] = Field(default_factory=list)
    erp_error: Optional[str] = None
    llm_error: Optional[str] = None
    reader_latency_ms: float = 0.0
    erp_latency_ms: float = 0.0
    reader_usage: LLMUsage = Field(default_factory=LLMUsage)


class ImageAttachment(BaseModel):
    """Exact ERPNext SKU image attachment or profile dimension drawing returned alongside chat bubbles."""

    sku: str
    label_ar: str
    url: str
    kind: Optional[str] = None
    drawing_path: Optional[str] = None
    erp_image_url: Optional[str] = None


class GroupedVariantLine(BaseModel):
    """Smartly grouped variants sharing (family, material, diameter, shank)."""

    group_label_ar: str
    family_code: str
    material_code: str
    er_series: Optional[str] = None
    ced_mm: Optional[float] = None
    shank_d_mm: Optional[float] = None
    flutes: Optional[int] = None
    milling_direction: Optional[str] = None
    variants: List[Dict[str, Any]] = Field(default_factory=list)
    other_lengths_available: bool = False
    stock_shortfall: bool = False
    requested_qty: Optional[int] = None
    max_available_qty: float = 0.0


class DialogDecision(BaseModel):
    """Deterministic Stage-2 decision payload passed to Stage-3 Writer (or Fast-Path)."""

    action: str
    dialog_rule_fired: str
    fast_path: bool = False
    fast_path_bubbles: List[str] = Field(default_factory=list)
    fast_path_images: List[ImageAttachment] = Field(default_factory=list)
    grouped_variants: List[GroupedVariantLine] = Field(default_factory=list)
    resolved_products: List[DisplayedProduct] = Field(default_factory=list)
    missing_fields: List[str] = Field(default_factory=list)
    already_confirmed_specs: Dict[str, Any] = Field(default_factory=dict)
    ambiguous_numbers: List[AmbiguousNumber] = Field(default_factory=list)
    out_of_stock_details: List[Dict[str, Any]] = Field(default_factory=list)
    exact_spec_unavailable: List[Dict[str, Any]] = Field(default_factory=list)
    stock_shortfalls: List[Dict[str, Any]] = Field(default_factory=list)
    verified_prices: List[float] = Field(default_factory=list)
    verified_skus: List[str] = Field(default_factory=list)
    recommended_stocks: List[float] = Field(default_factory=list)
    images_to_attach: List[ImageAttachment] = Field(default_factory=list)
    company_fact_snippet: Optional[Dict[str, Any]] = None
    troubleshooting_snippet: Optional[Dict[str, Any]] = None
    followup_context: Optional[Dict[str, Any]] = None
    short_fact_ar: Optional[str] = None
    active_skill: Optional[str] = None
    safety_stop_required: bool = False
    refusal_flags: List[str] = Field(default_factory=list)
    secondary_answers_ar: List[str] = Field(default_factory=list)
    quotation_draft_result: Optional[Dict[str, Any]] = None
    requested_qty: Optional[int] = None
    existence_summary: Optional[Dict[str, Any]] = None
    error_message_ar: Optional[str] = None


class WriterOutput(BaseModel):
    """Strict Stage-3 Writer JSON output contract."""

    bubbles: List[str] = Field(default_factory=list)
    images: List[ImageAttachment] = Field(default_factory=list)


class TurnResponse(BaseModel):
    """Full Phase-2 turn response returned by engine.run_turn and FastAPI /chat."""

    session_id: str
    bubbles: List[str]
    images: List[ImageAttachment] = Field(default_factory=list)
    fast_path: bool = False
    dialog_rule_fired: str = ""
    verified_prices: List[float] = Field(default_factory=list)
    verified_skus: List[str] = Field(default_factory=list)
    recommended_stocks: List[float] = Field(default_factory=list)
    guard_status: str = "passed"
    guard_rejections: List[str] = Field(default_factory=list)
    reader_latency_ms: float = 0.0
    erp_latency_ms: float = 0.0
    writer_latency_ms: float = 0.0
    total_latency_ms: float = 0.0
    usage: LLMUsage = Field(default_factory=LLMUsage)
    trace_id: Optional[int] = None
    error: Optional[str] = None
