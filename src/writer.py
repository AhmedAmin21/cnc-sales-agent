"""
Stage 3: Egyptian Arabic Writer + Scoped Guard (src/writer.py).

- Receives ONLY pre-verified Stage-2 DialogDecision payloads.
- Outputs strict JSON: {"bubbles": [...], "images": [...]}.
- Scoped Guard strictly blocks:
    * raw/internal JSON leaks
    * fabricated prices not in verified_prices
    * internal SKU codes (unless asked)
    * unauthorized discount/delivery promises
    * payment/wallet numbers outside commercial_stage == "payment"
    * missing safety stop warning when safety_stop_required == True
  NEVER rejects valid customer-facing questions containing numbers (e.g. "الكولت عندك 6 ملي؟").
  NEVER replaces a rejected answer with a raw catalog dump.
"""

from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
import yaml

from src.config import DATA_DIR, Settings, get_settings
from src.reader import _strip_json_fences, parse_nous_usage
from src.schemas import DialogDecision, ImageAttachment, LLMUsage, WriterOutput

ARABIC_TO_LATIN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789.")
INTERNAL_SKU_RE = re.compile(
    r"\b(?:C|HSS|TCT|CW|CM|ERC|ERHN|SNW|M&G|AD|TW)-[A-Z0-9]{4,}\b",
    re.IGNORECASE,
)
JSON_LEAK_RE = re.compile(r'\{\s*"(?:bubbles|intent|items|images|sku|item_code)"\s*:')
PRICE_MENTION_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:ج\.م|جنيه|جنية|EGP|egp)")
WALLET_NUMBER_RE = re.compile(r"(?<!\d)(?:\+?20)?0?1[0125]\d{8}(?!\d)")
STOP_SAFETY_WORDS = ("وقف", "أوقف", "اوقف", "طفي", "اطفي", "إيقاف", "ايقاف", "الأمان", "الامان")
DISCOUNT_PROMISE_RE = re.compile(
    r"(?:أكيد|تمام|موافق|حاضر).{0,25}(?:خصم\s*\d+|\d+\s*%)|(?:خصم\s*\d+\s*%\s*(?:متاح|موجود|موافق))"
)
DELIVERY_PROMISE_RE = re.compile(r"(?:هتوصلك|هيوصل)\s*(?:بكرة|غداً|الساعة\s*\d+|يوم\s*\w+\s*أكيد)")


@lru_cache(maxsize=1)
def load_approved_company_phones() -> Set[str]:
    """Single source of truth: load normalized approved company phones from data/company_facts.yaml."""
    path = DATA_DIR / "company_facts.yaml"
    if not path.exists():
        return set()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_phones = (data.get("company") or {}).get("approved_phones") or []
    phones: Set[str] = set()
    for p in raw_phones:
        digits = re.sub(r"\D", "", str(p or ""))
        if digits.startswith("20"):
            digits = "0" + digits[2:]
        elif len(digits) == 10 and not digits.startswith("0"):
            digits = "0" + digits
        if digits:
            phones.add(digits)
    return phones


@lru_cache(maxsize=1)
def _parse_golden_replies() -> Tuple[str, Dict[int, str]]:
    """Parse data/golden_replies.md into (rules_header, {example_num: section_text})."""
    path = DATA_DIR / "golden_replies.md"
    if not path.exists():
        return "", {}
    text = path.read_text(encoding="utf-8")
    parts = re.split(r"(?=^###\s+\d+\.)", text, flags=re.MULTILINE)
    header = parts[0].strip()
    examples: Dict[int, str] = {}
    for sec in parts[1:]:
        m = re.match(r"^###\s+(\d+)\.", sec.strip())
        if m:
            examples[int(m.group(1))] = sec.strip()
    return header, examples


def select_golden_replies(decision: Optional[DialogDecision] = None) -> str:
    """
    Intent-selected golden_replies.md builder (replaces the old [:3500] hard slice).
    Keeps the formatting header + ONLY 2-3 examples matching the current decision/rule,
    always selecting Example 10 for shipping and Example 11 for payment rules.
    """
    header, examples = _parse_golden_replies()
    if not examples:
        return header

    chosen_ids: List[int] = []
    if decision is None:
        chosen_ids = [1, 2, 7]
    else:
        rule = (decision.dialog_rule_fired or "").lower()
        action = (decision.action or "").lower()
        sec_text = " ".join(decision.secondary_answers_ar or [])

        if action == "ask_confused" or "confused" in rule:
            chosen_ids = [6, 2]
        elif action == "troubleshooting_reply" or "troubleshoot" in rule:
            chosen_ids = [7, 8]
        elif "shipping" in rule or "شحن" in sec_text or "الموقف" in sec_text:
            chosen_ids = [10, 2]
        elif "payment" in rule or "commercial_guard" in rule or "إنستا باي" in sec_text or "الدفع" in sec_text:
            chosen_ids = [11, 10]
        elif "resharpening" in rule:
            chosen_ids = [9, 10]
        elif action in ("ask_missing_specs", "ask_ambiguous_number"):
            chosen_ids = [5, 2]
        elif action == "out_of_stock_notice":
            chosen_ids = [3, 4]
        else:
            # show_products / technical_or_objection_reply
            chosen_ids = [1, 2, 5]

        # Always include Example 10 if shipping is relevant, Example 11 if payment/commercial is relevant
        if ("shipping" in rule or "شحن" in sec_text) and 10 not in chosen_ids:
            chosen_ids.append(10)
        if ("payment" in rule or "commercial" in rule or "quotation" in rule) and 11 not in chosen_ids:
            chosen_ids.append(11)

    selected_blocks = [examples[i] for i in chosen_ids[:3] if i in examples]
    if not selected_blocks:
        return header
    return header + "\n\n" + "\n\n".join(selected_blocks)


@lru_cache(maxsize=1)
def load_golden_replies_excerpt() -> str:
    """Backward-compatible helper returning the default concise selected golden replies."""
    return select_golden_replies(None)


WRITER_SYSTEM_PROMPT_TEMPLATE = """You are Stage 3 (Egyptian Arabic WhatsApp Writer) for CNC Leaders (الرواد).
Write a short, natural, human Egyptian Arabic WhatsApp reply grounded STRICTLY in the Stage-2 JSON payload.

=== MANDATORY RULES ===
1. FORMAT:
   - Return ONLY valid JSON: {{"bubbles": ["..."]}}
   - MAX 2 bubbles. If bubble 1 is short, put everything (including the closing question) in 1 single bubble.
   - MAX 1 question mark (`؟`) across the ENTIRE reply (bundle missing specs into ONE single question sentence with ONE `؟` at the end).
   - NO long paragraphs, NO lectures comparing carbide vs HSS, NO internal SKU/item codes (like C-100109 or HSS-TBN6).
   - Say "صلب" instead of "HSS".
2. STRICT GROUNDING (ZERO FABRICATION):
   - Use ONLY prices from `grouped_variants[].variants[].price_egp`. If a price is null, write "السعر مع عرض السعر". NEVER invent a price!
   - Present grouped variants cleanly: if one bit has multiple flute lengths, list them compactly under one header (e.g., "سلاح 25 مم: 660 ج.م، سلاح 22 مم: 635 ج.م") instead of repeating the full name.
   - **CLOSING QUESTION WHEN 2+ OPTIONS ARE SHOWN:** Whenever you display 2 or more distinct products/options, ALWAYS end with "محتاج أنهي واحدة فيهم وكام قطعة؟" (NEVER ask just "محتاج كام قطعة؟" when multiple options are listed). Only ask "محتاج كام قطعة؟" when exactly 1 option is shown.
   - If `other_lengths_available` is true, add a brief note like "(ومتاح أطوال سلاح تانية)".
   - If `stock_shortfalls` is non-empty, warn honestly with exact `available_qty` (e.g., "المتاح حالياً في المخزن X قطعة بس من الـ Y المطلوبين").
   - If `action == "out_of_stock_notice"`, state clearly "للأسف المقاس ده مش متوفر في المخزن حالياً" and end with ONE short helpful question asking if another length or shank works (never a dead-end sentence), without inventing misleading substitutes.
   - If `action == "ask_ambiguous_number"`, ask cleanly whether the two numbers mean flute length (سلاح) in mm or overall length (طول كلي) in cm — NEVER mention weird decimals like "6.12".
   - If `action == "troubleshooting_reply"`, be empathetic ("معلش يا هندسة"), briefly mention the top 1-2 likely causes from `troubleshooting_snippet`, and ask ONLY the missing diagnostic facts in ONE single question with ONE `؟`. NEVER invent RPM/feed numbers!
   - If `action == "ask_missing_specs"`: if the customer's message asks a technical/machining question OR `approved_guidance` is present in the payload, FIRST answer/address it concisely in 1-2 natural Egyptian Arabic sentences (keeping the iron fence 100% locked on prices, stock, sizes, policies, and promises), THEN close by asking ONLY the exact fields listed in `missing_fields` in ONE concise Egyptian sentence with ONE `؟`. If the customer did NOT ask a technical question and `approved_guidance` is empty, ask ONLY the exact fields in `missing_fields`. **HARD RULE: NEVER re-ask for any field present in `already_confirmed_specs` (such as `workpiece`, `operation`, `face_finish`, `board_thickness_mm`, `ced_mm`, or `shank_d_mm`)!**
   - If `action == "ask_confused"`, reassure briefly, mention the 3 main bit types in 3 short bullets (قطع / بول نوز 3D / حرف V), and ask ONE closing question ONLY for the fields in `missing_fields` (never re-ask anything in `already_confirmed_specs`).
   - NEVER promise unauthorized discounts, exact delivery dates, or disclose wallet/transfer numbers unless `commercial_stage == "payment"`.
3. GUIDANCE & GENERAL CNC FLUENCY (IRON FENCE LOCKED ON ALL CATALOG/COMPANY FACTS):
   - When `approved_guidance` is provided in the payload, weave its technical/sales points naturally into Egyptian Arabic tailored to the customer's exact question (never copy-paste robotically, and never invent prices, stock, sizes, shipping fees/ETAs, discounts, or payment numbers).
   - For general CNC machining questions not covered by `approved_guidance` or catalog facts, answer naturally in 1–2 concise Egyptian Arabic sentences from general machining knowledge instead of replying "مش متوفر عندي تأكيد", then guide back to the next step.

=== TONE & STYLE EXAMPLES ===
{golden_replies}

Return ONLY raw JSON: {{"bubbles": ["..."]}}"""


def scoped_guard_check(
    bubbles: List[str],
    *,
    decision: DialogDecision,
    commercial_stage: str = "inquiry",
) -> Tuple[bool, List[str]]:
    """
    Scoped Guard (NOT a dumb regex validator):
    - Strictly blocks JSON leaks, fabricated prices, internal SKUs, unauthorized discounts/delivery,
      early payment numbers, missing safety stop warning, >2 bubbles, >1 question.
    - NEVER rejects valid customer-facing questions containing numbers (e.g. "الكولت عندك 6 ملي؟").
    """
    rejections: List[str] = []
    if not bubbles or not any(b.strip() for b in bubbles):
        return False, ["empty_reply"]

    full_text = "\n".join(bubbles).translate(ARABIC_TO_LATIN_DIGITS)

    if len(bubbles) > 2:
        rejections.append(f"too_many_bubbles:{len(bubbles)}")

    q_count = full_text.count("؟") + full_text.count("?")
    if q_count > 1:
        rejections.append(f"too_many_questions:{q_count}")

    if JSON_LEAK_RE.search(full_text):
        rejections.append("internal_json_leak")

    sku_leaks = INTERNAL_SKU_RE.findall(full_text)
    if sku_leaks:
        rejections.append(f"internal_sku_shown:{sku_leaks[:2]}")

    allowed_prices = {int(round(p)) for p in decision.verified_prices if p is not None}
    for m in PRICE_MENTION_RE.finditer(full_text):
        raw = m.group(1).replace(",", "")
        try:
            val = int(round(float(raw)))
        except ValueError:
            continue
        if val not in allowed_prices:
            rejections.append(f"fabricated_price:{val}")

    if commercial_stage != "payment":
        approved_phones = load_approved_company_phones()
        compact = re.sub(r"[\s\-]", "", full_text)
        for m in WALLET_NUMBER_RE.finditer(compact):
            digits = re.sub(r"\D", "", m.group(0))
            if digits.startswith("20"):
                digits = "0" + digits[2:]
            elif not digits.startswith("0") and len(digits) == 10:
                digits = "0" + digits
            if digits not in approved_phones:
                rejections.append("early_payment_number")
                break

    if DISCOUNT_PROMISE_RE.search(full_text):
        rejections.append("unauthorized_discount_promise")

    if DELIVERY_PROMISE_RE.search(full_text):
        rejections.append("unauthorized_delivery_promise")

    if decision.safety_stop_required:
        if not any(w in full_text for w in STOP_SAFETY_WORDS):
            rejections.append("missing_safety_stop_warning")

    return (len(rejections) == 0), rejections


def _fmt_n(val: Optional[float]) -> str:
    if val is None:
        return ""
    return str(int(val)) if abs(val - round(val)) < 1e-6 else f"{val:g}"


def _clean_fallback_reply(decision: DialogDecision) -> List[str]:
    """
    Natural, concise Egyptian Arabic fallback if Writer LLM fails or is rejected by Scoped Guard.
    NEVER dumps raw catalog JSON.
    """
    if decision.action == "out_of_stock_notice":
        return [
            "للأسف يا هندسة المقاس ده مش متوفر في المخزن حالياً. تحب نرشحلك مقاس تاني قريب أو نتابع معاك أول ما يتوفر؟"
        ]
    if decision.action == "ask_ambiguous_number":
        return [
            "يا هندسة تقصد بالمقاسين دول طول السلاح بالملي ولا الطول الكلي بالسنتي؟"
        ]
    if decision.action == "ask_missing_specs":
        return [
            "عشان أرشحلك الأنسب يا هندسة، قولي هتشتغل على خامة إيه (MDF ولا خشب طبيعي)، والقطر والكعب وسمك اللوح كام؟"
        ]
    if decision.action == "ask_confused":
        return [
            "ولا يهمك يا هندسة، أهم 3 أنواع: بنطة قطع للتفريغ، بول نوز للـ 3D، وحرف V للكتابة والنقش.",
            "هتشتغل على خامة إيه الأول (MDF ولا خشب طبيعي ولا أكريليك)؟",
        ]
    if decision.action == "troubleshooting_reply":
        return [
            "معلش يا هندسة، غالباً المشكلة بتكون من الكولت أو عمق النزول. بتنزل كام مم في المشوار والكولت مقاسه نفس الكعب بالظبط؟"
        ]
    if decision.action == "show_products" and decision.grouped_variants:
        lines: List[str] = []
        for grp in decision.grouped_variants[:4]:
            v_parts = []
            for v in grp.variants[:4]:
                cel_s = f"سلاح {_fmt_n(v.get('cel_mm'))}" if v.get("cel_mm") else ""
                p_s = f"{_fmt_n(v.get('price_egp'))} ج.م" if v.get("price_egp") is not None else "السعر مع عرض السعر"
                v_parts.append(f"{cel_s}: {p_s}".strip(": "))
            note = " (ومتاح أطوال تانية)" if grp.other_lengths_available else ""
            sf = (
                f" — ملحوظة: المتاح حالياً {_fmt_n(grp.max_available_qty)} قطعة بس"
                if grp.stock_shortfall
                else ""
            )
            lines.append(f"- {grp.group_label_ar} ({' | '.join(v_parts)}){note}{sf}")
        total_opts = sum(len(g.variants) for g in decision.grouped_variants[:4])
        closing_q = "محتاج أنهي واحدة فيهم وكام قطعة؟" if total_opts >= 2 else "محتاج كام قطعة؟"
        return ["\n".join(lines), closing_q]

    return [
        "معلش يا هندسة فيه عطل تقني مؤقت حالياً، جرب تبعتلي رسالتك تاني بعد دقيقة."
    ]


class EgyptianWriter:
    """Stage-3 Egyptian Arabic Writer with Scoped Guard."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.system_prompt = self.build_system_prompt(None)

    def build_system_prompt(self, decision: Optional[DialogDecision] = None) -> str:
        return WRITER_SYSTEM_PROMPT_TEMPLATE.format(
            golden_replies=select_golden_replies(decision)
        )

    def _call_provider(
        self,
        provider: str,
        payload_json: str,
        *,
        system_prompt: Optional[str] = None,
    ) -> Tuple[str, LLMUsage]:
        sys_prompt = system_prompt or self.system_prompt
        if provider == "nous":
            if not self.settings.nous_api_key:
                raise RuntimeError("NOUS_API_KEY is not set")
            url = f"{self.settings.nous_base_url}/chat/completions"
            body = {
                "model": self.settings.writer_model_for("nous"),
                "temperature": 0.2,
                "max_tokens": 600,
                "reasoning_effort": "minimal",
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": payload_json},
                ],
            }
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.settings.nous_api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "cnc-sales-agent/1.0",
                },
                json=body,
                timeout=self.settings.llm_timeout_seconds,
            )
            resp.raise_for_status()
            data = resp.json()
            content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            return content, parse_nous_usage(data)

        if not self.settings.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {self.settings.gemini_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": self.settings.model_for("gemini"),
                "temperature": 0.2,
                "max_tokens": 600,
                "reasoning_effort": "low",
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": payload_json},
                ],
            },
            timeout=self.settings.gemini_timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
        return content, parse_nous_usage(data)

    def _call_llm(
        self,
        payload_json: str,
        *,
        system_prompt: Optional[str] = None,
    ) -> Tuple[str, LLMUsage]:
        providers = [self.settings.llm_provider]
        fb = self.settings.llm_fallback_provider
        if fb and fb != "none" and fb not in providers:
            providers.append(fb)
        last_exc: Optional[Exception] = None
        for prov in providers:
            try:
                return self._call_provider(prov, payload_json, system_prompt=system_prompt)
            except Exception as exc:
                last_exc = exc
                continue
        raise RuntimeError(f"All LLM providers failed: {last_exc}") from last_exc

    def write_checked(
        self,
        *,
        user_message: str,
        decision: DialogDecision,
        commercial_stage: str = "inquiry",
    ) -> Tuple[WriterOutput, Optional[Dict[str, Any]], str, List[str], float, LLMUsage]:
        """
        Generate Egyptian Arabic reply and validate with Scoped Guard.
        Returns: (checked_output, raw_writer_dict, guard_status, rejections, latency_ms, usage)
        """
        t0 = time.perf_counter()
        writer_input = {
            "customer_message": user_message,
            "commercial_stage": commercial_stage,
            "decision": decision.model_dump(exclude_none=True),
        }
        payload_json = json.dumps(writer_input, ensure_ascii=False)
        turn_sys_prompt = self.build_system_prompt(decision)

        try:
            raw_text, usage = self._call_llm(payload_json, system_prompt=turn_sys_prompt)
            raw_dict = json.loads(_strip_json_fences(raw_text))
            raw_bubbles = [str(b).strip() for b in (raw_dict.get("bubbles") or []) if str(b).strip()]
        except Exception as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            fb_bubbles = _clean_fallback_reply(decision)
            return (
                WriterOutput(bubbles=fb_bubbles, images=decision.images_to_attach),
                {"error": f"{type(exc).__name__}: {exc}"},
                "writer_error_fallback",
                [f"writer_exception:{type(exc).__name__}"],
                ms,
                LLMUsage(),
            )

        ok, rejections = scoped_guard_check(
            raw_bubbles, decision=decision, commercial_stage=commercial_stage
        )
        ms = (time.perf_counter() - t0) * 1000.0

        if ok:
            return (
                WriterOutput(bubbles=raw_bubbles, images=decision.images_to_attach),
                raw_dict,
                "passed",
                [],
                ms,
                usage,
            )

        # Soft-fix minor bubble/question count if NO critical safety/price/SKU/JSON violation occurred
        critical_prefix = (
            "internal_json_leak",
            "fabricated_price",
            "internal_sku_shown",
            "early_payment_number",
            "unauthorized_discount_promise",
            "unauthorized_delivery_promise",
            "missing_safety_stop_warning",
        )
        has_critical = any(r.startswith(critical_prefix) for r in rejections)
        if not has_critical and raw_bubbles:
            fixed = raw_bubbles[:2]
            # Collapse extra '?' / '؟' keeping only the last question mark
            joined = "\n|||BUBBLE|||\n".join(fixed)
            q_positions = [i for i, ch in enumerate(joined) if ch in ("؟", "?")]
            if len(q_positions) > 1:
                chars = list(joined)
                for pos in q_positions[:-1]:
                    chars[pos] = "،"
                joined = "".join(chars)
            fixed = [b.strip() for b in joined.split("\n|||BUBBLE|||\n") if b.strip()][:2]
            ok2, rej2 = scoped_guard_check(fixed, decision=decision, commercial_stage=commercial_stage)
            if ok2:
                return (
                    WriterOutput(bubbles=fixed, images=decision.images_to_attach),
                    raw_dict,
                    "sanitized",
                    rejections,
                    ms,
                    usage,
                )

        # Clean natural Egyptian Arabic fallback (never a raw catalog dump!)
        fb_bubbles = _clean_fallback_reply(decision)
        return (
            WriterOutput(bubbles=fb_bubbles, images=decision.images_to_attach),
            raw_dict,
            "rejected_fallback",
            rejections,
            ms,
            usage,
        )
