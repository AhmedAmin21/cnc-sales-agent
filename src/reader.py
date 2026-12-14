"""
Stage 1: AI Reader (Structured Output via Pydantic — Zero Regex Language Parsing).

Reads:
- Latest customer message
- Recent turns & explicit SessionState (if any)
- Approved Egyptian workshop glossary (data/glossary.csv)

Outputs:
- Strict typed ReaderOutput with per-field provenance (explicit | context | inferred),
  preserved multi-item arrays, explicit ambiguous_numbers, and exact token/cost usage.
"""

from __future__ import annotations

import csv
import json
import time
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.config import DATA_DIR, Settings, get_settings
from src.schemas import LLMUsage, ReaderOutput, SessionState


@lru_cache(maxsize=1)
def load_glossary_text() -> str:
    """Load approved Egyptian workshop glossary from data/glossary.csv."""
    path = DATA_DIR / "glossary.csv"
    lines: List[str] = []
    with path.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            term = (row.get("term") or "").strip()
            cat = (row.get("category") or "").strip()
            val = (row.get("canonical_value") or "").strip()
            notes = (row.get("notes") or "").strip()
            if term:
                lines.append(f"- {term} [{cat}] => {val}" + (f" ({notes})" if notes else ""))
    return "\n".join(lines)


READER_SYSTEM_PROMPT_TEMPLATE = """You are Stage 1 (AI Reader) for CNC Leaders (الرواد), a CNC cutting-tool supplier in Egypt.
Your ONLY job is to read the customer's Egyptian Arabic (or English/mixed) message + conversation context and output ONE valid JSON object matching the exact schema below. Do NOT write a customer reply.

=== APPROVED EGYPTIAN WORKSHOP GLOSSARY & UNIT RULES ===
{glossary}

=== CRITICAL EXTRACTION RULES ===
1. MULTI-ITEM PRESERVATION:
   - If the customer mentions multiple diameters or products (e.g., "عايز بنطة للألومنيوم 1 ريشة 3 مم 4 مم 6 مم" or "الـ 4 ملي بكام والـ 3 مم بكام"), emit a SEPARATE object in `items` for EACH diameter/product, copying shared specs to each item. NEVER collapse multiple diameters into one item!
2. ZERO HALLUCINATED NUMBERS:
   - NEVER invent a number that is NOT in the customer's message or prior context, EXCEPT:
     - Owner-approved cm->mm conversion: "طول 7.5" -> oal_mm=75, "طول 8" -> oal_mm=80, "طول 10" -> oal_mm=100.
     - Owner-approved inch collet mapping: "نص بوصة" -> 12.7, "ربع بوصة" -> 6.35, "تمن بوصة" -> 3.175.
     - Single-flute inference for aluminum/acrylic: flutes=1 ONLY with field_sources["flutes"]="inferred".
3. AMBIGUOUS NUMBERS (DO NOT GUESS):
   - If a number or compound token has two plausible meanings (e.g., "طول ٦،١٢" or "طول 6،12"), DO NOT guess `oal_mm` or `cel_mm`. Leave that field null and record it in `ambiguous_numbers` with `raw_text`, `values`, `possible_meanings`, and `reason_ar`.
4. QUANTITY BEFORE TYPE:
   - "عايز 3 اند ميل 6 مل" -> quantity=3, items=[{{family_code: "EM", ced_mm: 6.0, quantity: 3}}]
   - "محتاج 20 بنطه صلب" -> quantity=20, items=[{{tool_material: "HSS", quantity: 20}}]
5. EGYPTIAN WORKSPACE SPECIFICS:
   - "صلب" = tool_material "HSS". "كربيد" = tool_material "C". "كربيد صلب" = tool_material "AMBIGUOUS_C_HSS".
   - "صلب 6 كعب 8 طول 7.5 بولنوز" -> tool_material="HSS", family_code="TBN", ced_mm=6, shank_d_mm=8, oal_mm=75.
   - "طول" <= 10 (e.g. 6, 7.5, 8, 10) = oal_mm in cm (multiply by 10). "سلاح" / "حد القطع" / "طول 17" / "طول 22" on small end mills = cel_mm in mm.
   - "اليمنتال" / "المونتال" / "الوميتال" / "ألومنيوم" -> workpiece="aluminum", family_code="ALEM" (inferred), flutes=1 (inferred).
   - "أكريليك" -> workpiece="acrylic", family_code="ALEM" (inferred), flutes=1 (inferred).
   - "كنتر" / "كونتر" / "أبلكاش" -> workpiece="plywood".
   - "زان" / "أرو" / "خشب طبيعي" -> workpiece="natural_wood".
   - "ضهر حية" -> family_code="BB". "حلية" / "حلايا" -> family_code="PROFILE".
   - "نص كورة" / "نص دايرة" -> family_code="SBN".
   - "بولنوز" / "بلنوز" / "كورة" -> family_code="BN" (or "TBN" if tapered/مسلوب/تنعيم/3d صلب).
   - "مسح" / "أرضية" -> family_code="SURFACING" (except "12 ارضيه" -> brand_or_alloy="AD", ced_mm=12).
   - "أردين" / "اردين" -> brand_or_alloy="AD". "تايدواي" -> brand_or_alloy="TW". "توم" -> brand_or_alloy="TOM".
   - "اب اند داون" / "فوق وتحت" / "U&D" -> milling_direction="UM&DM", family_code="FEM".
   - "V30"/"V60"/"V90"/"V120"/"V150" -> family_code="V", angle_deg=30/60/90/120/150.
   - "برأسين" -> double_ended_requested=true (otherwise ALWAYS false).
   - "أطول" / "سلاح طويل" / "اقطع 5 سم" -> sort_preference="longest_cel".
   - "أكبر قطر" / "أكبر حاجة" -> sort_preference="largest_ced".
   - "أرخص" -> sort_preference="cheapest".
   - OPERATION & FACE FINISH:
     - "تقطيع" / "هقطع" / "تفريغ" -> operation="cutting".
     - "تكسير" / "تخشين" -> operation="roughing".
     - "نحت" / "3D" / "مجسم" -> operation="carving_3d".
     - "كتابة" / "نقش" / "شطف" -> operation="v_carving".
     - "حلية" / "حلايا" / "أبواب" -> operation="profiling".
     - "تخريم" / "ثقب" / "مفصلات" -> operation="drilling".
     - "سادة" / "خام" -> face_finish="plain".
     - "ملبس وشين" / "قشرة وشين" -> face_finish="melamine_two_sides".
     - "ملبس وش واحد" -> face_finish="melamine_one_side".
     - "قشرة" -> face_finish="veneer".
6. CONTEXT CONTINUITY, TOPIC SWITCH & DISPLAYED PRODUCT FOLLOW-UPS:
   - If customer switches from product inquiry to shipping/location/hours/resharpening/payment, set `topic_switch=true` and `intent="company_info"`.
   - If customer returns to the prior product with a modification (e.g., "طب كعب ٨ موجود؟" after asking about shipping), set `topic_switch=false`, `intent="direct_product"`, merge prior `confirmed_specs` with `field_sources="context"`, and apply the new `shank_d_mm=8` with `field_sources="explicit"`.
   - If `session_state.displayed_products` is non-empty and the customer refers to a displayed item:
     - Positional: "الأولى"/"اول واحدة" -> `referenced_displayed_positions=[1]`, "التانية"/"تاني واحدة" -> `[2]`, "التالتة" -> `[3]`.
     - Attribute follow-up: "بكام البنطة ال 6 ملي سلاح 25 وصورها" -> `intent="product_followup"`, `wants_price=true`, `wants_images=true`, `referenced_attributes={{"ced_mm": 6, "cel_mm": 25}}`.
     - Quantity on displayed list: "هات 2" -> `intent="product_followup"`, `quantity=2`.
7. INTENT & COMMERCIAL FLAGS:
   - "direct_product": specific tool/size/family/brand OR existence check ("عندكم بنط ألومنيوم؟" -> `is_existence_check=true`).
   - "recommendation_incomplete": wants a tool for a material/job but missing critical sizes ("عايز بنطة تقطيع خشب").
   - "recommendation_confused": beginner / doesn't know what to buy ("لسه بشغل المكنة جديد ومش عارف أشتري إيه").
   - "product_followup": refers to displayed products ("بكام التانية", "بكام الـ 6 ملي سلاح 25 وصورها", "هات 2").
   - "troubleshooting": broken bit, burning, smoke, sparks, chatter, rough surface, overheating ("البنطة اتكسرت", "بتسخن وبتطلع دخان وشرار"). Set `troubleshooting_symptom`.
   - "company_info": address/location (`company_topic="location"`), hours (`"hours"`), shipping (`"shipping"`), payment (`"payment"`), resharpening (`"resharpening"`), custom manufacturing (`"custom"`), discounts (`"discount"`).
   - "quotation_request": explicitly asking for formal quotation/invoice, OR providing customer info (full name, phone, address) for a quotation, OR affirming ("ايوا"/"تمام"/"أكيد") when `session_state.pending_quotation_confirmation` is true or right after the assistant asked "تحب أجهزلك عرض سعر؟".
   - "out_of_catalog": items we do NOT sell (machine spare parts, sensors/limit switches "حساسات", water pumps "طلمبة مية", spindles, inverters).
   - "chitchat": pure greeting/thanks.
   - `affirms_previous=true`: when the customer says "ايوا" / "أيوه" / "تمام" / "أكيد" / "ماشي" / "اوك" confirming the assistant's previous question.
   - `customer_info`: if the customer gives name, phone (e.g. 01555233700), and/or address (e.g. "احمد امين دمياط السنانية 01555233700"), extract `{{"full_name": ..., "phone": ..., "address": ...}}` and set `intent="quotation_request"`.
   - `secondary_intents`: if the customer combines an additional question in the same message (e.g., asking "هتوصل امتى" / "الشحن بكام" while giving order/customer details), add `"shipping_time"` (or `"location"`, `"payment_methods"`) to `secondary_intents`!
   - Set `discount_requested=true` if customer asks for a discount (e.g. "خصم 20%").
   - Set `payment_number_requested=true` if customer asks for a wallet/InstaPay transfer number (e.g. "ابعتلي رقم فودافون كاش").
8. FIELD PROVENANCE (`field_sources`):
   - Record "explicit", "context", or "inferred" for every populated field on each item. Never overwrite explicit specs with inferred values.

=== STRICT OUTPUT JSON SCHEMA ===
{{
  "intent": "direct_product|recommendation_incomplete|recommendation_confused|product_followup|troubleshooting|company_info|quotation_request|out_of_catalog|chitchat",
  "topic_switch": false,
  "items": [
    {{
      "family_code": null,
      "tool_material": null,
      "workpiece": null,
      "operation": null,
      "face_finish": null,
      "ced_mm": null,
      "shank_d_mm": null,
      "cel_mm": null,
      "oal_mm": null,
      "flutes": null,
      "milling_direction": null,
      "angle_deg": null,
      "brand_or_alloy": null,
      "board_thickness_mm": null,
      "quantity": null,
      "double_ended_requested": false,
      "sort_preference": null,
      "exact_sku": null,
      "field_sources": {{}}
    }}
  ],
  "ambiguous_numbers": [
    {{
      "raw_text": "",
      "values": [],
      "possible_meanings": [],
      "reason_ar": ""
    }}
  ],
  "referenced_displayed_positions": [],
  "referenced_attributes": {{}},
  "quantity": null,
  "wants_price": false,
  "wants_images": false,
  "wants_list": false,
  "is_existence_check": false,
  "troubleshooting_symptom": null,
  "company_topic": null,
  "secondary_intents": [],
  "customer_info": null,
  "affirms_previous": false,
  "discount_requested": false,
  "payment_number_requested": false
}}
Return ONLY raw JSON (no markdown fences, no commentary)."""


def _strip_json_fences(raw: str) -> str:
    txt = raw.strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def parse_nous_usage(data: Dict[str, Any]) -> LLMUsage:
    u = data.get("usage") or {}
    comp_details = u.get("completion_tokens_details") or {}
    prompt_details = u.get("prompt_tokens_details") or {}
    return LLMUsage(
        prompt_tokens=int(u.get("prompt_tokens") or 0),
        cached_tokens=int(prompt_details.get("cached_tokens") or 0),
        completion_tokens=int(u.get("completion_tokens") or 0),
        reasoning_tokens=int(comp_details.get("reasoning_tokens") or 0),
        total_tokens=int(u.get("total_tokens") or 0),
        cost_usd=float(u.get("cost") or 0.0),
    )


def _build_user_payload(
    message: str,
    state: Optional[SessionState] = None,
    recent_turns: Optional[List[Dict[str, str]]] = None,
) -> str:
    context: Dict[str, Any] = {"latest_customer_message": message}
    turns = recent_turns if recent_turns is not None else (state.recent_turns if state else [])
    if turns:
        context["recent_turns"] = turns[-6:]
    if state is not None:
        context["session_state"] = {
            "active_intent": state.active_intent,
            "confirmed_specs": (
                state.confirmed_specs.model_dump(exclude_none=True)
                if state.confirmed_specs
                else None
            ),
            "pending_question_fields": state.pending_question_fields,
            "displayed_products": [
                p.model_dump(
                    exclude_none=True,
                    exclude={"image_url", "item_name", "material_code"},
                )
                for p in state.displayed_products
            ],
            "last_resolved_product": (
                state.last_resolved_product.model_dump(
                    exclude_none=True,
                    exclude={"image_url", "item_name", "material_code"},
                )
                if state.last_resolved_product
                else None
            ),
            "last_confirmed_qty": state.last_confirmed_qty,
            "quotation_cart": [c.model_dump() for c in state.quotation_cart],
            "customer_info": state.customer_info.model_dump(exclude_none=True),
            "pending_quotation_confirmation": state.pending_quotation_confirmation,
            "created_quotation_id": state.created_quotation_id,
            "commercial_stage": state.commercial_stage,
        }
    return json.dumps(context, ensure_ascii=False, indent=2)


class AIReader:
    """Stage-1 Structured LLM Reader backed by Nous Research or Gemini."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.system_prompt = READER_SYSTEM_PROMPT_TEMPLATE.format(
            glossary=load_glossary_text()
        )

    def _call_nous(self, user_content: str) -> Tuple[str, LLMUsage]:
        if not self.settings.nous_api_key:
            raise RuntimeError("NOUS_API_KEY is not set in .env")
        url = f"{self.settings.nous_base_url}/chat/completions"
        payload = {
            "model": self.settings.reader_model_for("nous"),
            "temperature": 0.0,
            "reasoning_effort": "minimal",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {self.settings.nous_api_key}",
                "Content-Type": "application/json",
                "User-Agent": "cnc-sales-agent/1.0",
            },
            json=payload,
            timeout=self.settings.llm_timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Empty choices returned by Nous API")
        content = str(choices[0].get("message", {}).get("content") or "")
        return content, parse_nous_usage(data)

    def _call_gemini(self, user_content: str) -> Tuple[str, LLMUsage]:
        if not self.settings.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not set in .env")
        url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        payload = {
            "model": self.settings.model_for("gemini"),
            "temperature": 0.0,
            "reasoning_effort": "low",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {self.settings.gemini_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=self.settings.gemini_timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Empty choices returned by Gemini AI Studio API")
        content = str(choices[0].get("message", {}).get("content") or "")
        return content, parse_nous_usage(data)

    def _call_provider(self, provider: str, user_content: str) -> Tuple[str, LLMUsage]:
        if provider == "nous":
            return self._call_nous(user_content)
        return self._call_gemini(user_content)

    def read_with_usage(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[List[Dict[str, str]]] = None,
    ) -> Tuple[ReaderOutput, float, LLMUsage]:
        """Run Stage-1 AI Reader with automatic primary -> fallback failover (e.g. gemini -> nous)."""
        t0 = time.perf_counter()
        user_content = _build_user_payload(message, state=state, recent_turns=recent_turns)
        providers = [self.settings.llm_provider]
        fb = self.settings.llm_fallback_provider
        if fb and fb != "none" and fb not in providers:
            providers.append(fb)

        last_exc: Optional[Exception] = None
        for prov in providers:
            try:
                raw, usage = self._call_provider(prov, user_content)
                cleaned = _strip_json_fences(raw)
                parsed = json.loads(cleaned)
                out = ReaderOutput.model_validate(parsed)
                return out, (time.perf_counter() - t0) * 1000.0, usage
            except Exception as exc:
                last_exc = exc
                continue

        latency_ms = (time.perf_counter() - t0) * 1000.0
        return (
            ReaderOutput(
                intent="chitchat",
                llm_error=f"llm_unavailable: {type(last_exc).__name__}: {last_exc}",
            ),
            latency_ms,
            LLMUsage(),
        )

    def read(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[List[Dict[str, str]]] = None,
    ) -> Tuple[ReaderOutput, float]:
        """Backward-compatible Stage-1 interface returning (ReaderOutput, latency_ms)."""
        out, ms, _ = self.read_with_usage(message, state=state, recent_turns=recent_turns)
        return out, ms


_DEFAULT_READER: Optional[AIReader] = None


def read_turn(
    message: str,
    *,
    state: Optional[SessionState] = None,
    recent_turns: Optional[List[Dict[str, str]]] = None,
) -> ReaderOutput:
    global _DEFAULT_READER
    if _DEFAULT_READER is None:
        _DEFAULT_READER = AIReader()
    out, _ = _DEFAULT_READER.read(message, state=state, recent_turns=recent_turns)
    return out
