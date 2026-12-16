"""
Stage 2: Deterministic Python Engine (Zero LLM).

Phase 2 Complete Engine:
1. Number & Unit Guard (strips hallucinated numbers, normalizes cm->mm, tracks provenance)
2. Explicit SessionState management (topic-switch preservation, pending_question binding)
3. Reference Resolver (resolves displayed_products follow-ups BEFORE new catalog search;
   forces "أنهي واحدة؟" clarification on ambiguous "هات 2")
4. Soft Catalog Matcher over data/catalog_clean.json (733 SKUs):
   - Application-safe out-of-stock fallbacks (never substitutes ALEM/ALV/M&G_TOOL for wood/carving)
   - Excludes 12 double-ended bits unless explicitly requested
   - Multi-item arrays preserved independently
5. Live ERPNext Enrichment + Stock Shortfall Detection (0 < stock < requested_qty)
6. Smart Variant Grouping + Code-Enforced Dialog Rules + Fast-Path
7. Full 3-Stage turn orchestration with Stage-3 Writer, Scoped Guard, and SQLite Telemetry
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import yaml

from src.config import DATA_DIR
from src.erp_client import ERPNextReadOnlyClient
from src.reader import AIReader
from src.schemas import (
    CandidateItem,
    CartItem,
    CustomerInfo,
    DialogDecision,
    DisplayedProduct,
    GroupedVariantLine,
    ImageAttachment,
    ItemMatchGroup,
    LLMUsage,
    MatchResult,
    ReaderOutput,
    RequestedItemSpec,
    SessionState,
    TurnResponse,
)
from src.telemetry import TelemetryStore

ARABIC_TO_LATIN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789.")
NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")

ARABIC_NUMBER_WORDS: Dict[str, float] = {
    "واحد": 1.0,
    "واحدة": 1.0,
    "واحده": 1.0,
    "اتنين": 2.0,
    "اثنين": 2.0,
    "تلاتة": 3.0,
    "تلاته": 3.0,
    "ثلاثة": 3.0,
    "ثلاثه": 3.0,
    "أربعة": 4.0,
    "اربعة": 4.0,
    "اربعه": 4.0,
    "أربعه": 4.0,
    "خمسة": 5.0,
    "خمسه": 5.0,
    "ستة": 6.0,
    "سته": 6.0,
    "سبعة": 7.0,
    "سبعه": 7.0,
    "تمانية": 8.0,
    "تمانيه": 8.0,
    "ثمانية": 8.0,
    "ثمانيه": 8.0,
    "تسعة": 9.0,
    "تسعه": 9.0,
    "عشرة": 10.0,
    "عشره": 10.0,
    "دستة": 12.0,
    "دسته": 12.0,
}

BARE_AFFIRMATIVES: Set[str] = {
    "اه",
    "آه",
    "ايوا",
    "أيوا",
    "ايوه",
    "أيوه",
    "تمام",
    "أكد",
    "اكد",
    "موافق",
    "أكيد",
    "اكيد",
    "ماشي",
    "اوك",
    "نعم",
    "yes",
    "ok",
}

BARE_GREETINGS: Set[str] = {
    "السلام عليكم",
    "سلام عليكم",
    "وعليكم السلام",
    "اهلا",
    "أهلا",
    "أهلاً",
    "اهلا بيك",
    "أهلا بيك",
    "هاي",
    "hi",
    "hello",
    "مساء الخير",
    "صباح الخير",
    "ازيك",
    "أزيك",
}

BARE_SKU_REQUESTS: Set[str] = {
    "ممكن كود البنطة",
    "ممكن كود البنطه",
    "كود البنطة",
    "كود البنطه",
    "كود الصنف",
    "الكود",
    "كودها",
    "كوده",
    "sku",
}

EXPLICIT_SKU_KEYWORDS = (
    "كود البنطة",
    "كود البنطه",
    "كود الصنف",
    "الكود",
    "كودها",
    "كوده",
    "sku",
)

ACCESSORY_FAMILIES = {"COLLET", "NUT", "SPANNER", "EXT_HOLDER", "BRUSH"}
TOOL_HOLDING_FAMILIES = ACCESSORY_FAMILIES
ER_SERIES_RE = re.compile(
    r"(?:er|إي\s*آر|اي\s*ار|اى\s*ار|إي\s*ار|اي\s*آر)[\s\-_]*(11|16|20|25|32)\b",
    re.IGNORECASE,
)
COLLET_QA_TRIGGERS = (
    "0.008",
    "الكولت العادي",
    "كولت الدقة",
    "الكولت الدقة",
    "دقة الكولت",
    "كولت دقة",
)
COLLET_COMPAT_SAFETY_VERBS = ("ينفع", "يركب", "أركب", "اركب", "أركبها", "اركبها", "تركب", "تطابق", "يطابق")
TOOL_HOLDING_MENTION_WORDS = ("كولت", "صامولة", "صاموله", "تطويلة", "تطويله", "مفتاح كولت", "سبندل")
WORKSHOP_RESHARPENING_RE = re.compile(
    r"(?:سن\s+(?:ال)?بنط|سن\s+للبنط|إعادة\s+سن|اعاد[ةه]\s+سن|شحذ|تسنين|"
    r"(?:^|[\s،؟?!])(?:بتسنو?ا?|تتسن|يتسنو?ا?|بنسن|[أا]سن(?:هم|ها)?)(?=$|[\s،؟?.!])|"
    r"\bresharpen\w*)",
    re.IGNORECASE,
)
WORKSHOP_BIT_SHORTENING_RE = re.compile(
    r"(?:تقصير|بتقصرو?ا?|تقصرو?ا?|تقصّر|[أا]قصر(?:ها|هم|ه)?|نقصر(?:ها|هم)?|تتقصر|يتقصر|\bshorten\w*)",
    re.IGNORECASE,
)
WORKSHOP_CUSTOM_MFG_RE = re.compile(
    r"(?:تصنيع(?:\s+مخصوص)?|بتصنعو?ا?|تصنعو?ا?|عمول[ةه]|تفصيل(?:\s+بنط[ةه]?)?|مخصوص\s+من\s+عمود|\bcustom\s+manufactur\w*)",
    re.IGNORECASE,
)
WORKSHOP_SHIPPING_RE = re.compile(
    r"(?:شحن|بتشحنو?ا?|نشحن|شحنا|توصيل|هتوصل|يوصل\s+بكر[ةه]|الموقف|شرك[ةه]\s+الشحن)",
    re.IGNORECASE,
)
WORKSHOP_LOCATION_HOURS_RE = re.compile(
    r"(?:عنوان(?:كم|كوا)?|مكان(?:كم|كوا)?|فين\s+(?:المصنع|الفرع|الشرك[ةه])|مواعيد\s+(?:الشغل|العمل)|فاتحين\s+لحد|استلام\s+من\s+(?:الفرع|المصنع)|مين\s+[حهي]ستلم)",
    re.IGNORECASE,
)
WORKSHOP_CATALOG_PDF_RE = re.compile(r"(?:كتالوج|الكتالوج|\bpdf\b)", re.IGNORECASE)
WORKSHOP_RESHARP_NUANCE_RE = re.compile(
    r"(?:ينفع|ممكن|ينفعش|سعر\s+السن|بكام|بتتسن|يتسن|\d+\s*(?:مم|ملي|مل|mm))",
    re.IGNORECASE,
)
WORKSHOP_SHIPPING_NUANCE_RE = re.compile(
    r"(?:بكر[ةه]|بعد\s+بكر[ةه]|انهارد[ةه]|النهارد[ةه]|امتى|إمتى|يوصل|هيوصل|السبت|الجمع[ةه]|[أا]جاز[ةه]|الساع[ةه]|كام\s+يوم|قد\s+[إا]يه)",
    re.IGNORECASE,
)
SPECIALTY_NON_WOOD_FAMILIES = {"ALEM", "ALV", "M&G_TOOL"}
ALUMINUM_ACRYLIC_WORKPIECES = {"aluminum", "acrylic", "cladding"}
STONE_WORKPIECES = {"marble_granite", "stone"}

PRE_READER_SAFETY_TRIGGERS = (
    "ولعت",
    "بتولع",
    "نار",
    "حريق",
    "اتحرقت",
    "دخان",
    "شرار",
    "شرارة",
    "شياط",
    "كهربت",
    "كهرباء بتضرب",
    "شظايا",
)

SAFETY_PREVENTIVE_PHRASES = (
    "ميحرقش",
    "ما يحرقش",
    "مايحرقش",
    "عشان ميتحرقش",
    "عشان ما يتحرقش",
    "ميتحرقش",
    "من غير حرق",
    "بدون حرق",
    "ميعملش دخان",
    "من غير دخان",
)

TROUBLESHOOTING_COMPLAINT_RE = re.compile(
    r"(?:بتتكسر|بتكسر|اتكسرت|اتكسر|قطمت|بتقطم|مش\s+بتستحمل|مبتستحملش|"
    r"بتتلم|تلمت|بتبرد\s+بسرع[ةه]|مش\s+بتقطع|مبتقطعش|بتعجن|بتهرس|ضعيف[ةه]\s+في\s+شغل|"
    r"رعش[ةه]|اهتزاز|ريج[ةه]|تموجات|السطح\s+(?:طالع\s+)?مش\s+نضيف|سطح\s+خشن|تنسيل|تشليع|بتصفر|"
    r"اتعوجت|اتلوت|بتتعوج)",
    re.IGNORECASE,
)
TROUBLESHOOTING_PREVENTIVE_RE = re.compile(
    r"(?:مش\s+بتتكسر|ما\s*تتكسرش|متتكسرش|عشان\s+م(?:ا\s*)?تتكسرش|عشان\s+م(?:ا\s*)?تتلمش|من\s+غير\s+كسر)",
    re.IGNORECASE,
)

BARE_NUMBER_REPLY_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(?:مم|ملي|مل|ملم|mm)?\s*$",
    re.IGNORECASE,
)

BROWSE_ESCAPE_PHRASES = (
    "شوف اللي عندك",
    "شوف الي عندك",
    "شوفلي اي",
    "شوفلي أي",
    "هاتلي الكعوب",
    "ايه الكعوب",
    "إيه الكعوب",
    "عندك ايه",
    "عندك إيه",
    "عندك اقطار ايه",
    "عندك أقطار إيه",
    "عندك اقطار إيه",
    "اي كعب",
    "أي كعب",
    "اللي عندك",
)

FRUSTRATION_ESCALATION_PHRASES = (
    "حسبي الله",
    "حسبي اللة",
    "غش",
    "غشاشين",
    "نصب",
    "خسرتني",
    "خسرتوني",
    "مفيش فايدة",
    "مفيش فايده",
)

SAFETY_TRIGGER_KEYWORDS = (
    "ولعت",
    "بتولع",
    "شرار",
    "شرارة",
    "نار",
    "حريق",
    "اتحرقت",
    "دخان",
    "دخان كثيف",
    "شياط",
    "كهربت",
    "بتطير",
    "شظايا",
    "سخونة شديدة في الموتور",
    "ونة عنيف",
    "الموتور بيسخن",
    "كهرباء بتضرب",
)

FAMILY_COMPATIBILITY: Dict[str, Set[str]] = {
    "EM": {"EM", "FEM", "SEM", "REM"},
    "FEM": {"FEM", "EM", "TFEM"},
    "SEM": {"SEM", "SEMT", "RSEM"},
    "REM": {"REM", "RSEM", "RBN"},
    "BN": {"BN", "TBN", "FBN", "RBN", "RE"},
    "TBN": {"TBN", "RE", "BN", "TEM"},
    "RE": {"RE", "TBN", "FBN", "BN"},
    "ALEM": {"ALEM"},
    "ALV": {"ALV", "V"},
    "V": {"V", "ALV"},
    "BB": {"BB", "PROFILE"},
    "PROFILE": {"PROFILE", "BB"},
    "SBN": {"SBN", "BN"},
    "DRILL": {"DRILL", "HB"},
    "HB": {"HB", "DRILL"},
    "BEM": {"BEM"},
    "M&G_TOOL": {"M&G_TOOL"},
    "COLLET": {"COLLET"},
    "NUT": {"NUT"},
    "SPANNER": {"SPANNER"},
    "EXT_HOLDER": {"EXT_HOLDER"},
    "BRUSH": {"BRUSH"},
}

FAMILY_SHORT_AR: Dict[str, str] = {
    "ALEM": "بنطة ألومنيوم/أكريليك",
    "ALV": "بنطة كلادينج V",
    "FEM": "بنطة قطع حلزونية",
    "EM": "بنطة إندميل حلزونية",
    "SEM": "بنطة قطع سن عدل",
    "SEMT": "بنطة تفريغ سن عدل",
    "REM": "بنطة تكسير مشرشرة",
    "RSEM": "بنطة تكسير سن عدل",
    "TBN": "بنطة بول نوز مسلوبة",
    "BN": "بنطة بول نوز",
    "RBN": "بنطة تكسير بول نوز",
    "FBN": "بنطة تشطيب بول نوز",
    "RE": "بنطة تنعيم 3D مسلوبة",
    "V": "بنطة حرف V",
    "BB": "بنطة ضهر حية",
    "PROFILE": "بنطة حلية",
    "SBN": "بنطة نص كورة",
    "BEM": "بنطة مبرد",
    "DRILL": "بنطة تخريم",
    "HB": "بنطة مفصلات",
    "M&G_TOOL": "بنطة رخام وجرانيت",
    "COLLET": "كولت ER",
    "NUT": "صامولة كولت",
    "BRUSH": "فرشة تنظيف",
    "EXT_HOLDER": "تطويلة",
    "SPANNER": "مفتاح كولت",
}


@lru_cache(maxsize=1)
def load_catalog() -> List[Dict[str, Any]]:
    with (DATA_DIR / "catalog_clean.json").open("r", encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def load_catalog_by_sku() -> Dict[str, Dict[str, Any]]:
    return {
        str(it.get("item_code") or "").upper(): it
        for it in load_catalog()
        if it.get("item_code")
    }


@lru_cache(maxsize=1)
def load_company_facts() -> Dict[str, Any]:
    with (DATA_DIR / "company_facts.yaml").open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=1)
def load_troubleshooting() -> Dict[str, Any]:
    with (DATA_DIR / "troubleshooting.yaml").open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=1)
def load_profile_index() -> List[Dict[str, Any]]:
    """Load matched primary profile-bit visual index entries from data/profile_index.json once ($0.00)."""
    idx_path = DATA_DIR / "profile_index.json"
    if not idx_path.is_file():
        return []
    rows = json.loads(idx_path.read_text(encoding="utf-8"))
    return [
        r
        for r in rows
        if r.get("in_catalog") and not str(r.get("item_code") or "").endswith("_O")
    ]


@lru_cache(maxsize=1)
def load_profile_index_by_sku() -> Dict[str, Dict[str, Any]]:
    return {
        str(r.get("item_code") or "").upper(): r
        for r in load_profile_index()
        if r.get("item_code")
    }


PROFILE_INDEX_FAMILIES = {"PROFILE", "BB", "SBN", "V"}
STANDARD_NON_PROFILE_FAMILIES = {
    "EM",
    "FEM",
    "SEM",
    "REM",
    "RSEM",
    "BM",
    "ALEM",
    "ALV",
    "BN",
    "TBN",
    "FBN",
    "RBN",
    "RE",
    "M&G_TOOL",
    "DRILL",
    "HB",
}


def _norm_ar_profile(text: str) -> str:
    s = normalize_digits(text or "").lower().strip()
    return s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه").replace("ى", "ي")


def _extract_profile_v_angle(message: str, item: Optional[RequestedItemSpec]) -> Optional[float]:
    if item and item.angle_deg is not None:
        return float(item.angle_deg)
    norm = _norm_ar_profile(message)
    for pat in (
        r"زاويه\s*(\d{2,3})",
        r"(\d{2,3})\s*(?:درجه|°)",
        r"\bv\s*(\d{2,3})\b",
    ):
        m = re.search(pat, norm, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            if 15.0 <= val <= 160.0:
                return val
    return None


def _build_dual_profile_images(
    sku: str,
    label_ar: str,
    erp_url: Optional[str],
    drawing_path: Optional[str],
) -> List[ImageAttachment]:
    """Attach BOTH dimension drawing (`profile_drawing`) and real ERP photo (`erp_photo`) when available."""
    imgs: List[ImageAttachment] = []
    if drawing_path:
        d_url = drawing_path if drawing_path.startswith("/") else f"/{drawing_path}"
        imgs.append(
            ImageAttachment(
                sku=sku,
                label_ar=f"{label_ar} — صورة الرسم بالمقاسات",
                url=d_url,
                kind="profile_drawing",
                drawing_path=drawing_path,
                erp_image_url=erp_url,
            )
        )
    if erp_url:
        imgs.append(
            ImageAttachment(
                sku=sku,
                label_ar=f"{label_ar} — الصورة الحقيقية" if drawing_path else label_ar,
                url=erp_url,
                kind="erp_photo",
                drawing_path=drawing_path,
                erp_image_url=erp_url,
            )
        )
    return imgs


def _detect_profile_intent_and_group(
    message: str,
    items: Sequence[RequestedItemSpec],
    guarded_out: ReaderOutput,
) -> Tuple[bool, Optional[str], bool]:
    """
    Deterministically detect profile/decorative/V-engraving queries that belong to `data/profile_index.json`.
    Returns `(is_profile_query, target_group, is_broad)`.
    Strictly returns `(False, None, False)` for standard cutting bits (EM/FEM/SEM/REM/BM/ALEM/ALV/BN/TBN)
    and tool-holding turns so they incur ZERO overhead (`active_skill=None`).
    """
    if not load_profile_index():
        return False, None, False
    if guarded_out.intent in (
        "chitchat",
        "company_info",
        "troubleshooting",
        "out_of_catalog",
        "quotation_request",
        "recommendation_confused",
    ):
        return False, None, False
    all_items_profile = bool(items) and all(
        (str(it.family_code or "").upper() in PROFILE_INDEX_FAMILIES)
        for it in items
    )
    any_item_has_dim = any(
        (
            it.ced_mm is not None
            or it.shank_d_mm is not None
            or it.cel_mm is not None
            or it.angle_deg is not None
        )
        for it in items
    )
    if len(items) > 1 and not (all_items_profile and not any_item_has_dim):
        return False, None, False

    item = items[0] if items else None
    fam = (item.family_code or "").upper() if item else ""
    if fam in TOOL_HOLDING_FAMILIES:
        return False, None, False
    # Protect 3D carving (TBN / BN / carving_3d / أويمة / بارز وغائر / 3D) from being hijacked by profile_bits
    # even when "ضلفة باب" appears in the customer message!
    if any(
        str(it.family_code or "").upper() in ("TBN", "BN", "FBN", "RBN")
        or str(it.operation or "").lower() == "carving_3d"
        for it in items
    ):
        return False, None, False
    if item and item.exact_sku and item.exact_sku.upper() not in load_profile_index_by_sku():
        return False, None, False

    norm = _norm_ar_profile(message)
    if any(
        w in norm
        for w in ("اويمه", "اويمة", "بارز وغائر", "بارز وغاءر", "3d", "ثري دي", "ثرى دى", "نحت ثلاثي", "حفر ثلاثي")
    ):
        return False, None, False
    if any(w in norm for w in ("الومنيوم", "المونيوم", "الومنتال", "اليمنتال", "كلادينج")):
        return False, None, False
    if any(w in norm for w in ("كولت", "صامول", "تطويل", "اندميل", "اند ميل", "بول نوز", "بولنوز", "مبرد")):
        return False, None, False

    has_burin = any(k in norm for k in ("ربع دايره", "ربع دائره", "حفر كيرف", "كيرف", "دوران حافه", "1/4", "1-4", "burin"))
    has_sharp = (
        any(k in norm for k in ("ضهر حيه", "ظهر حيه", "كسر سوكه", "سكينه حاده", "sharp knife"))
        or bool(re.search(r"\bbb\b", norm))
    )
    v_angle = _extract_profile_v_angle(message, item)
    has_v = (
        any(k in norm for k in ("حرف v", "بنطه v", "بنط v", "v-bit", "v bit", "v engraving", "كتابه ونقش"))
        or (v_angle is not None and ("v" in norm or fam == "V" or "زاويه" in norm))
    )
    has_cf_specific = any(
        k in norm
        for k in (
            "ضلفه مطبخ",
            "ضلف مطبخ",
            "مطبخ",
            "مطابخ",
            "ضلفه",
            "ضلف",
            "مقوس",
            "كورنيشه",
            "درجتين",
            "حرف s",
            "نصف دايره",
            "نص دايره",
            "مجري نص",
            "بونطه غاطس",
        )
    )
    has_generic_profile = any(
        k in norm for k in ("حلايا", "حليه", "حليات", "تشكيل ابواب", "تشكيل الابواب", "تشكيل", "بروفايل")
    )

    if fam in STANDARD_NON_PROFILE_FAMILIES and not (has_burin or has_sharp or has_v or has_cf_specific or has_generic_profile):
        return False, None, False

    matched_groups = [
        g_name
        for flag, g_name in (
            (has_burin, "1-4Burin"),
            (has_sharp or any(str(it.family_code or "").upper() == "BB" for it in items), "Sharp Knife"),
            (has_v or fam == "V", "V Engraving"),
            (has_cf_specific, "Cutting Forms"),
        )
        if flag
    ]
    target_group: Optional[str] = matched_groups[0] if len(matched_groups) == 1 else None

    is_profile = bool(matched_groups or has_generic_profile or fam in PROFILE_INDEX_FAMILIES or all_items_profile)
    if not is_profile:
        return False, None, False

    has_any_dim = bool(
        any_item_has_dim
        or v_angle is not None
        or re.search(r"(?:كعب|قطر|مقاس)\s*\d+", norm)
    )
    asks_broad_shapes = any(k in norm for k in ("الاشكال", "اشكال", "ابعتلي الاشكال", "تبعتلي الاشكال"))
    # Broad profile request (e.g. "عاوز بنطة حلايا للخشب" or "حلية ضلفة مطبخ أو ضهر حية... الأشكال")
    # -> clarify shape/photo + shank first with profile_bits skill, ZERO cutting-bit dump!
    is_broad = (not has_any_dim) and (
        target_group is None or len(matched_groups) >= 2 or asks_broad_shapes or (len(items) > 1 and all_items_profile)
    )
    return True, (None if is_broad else target_group), is_broad


def normalize_digits(text: str) -> str:
    return text.translate(ARABIC_TO_LATIN_DIGITS)


def _fmt_num(val: Optional[float]) -> str:
    if val is None:
        return ""
    return str(int(val)) if abs(val - round(val)) < 1e-6 else f"{val:g}"


def _material_label_ar(mat_code: str) -> str:
    m = (mat_code or "").upper()
    if m == "HSS":
        return "صلب"
    if m == "C":
        return "كربيد"
    if m in ("CW", "TCT"):
        return "كربيد ملحوم"
    return ""


def _extract_allowed_numbers(
    messages: Sequence[str],
    state: Optional[SessionState] = None,
) -> Tuple[Set[float], str]:
    allowed: Set[float] = set()
    joined_norm = ""
    for msg in messages:
        norm = normalize_digits(msg or "")
        joined_norm += " " + norm
        for tok in NUMBER_TOKEN_RE.findall(norm):
            try:
                val = float(tok)
            except ValueError:
                continue
            allowed.add(round(val, 3))
            if val <= 20.0:
                allowed.add(round(val * 10.0, 3))
            if abs(val - 12.0) < 1e-6:
                allowed.add(12.7)

    if "نص بوصة" in joined_norm or "نصف بوصة" in joined_norm:
        allowed.add(12.7)
    if "ربع بوصة" in joined_norm:
        allowed.add(6.35)
    if "تمن بوصة" in joined_norm or "ثمن بوصة" in joined_norm:
        allowed.add(3.175)

    # Egyptian Arabic spelled-out number words (e.g., "هاخد اتنين من طول 80" -> 2.0)
    word_tokens = re.findall(r"[^\s\.,،؟?!:;\(\)\[\]\-]+", joined_norm)
    for wtok in word_tokens:
        if wtok in ARABIC_NUMBER_WORDS:
            allowed.add(ARABIC_NUMBER_WORDS[wtok])

    if state and state.confirmed_specs:
        cs = state.confirmed_specs
        for fld in (
            "ced_mm",
            "shank_d_mm",
            "cel_mm",
            "oal_mm",
            "flutes",
            "angle_deg",
            "board_thickness_mm",
            "quantity",
        ):
            v = getattr(cs, fld, None)
            if v is not None:
                allowed.add(round(float(v), 3))

    return allowed, joined_norm


EVALUATIVE_QUALITY_WORDS = (
    "كويسة",
    "كويسه",
    "كويس",
    "حلوة",
    "حلوه",
    "شغالة",
    "شغاله",
    "يعيش أطول",
    "يعيش اطول",
    "تعيش أطول",
    "تعيش اطول",
    "أحسن",
    "احسن",
    "أفضل",
    "افضل",
    "ممتازة",
    "ممتازه",
    "رأيك",
    "رايك",
    "تنفع",
)
PURCHASE_OR_REQUEST_BLOCKERS = (
    "عاوز",
    "عايز",
    "محتاج",
    "أعوز",
    "اعوز",
    "بكام",
    "سعر",
    "ابعتلي",
    "ابعت",
    "شوفلي",
    "هات",
    "هاتلي",
    "اطلب",
    "أطلب",
    "رشحلي",
    "ترشحلي",
    "رشح لي",
    "اختارلي",
    "اقترحلي",
)
FINISHING_INTENT_WORDS = ("ونعم", "تنعيم", "تشطيب", "ناعم", "فنش")
EXPLICIT_RECOMMENDATION_PHRASES = (
    "رشحلي",
    "ترشحلي",
    "رشح لي",
    "ترشح لي",
    "شوفلي",
    "شوف لي",
    "الأنسب",
    "الانسب",
    "أنسب",
    "انسب",
    "اختارلي",
    "اقترحلي",
)
COMPARISON_CUES = (
    "الفرق بين",
    "فرق بين",
    "إيه الفرق",
    "ايه الفرق",
    "مقارنة بين",
    "مقارنه بين",
    "أحسن ولا",
    "احسن ولا",
    "أفضل ولا",
    "افضل ولا",
)
MATERIAL_BIT_TYPE_TERMS = (
    "فيديا",
    "فديا",
    "كربيد",
    "صلب",
    "tct",
    "hss",
    "ملحوم",
    "مصمت",
    "سن عدل",
    "حلزوني",
    "حلزونية",
)


def _extract_er_series(text: str) -> Optional[str]:
    """Deterministically extract ER11/ER16/ER20/ER25/ER32 from Arabic or Latin text."""
    norm = normalize_digits(text or "")
    m = ER_SERIES_RE.search(norm)
    if not m:
        return None
    return f"ER{m.group(1)}"


def _detect_tool_holding_family_from_text(text: str) -> Optional[str]:
    norm = normalize_digits(text or "").lower()
    if any(w in norm for w in ("تطويلة", "تطويله", "وصلة تطويلة", "وصله تطويله", "ext_holder", "extension")):
        return "EXT_HOLDER"
    if any(w in norm for w in ("صامولة", "صاموله", "صواميل", "nut")):
        return "NUT"
    if any(w in norm for w in ("مفتاح كولت", "مفتاح صامولة", "مفتاح صاموله", "مفتاح ربط", "spanner")):
        return "SPANNER"
    if "كولت" in norm or "collet" in norm:
        return "COLLET"
    return None


def _detect_all_tool_holding_families(text: str) -> Set[str]:
    """Detect ALL tool-holding families mentioned in a single message (supports mixed collet+nut+spanner)."""
    norm = normalize_digits(text or "").lower()
    fams: Set[str] = set()
    if any(w in norm for w in ("تطويلة", "تطويله", "وصلة تطويلة", "وصله تطويله", "ext_holder", "extension")):
        fams.add("EXT_HOLDER")
    if any(w in norm for w in ("مفتاح كولت", "مفتاح صامولة", "مفتاح صاموله", "مفتاح ربط", "spanner")):
        fams.add("SPANNER")
    # Strip spanner phrase before checking صامولة so "مفتاح صامولة" / "مفتاح ربط للصامولة" doesn't falsely add NUT
    norm_no_spanner = re.sub(r"مفتاح\s+(?:ربط\s+)?(?:لل|لـ?ال|لـ?|ال)?صامول[ةه]", " ", norm)
    if any(w in norm_no_spanner for w in ("صامولة", "صاموله", "صواميل", "nut")):
        fams.add("NUT")
    if any(w in norm for w in ("كولت", "كوليت", "كواليت", "collet")):
        fams.add("COLLET")
    return fams


COLLET_SLASH_SHORTHAND_RE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*/\s*(11|16|20|25|32)(?!\d)"
)
MARBLE_STONE_KEYWORDS = ("رخام", "جرانيت", "جرانيد", "marble", "granite")
DRY_CUTTING_KEYWORDS = (
    "ناشف",
    "على الناشف",
    "علي الناشف",
    "بدون مية",
    "بدون ميه",
    "بدون ماء",
    "من غير مية",
    "من غير ميه",
    "من غير ماء",
    "معندهاش حوض مية",
    "معندهاش حوض ميه",
    "مفيش حوض مية",
    "مفيش حوض ميه",
    "مافيش حوض مية",
    "مافيش مية",
    "مفيش مية",
    "مفيش ميه",
    "بدون تبريد مية",
    "بدون تبريد ميه",
    "dry",
)
CLADDING_BEND_90_CUES = (
    "90",
    "ثني",
    "تني",
    "اتني",
    "أتني",
    "زاوية قايمة",
    "زاويه قايمه",
    "زاوية قائمة",
    "قائمة",
    "قايمة",
    "تفريز كلادينج",
    "ميشقش",
    "ما يشقش",
    "متشقش",
)


def _extract_collet_slash_shorthand(text: str) -> Optional[Tuple[float, str]]:
    """
    Parse Egyptian workshop collet shorthand like 'كولت مقاس 12 /32', 'كولت 6/20', 'كولت 8/25'
    into (bore_mm, 'ER<series>').
    Negative guard: ONLY fires when the message explicitly contains كولت/كوليت/كواليت/صامولة.
    Never fires on cutting-bit notations like V45/15 or ALV90/16.
    """
    norm = normalize_digits(text or "").lower()
    if not any(w in norm for w in ("كولت", "كوليت", "كواليت", "صامولة", "صاموله")):
        return None
    m = COLLET_SLASH_SHORTHAND_RE.search(norm)
    if not m:
        return None
    bore = float(m.group(1))
    er_num = m.group(2)
    if not (0.5 <= bore <= 25.0):
        return None
    return bore, f"ER{er_num}"


def _is_marble_dry_cutting_ask(
    message: str,
    items: Sequence[RequestedItemSpec],
    confirmed: Dict[str, Any],
) -> bool:
    """
    True ONLY when customer asks for marble/granite/stone cutting/drilling AND explicitly states dry operation
    (no water tank / ناشف / بدون مية). Wet marble/granite asks and dry plastic ('بلاستيك ناشف') return False.
    """
    norm = normalize_digits(message or "").lower()
    has_stone_text = any(w in norm for w in MARBLE_STONE_KEYWORDS)
    has_stone_spec = bool(
        str(confirmed.get("workpiece") or "").lower() in STONE_WORKPIECES
        or any(
            str(it.workpiece or "").lower() in STONE_WORKPIECES
            or str(it.family_code or "").upper() == "M&G_TOOL"
            for it in items
        )
    )
    if not (has_stone_text or has_stone_spec):
        return False
    return any(w in norm for w in DRY_CUTTING_KEYWORDS)


def _is_wet_marble_granite_ask(
    message: str,
    items: Sequence[RequestedItemSpec],
    confirmed: Dict[str, Any],
) -> bool:
    """
    True when customer asks for marble/granite/stone cutting/drilling WITHOUT dry-cutting cues.
    Dry asks (ناشف / بدون مية) stay on marble_dry_cutting_guard_fast_path.
    Regular wood/metal drilling returns False.
    """
    if _is_marble_dry_cutting_ask(message, items, confirmed):
        return False
    norm = normalize_digits(message or "").lower()
    has_stone_text = any(w in norm for w in MARBLE_STONE_KEYWORDS)
    has_stone_spec = bool(
        str(confirmed.get("workpiece") or "").lower() in STONE_WORKPIECES
        or any(
            str(it.workpiece or "").lower() in STONE_WORKPIECES
            or str(it.family_code or "").upper() == "M&G_TOOL"
            for it in items
        )
    )
    return has_stone_text or has_stone_spec


COMPOUND_TECHNICAL_QUESTION_CUES = (
    "وبالمناسبة",
    "وبالمناسبه",
    "بالمناسبة",
    "بالمناسبه",
    "ينفع أشتغل بيها",
    "ينفع اشتغل بيها",
    "أشتغل بيها ولا",
    "اشتغل بيها ولا",
    "ولا محتاج بنطة تانية",
    "ولا محتاج بنطه تانيه",
    "ولا لازم بنطة تانية",
    "ولا لازم بنطه تانيه",
    "أويمة 3d",
    "اويمة 3d",
    "اويمه 3d",
    "بارز وغائر",
)


def _has_compound_technical_question(message: str) -> bool:
    """True when a confirmation turn ALSO asks a separate technical/capability question (wa_2363icv T4)."""
    norm = normalize_digits(message or "").lower()
    return any(c in norm for c in COMPOUND_TECHNICAL_QUESTION_CUES)


CNC_MACHINE_SALE_RE = re.compile(
    r"(?:بتبيعو?ا?|عندكم|عندك|موجود|اسعار|أسعار|سعر).*(?:مكن(?:[ةه])?\s*(?:راوتر|cnc)|ماكين[ةه]\s*(?:راوتر|cnc)|راوتر\s*cnc)",
    re.IGNORECASE,
)


def _is_cnc_machine_sale_inquiry(message: str) -> bool:
    """True when customer asks to buy a CNC router machine (out of catalog)."""
    norm = normalize_digits(message or "").lower()
    return bool(CNC_MACHINE_SALE_RE.search(norm))


def _is_cladding_90_bending_ask(
    message: str,
    items: Sequence[RequestedItemSpec],
) -> bool:
    """True when customer asks for cladding 90° bending/grooving (ALV flat-tip T2 bit)."""
    norm = normalize_digits(message or "").lower()
    has_cladding = ("كلادينج" in norm) or ("cladding" in norm) or any(
        str(it.workpiece or "").lower() == "cladding" for it in items
    )
    if not has_cladding:
        return False
    return any(c in norm for c in CLADDING_BEND_90_CUES) or any(
        str(it.family_code or "").upper() == "ALV" for it in items
    )


WORKPIECE_THICKNESS_RE = re.compile(
    r"(?:أكريليك|اكريليك|أكرليك|اكرليك|أكريلك|اكريلك|بلاستيك|بلاستك|كلادينج|ألومنيوم|الومنيوم|المونيوم|mdf|كونتر|كنتر|خشب(?:\s+طبيعي)?)\s*(?:سمك\s*)?(\d+(?:\.\d+)?)\s*(?:مم|ملي|مل|ملم|mm)",
    re.IGNORECASE,
)
SHANK_OR_CHOICE_RE = re.compile(
    r"كعب\s*(\d+(?:\.\d+)?)\s*(?:أو|او|or|/)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
PRICE_OBJECTION_CHEAPER_PHRASES = (
    "مفيش حاجة أرخص",
    "مفيش حاجه ارخص",
    "مفيش حاجة ارخص",
    "مفيش أرخص",
    "مفيش ارخص",
    "أرخص شوية",
    "ارخص شوية",
    "ارخص شويه",
    "أرخص شويه",
    "حاجة أرخص",
    "حاجه ارخص",
    "الصيني أرخص",
    "الصيني ارخص",
    "بنص التمن",
    "بنص السعر",
    "نص التمن",
    "غالي عليا",
    "غالية عليا",
    "غاليه عليا",
    "سعر أقل",
    "سعر اقل",
    "نوع أرخص",
    "نوع ارخص",
)
ACRYLIC_MELTING_QA_WORDS = ("بيسيح", "بتسيح", "سيحان", "تسييح", "يسيح", "تسيح")
BRAND_SHORT_AR: Dict[str, str] = {
    "SHABAN": "شعبان",
    "SH": "شعبان",
    "AD": "أردين",
    "ARDEN": "أردين",
    "TW": "تايد واي",
    "TIDEWAY": "تايد واي",
    "TG": "تايجر",
    "TIGER": "تايجر",
}
TIER_SHORT_AR: Dict[str, str] = {
    "economy": "فئة اقتصادية",
    "standard": "فئة قياسية",
    "premium": "فئة احترافية",
}


def _is_price_objection_asking_cheaper(message: str) -> bool:
    """True when customer objects to price and/or asks for a cheaper option on displayed bits."""
    norm = normalize_digits(message or "").lower()
    return any(p in norm for p in PRICE_OBJECTION_CHEAPER_PHRASES)


def _is_acrylic_melting_qa(message: str) -> bool:
    """
    True ONLY for non-emergency acrylic/plastic melting troubleshooting questions (بيسيح/سيحان/تسييح).
    STRICTLY NEVER matches safety emergencies (حرق/دخان/شرار/نار) — those stay on safety_stop_immediate_fast_path.
    """
    if _is_pre_reader_safety_emergency(message):
        return False
    norm = normalize_digits(message or "").lower()
    # Ignore pure preventive buying requests like "عايز بنطة عشان ميسيحش" when no melting symptom is asked
    if any(p in norm for p in ("ميسيحش", "ما يسيحش", "مايسيحش", "ميتسيحش", "من غير سيحان")):
        return False
    return any(w in norm for w in ACRYLIC_MELTING_QA_WORDS)


def _extract_collet_bore_from_text(text: str) -> Optional[float]:
    """Extract explicit bore size right next to 'كولت' (e.g., 'كولت 6 ملي', 'كولت ER20 مقاس 6')."""
    norm = normalize_digits(text or "").lower()
    m = re.search(
        r"(?:كولت|collet)\s*(?:(?:er|إي\s*آر|اي\s*ار)[\s\-_]*\d+\s*)?(?:مقاس\s*)?(\d+(?:\.\d+)?)\s*(?:ملي|مم|مل|ملم|mm)?",
        norm,
        re.IGNORECASE,
    )
    if m:
        val = float(m.group(1))
        if val not in (11.0, 16.0, 20.0, 25.0, 32.0) or re.search(r"(?:ملي|مم|مل|ملم|mm)", m.group(0)):
            return val
    return None


def _is_pure_collet_technical_qa(message: str, guarded_out: ReaderOutput) -> bool:
    """
    True when customer asks a conceptual or metric/inch safety question about collets/holders
    (e.g. 'إيه الفرق بين الكولت العادي والكولت الدقة 0.008؟' or 'عندي بنطة كعب 6 مم ينفع أركبها على كولت 6.35؟')
    WITHOUT asking to buy or requesting prices.
    """
    norm = normalize_digits(message or "").lower()
    if not any(w in norm for w in TOOL_HOLDING_MENTION_WORDS) and "collet" not in norm:
        return False
    if guarded_out.quantity is not None or guarded_out.wants_price or guarded_out.wants_images:
        return False
    if any(it.quantity is not None and it.quantity > 0 for it in guarded_out.items):
        return False
    if any(
        b in norm
        for b in (
            "عاوز",
            "عايز",
            "محتاج",
            "بكام",
            "سعر",
            "سعرها",
            "سعره",
            "عندكم",
            "عندك",
            "هات",
            "هاخد",
            "زودلي",
            "زود",
            "ضيف",
            "أضف",
            "اضف",
            "ابعتلي",
        )
    ) or bool(re.search(r"عايز\s+\d+", norm)):
        return False
    # Case A: 0.008 vs standard collet conceptual comparison
    if any(t in norm for t in COLLET_QA_TRIGGERS) and (
        any(c in norm for c in COMPARISON_CUES) or "فرق" in norm or "ميزة" in norm or "مميزات" in norm or "ليه" in norm
    ):
        return True
    # Case B: Metric vs inch or collet compatibility safety question ("ينفع أركبها على كولت 6.35؟")
    if any(v in norm for v in COLLET_COMPAT_SAFETY_VERBS):
        return True
    return False


def _build_tool_holding_variant_note(c: CandidateItem) -> Optional[str]:
    """Concise Arabic variant note for COLLET / NUT / EXT_HOLDER / SPANNER."""
    name = (c.item_name or "").upper()
    notes: List[str] = []
    if c.family_code == "NUT":
        if "-HN" in name:
            notes.append("سداسية HN")
        elif "-SN" in name:
            notes.append("دائرية SN")
    if "0.008" in name or c.precision_or_nut == 0.008:
        notes.append("دقة 0.008 مم")
    if c.family_code == "EXT_HOLDER":
        m_len = re.search(r"-(100|150)(?:-|$)", name)
        if m_len:
            notes.append(f"طول {m_len.group(1)} مم")
        elif c.oal_mm:
            notes.append(f"طول {_fmt_num(c.oal_mm)} مم")
    return "، ".join(notes) if notes else None


def _is_explicit_recommendation_ask(message: str) -> bool:
    norm = normalize_digits(message or "").lower()
    return any(p in norm for p in EXPLICIT_RECOMMENDATION_PHRASES)


def _is_pure_material_comparison(
    message: str,
    guarded_out: ReaderOutput,
    already_confirmed: Dict[str, Any],
) -> bool:
    """
    True when customer asks a conceptual material / bit-type comparison (e.g.,
    'إيه الفرق بين بنطة الفيديا والبنطة الكربيد المصمت في تقطيع الـ MDF؟')
    with NO explicit dimensions, NO quantity, and NO price lookup.
    """
    norm = normalize_digits(message or "").lower()
    if not any(c in norm for c in COMPARISON_CUES):
        return False
    matched_terms = [t for t in MATERIAL_BIT_TYPE_TERMS if t in norm]
    if len(matched_terms) < 2:
        return False
    if guarded_out.quantity is not None or guarded_out.wants_price or guarded_out.wants_images:
        return False
    dim_fields = ("ced_mm", "shank_d_mm", "cel_mm", "board_thickness_mm", "oal_mm")
    if any(already_confirmed.get(f) is not None for f in dim_fields):
        return False
    for it in guarded_out.items:
        if any(getattr(it, f, None) is not None for f in dim_fields):
            return False
    return True


FOLLOWUP_QUESTION_OR_OBJECTION_WORDS = (
    "ليه",
    "ليش",
    "غالي",
    "غالية",
    "غاليه",
    "أرخص",
    "ارخص",
    "كويسة",
    "كويسه",
    "كويس",
    "حلوة",
    "حلوه",
    "شغالة",
    "شغاله",
    "تنفع",
    "الفرق",
    "فرق",
    "أحسن",
    "احسن",
    "أفضل",
    "افضل",
    "يعيش",
    "تعيش",
    "رأيك",
    "رايك",
    "تستاهل",
    "تستحق",
)


def _is_followup_question_or_objection(message: str) -> bool:
    """True when customer asks a natural why/value/quality question or price objection."""
    norm = normalize_digits(message or "").lower()
    return any(w in norm for w in FOLLOWUP_QUESTION_OR_OBJECTION_WORDS)


def _is_pure_evaluative_quality_question(message: str, guarded_out: ReaderOutput) -> bool:
    """
    True ONLY for pure evaluative/quality questions about a bit or material
    (e.g., 'البنط الصلب دي كويسة', 'هل البنط الصلب كويسة') with NO purchase/request intent,
    NO quantity/price/image ask, and NO explicit new numeric dimensions.
    """
    norm = normalize_digits(message or "").lower()
    if not any(w in norm for w in EVALUATIVE_QUALITY_WORDS):
        return False
    # STRICT NON-CONFLICT GUARD: never intercept purchase/request/pricing asks!
    if any(b in norm for b in PURCHASE_OR_REQUEST_BLOCKERS):
        return False
    if (
        guarded_out.quantity is not None
        or guarded_out.wants_price
        or guarded_out.wants_images
        or guarded_out.wants_list
    ):
        return False
    has_explicit_dim = any(
        any(
            it.field_sources.get(f) == "explicit" and getattr(it, f, None) is not None
            for f in ("ced_mm", "shank_d_mm", "cel_mm", "oal_mm", "board_thickness_mm")
        )
        for it in guarded_out.items
    )
    return not has_explicit_dim


def _select_once_per_session_fact(
    message: str,
    guarded_out: ReaderOutput,
    state: SessionState,
) -> Optional[str]:
    """
    Allow at most 1 short 1-sentence fact per turn, shown at most ONCE per session,
    ONLY when explicitly triggered by customer question or depth >= 12 mm.
    Never fires a deep-cut warning before depth is mentioned; never repeats the same fact.
    """
    norm = normalize_digits(message or "").lower()
    already = set(state.shown_facts)

    # 1. Deep-cut step-down warning ONLY when depth >= 12 mm is actually known
    known_depth: Optional[float] = None
    for it in guarded_out.items:
        d = it.board_thickness_mm if it.board_thickness_mm is not None else it.cel_mm
        if d is not None:
            known_depth = float(d)
            break
    if known_depth is None and state.confirmed_specs:
        d = state.confirmed_specs.board_thickness_mm if state.confirmed_specs.board_thickness_mm is not None else state.confirmed_specs.cel_mm
        if d is not None:
            known_depth = float(d)

    candidates: List[Tuple[str, str]] = []
    active_fams = {str(it.family_code or "").upper() for it in guarded_out.items if it.family_code}
    if "M&G_TOOL" in active_fams or (
        any(str(it.workpiece or "").lower() in STONE_WORKPIECES for it in guarded_out.items)
        and not _is_marble_dry_cutting_ask(message, guarded_out.items, {})
    ):
        candidates.append(
            (
                "marble_wet_cooling_mandatory",
                "تنبيه مهم: بنط الرخام والجرانيت الألمظ لازم تشتغل بتبريد مية مستمر 100% طول الشغل عشان الحرارة متحرقش الألماظ وتبوظ البنطة.",
            )
        )
    if _is_cladding_90_bending_ask(message, guarded_out.items):
        candidates.append(
            (
                "cladding_90_t2_flat_tip",
                "الطرف مسطح 2 مم (T2) مخصوص لثني الكلادينج عشان طبقة الألومنيوم متشقش.",
            )
        )
    if known_depth is not None and known_depth >= 12.0:
        candidates.append(
            (
                "deep_cut_stepdown",
                "في الأعماق من 12 مم فأكثر انزل على مراحل خفيفة (1–3 مم في المشوار) عشان البنطة ما تسخنش ولا تتكسر.",
            )
        )
    if any(w in norm for w in ("ميحرقش", "ما يحرقش", "مايحرقش", "ميتحرقش", "سيحان", "بتسيح", "بيسيح", "من غير حرق")):
        candidates.append(
            (
                "plastic_1f_tip",
                "للبلاستيك الناشف والأكريليك الأنسب بنطة سن واحد مع سرعة دوران أقل ومشي منتظم عشان تمنع السيحان.",
            )
        )
    if any(w in norm for w in ("كولت", "0.008", "er16", "er20", "er25", "er32")):
        candidates.append(
            (
                "collet_metric_inch",
                "مقاس الكولت لازم يطابق الكعب بالظبط (المتري مش بديل للبوصة) ومع الكربيد يفضل كولت دقة 0.008 مم.",
            )
        )
    active_fams = {str(it.family_code or "").upper() for it in guarded_out.items if it.family_code}
    if active_fams & {"PROFILE", "BB"}:
        candidates.append(
            (
                "profile_no_ext",
                "للحلايا ابعتلنا صورة الشكل المطلوب مع سمك اللوح ومقاس الكولت (وممنوع تركيب الحلايا العريضة على تطويلة سبندل).",
            )
        )

    for fact_id, fact_text in candidates:
        if fact_id not in already:
            state.shown_facts.append(fact_id)
            return fact_text
    return None


def _is_explicit_comparison_question(message: str) -> bool:
    """True when customer asks to compare or explain differences between displayed options."""
    norm = normalize_digits(message or "").lower()
    return any(
        cue in norm
        for cue in (
            "ايه الفرق",
            "إيه الفرق",
            "الفرق بينهم",
            "الفرق بين",
            "الفرق ايه",
            "الفرق إيه",
            "فرق بينهم",
            "فرق بين",
            "أنهي أحسن",
            "انهي احسن",
            "أنهي أفضل",
            "انهي افضل",
            "أنهي واحد أحسن",
            "انهي واحد احسن",
            "انهي واحدة احسن",
            "أنهي واحدة أحسن",
            "مقارنة بين",
            "مقارنه بين",
        )
    )


BEFORE_QUOTATION_PHRASES = (
    "قبل عرض السعر",
    "قبل عرض سعر",
    "قبل الفاتورة",
    "قبل الفاتوره",
)


def _strip_before_quotation_phrases(norm_text: str) -> str:
    cleaned = norm_text
    for phrase in BEFORE_QUOTATION_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    return cleaned


def _is_product_availability_or_price_question(
    message: str,
    guarded_out: ReaderOutput,
    state: SessionState,
) -> bool:
    """True when the customer is asking about product availability/price rather than creating a quotation."""
    if _has_new_customer_info(guarded_out.customer_info, state.customer_info):
        return False
    norm = normalize_digits(message or "").lower()
    cleaned_norm = _strip_before_quotation_phrases(norm)
    if any(
        kw in cleaned_norm
        for kw in ("عرض سعر", "عرض السعر", "فاتورة", "فاتوره", "سجل الاوردر", "سجل الأوردر", "أأكد", "اكد")
    ):
        return False
    asks_avail_or_price = (
        any(kw in norm for kw in ("عندك", "عندكم", "موجود", "متاح", "بكام", "سعر", "أسعار", "اسعار"))
        or bool(guarded_out.wants_price)
        or bool(guarded_out.is_existence_check)
    )
    return asks_avail_or_price


def _is_explicit_quotation_or_additive_order(
    message: str,
    guarded_out: ReaderOutput,
    state: SessionState,
) -> bool:
    """True when the customer explicitly requests a quotation/invoice or adds to cart with order/customer info."""
    norm = normalize_digits(message or "").lower()
    cleaned_norm = _strip_before_quotation_phrases(norm)
    has_quote_kw = any(
        kw in cleaned_norm
        for kw in ("عرض سعر", "عرض السعر", "فاتورة", "فاتوره", "سجل الاوردر", "سجل الأوردر")
    )
    if has_quote_kw:
        return True
    has_new_cust = _has_new_customer_info(guarded_out.customer_info, state.customer_info)
    if has_new_cust and (
        bool(state.quotation_cart)
        or bool(state.displayed_products)
        or state.last_resolved_product is not None
    ):
        return True
    return False


SELECTION_CONFIRM_VERBS = (
    "هاخد",
    "هات",
    "عايز",
    "عاوز",
    "محتاج",
    "اختار",
    "أختار",
    "ضيف",
    "أضف",
    "اضف",
    "زود",
    "اعمللي",
    "ابعتلي عرض",
)


def _has_selection_verb(message: str) -> bool:
    norm = normalize_digits(message or "").lower()
    return any(v in norm for v in SELECTION_CONFIRM_VERBS)


ADDITIVE_CART_CUES = (
    "ضيف",
    "أضف",
    "اضف",
    "زود",
    "كمان",
    "معاهم",
    "عليهم",
    "على ال",
    "على الفاتور",
    "على عرض",
)


def _has_additive_cart_cue(message: str) -> bool:
    norm = normalize_digits(message or "").lower()
    return any(c in norm for c in ADDITIVE_CART_CUES)


def _has_new_addon_items_vs_displayed(
    message: str,
    guarded_out: ReaderOutput,
    state: SessionState,
) -> bool:
    """
    True when displayed_products exist AND the customer turn confirms/references a displayed item
    while introducing a new addon item/family (e.g., confirming a cutting bit AND adding a
    collet/nut/ER20/ER25 in the same turn).
    NEVER fires on a topic switch or a standalone availability/price query ("عندكم مفتاح ربط ER25؟ وبكام؟").
    """
    if not state.displayed_products or guarded_out.topic_switch:
        return False
    if _is_product_availability_or_price_question(message, guarded_out, state) and not (
        guarded_out.referenced_displayed_positions
        or guarded_out.referenced_attributes
        or guarded_out.quantity
        or _has_selection_verb(message)
    ):
        return False
    disp_fams = {str(p.family_code or "").upper() for p in state.displayed_products if p.family_code}
    disp_has_th = bool(disp_fams & TOOL_HOLDING_FAMILIES)
    norm = normalize_digits(message or "").lower()
    mentions_th = (
        any(w in norm for w in ("كولت", "صامولة", "صاموله", "صواميل", "تطويلة", "تطويله", "مفتاح كولت", "مفتاح صامولة", "مفتاح صاموله"))
        or (_extract_er_series(message) is not None)
    )
    if (not disp_has_th) and mentions_th:
        return True
    item_fams = {str(it.family_code or "").upper() for it in guarded_out.items if it.family_code}
    if (not disp_has_th) and bool(item_fams & TOOL_HOLDING_FAMILIES):
        return True
    # Also detect 2+ distinct incompatible families introduced in the same turn
    if len(guarded_out.items) >= 2:
        for it in guarded_out.items:
            f = str(it.family_code or "").upper()
            if not f:
                continue
            if f in TOOL_HOLDING_FAMILIES and not disp_has_th:
                return True
            if disp_fams and f not in disp_fams and not any(
                f in FAMILY_COMPATIBILITY.get(df, {df}) for df in disp_fams
            ):
                return True
    return False


def _enrich_displayed_summary_for_qa(products: Sequence[DisplayedProduct]) -> List[Dict[str, Any]]:
    """Build rich, factual per-SKU summaries (including alloy/tier/source) for Writer comparison Q&A."""
    cat_by_sku = load_catalog_by_sku()
    rows: List[Dict[str, Any]] = []
    for p in products:
        cat = cat_by_sku.get(str(p.sku or "").strip().upper()) or {}
        src_type = str(cat.get("source_type") or "").strip().lower()
        src_ar = "تصنيع الرواد" if src_type == "manufactured" else ("مستوردة" if src_type == "purchased" else None)
        entry: Dict[str, Any] = {
            "position": p.position,
            "family": p.family_name_ar,
            "material": p.material_code,
            "tool_material_ar": cat.get("tool_material_ar"),
            "alloy_brand": cat.get("alloy_brand"),
            "source_type_ar": src_ar,
            "price_tier": cat.get("price_tier"),
            "price_tier_ar": cat.get("price_tier_ar"),
            "ced_mm": p.specs.get("ced_mm"),
            "shank_d_mm": p.specs.get("shank_d_mm"),
            "cel_mm": p.specs.get("cel_mm"),
            "oal_mm": p.specs.get("oal_mm") or cat.get("oal_mm"),
            "flutes": p.specs.get("flutes") or cat.get("flutes"),
            "milling_direction": cat.get("milling_direction"),
            "er_series": p.specs.get("er_series") or cat.get("er_series"),
            "price_egp": p.price_egp,
            "available_qty": p.available_qty,
        }
        rows.append({k: v for k, v in entry.items() if v is not None})
    return rows


@dataclass
class FastPathPrecedence:
    """Centralized fast-path eligibility guard evaluated once per turn before any fast-path fires."""

    allow_quotation_collect: bool
    allow_chitchat_greeting: bool
    allow_displayed_ref_fast_path: bool
    allow_browse_escape: bool
    is_comparison_question: bool
    has_new_addon_items: bool
    is_explicit_workshop_service: bool
    workshop_service_topics: List[str]
    is_decorative_profile_browse: bool
    is_product_availability_or_price_question: bool


def _compute_fast_path_precedence(
    message: str,
    guarded_out: ReaderOutput,
    state: SessionState,
) -> FastPathPrecedence:
    """Evaluate ONE centralized precedence guard before any fast-path can fire."""
    ws_topics = _detect_workshop_service_topics(message, guarded_out)
    is_explicit_ws = any(
        t in ("resharpening", "bit_shortening", "custom_manufacturing", "catalog_pdf")
        for t in ws_topics
    )
    is_comp = _is_explicit_comparison_question(message)
    has_addons = _has_new_addon_items_vs_displayed(message, guarded_out, state)
    is_prof_q, _, prof_is_broad = _detect_profile_intent_and_group(
        message, guarded_out.items, guarded_out
    )
    is_deco_browse = bool(is_prof_q and prof_is_broad)
    is_avail_or_price = _is_product_availability_or_price_question(message, guarded_out, state)

    # Unresolved new items block quotation_collect_customer_info unless customer is submitting info/confirming draft
    has_new_cust = _has_new_customer_info(guarded_out.customer_info, state.customer_info)
    cart_fams = {
        str((load_catalog_by_sku().get(c.sku.upper()) or {}).get("family_code") or "").upper()
        for c in state.quotation_cart
    }
    resolved_fam = (
        str(state.last_resolved_product.family_code or "").upper()
        if state.last_resolved_product
        else ""
    )
    disp_fams = {
        str(p.family_code or "").upper()
        for p in state.displayed_products
        if p.family_code
    }
    known_fams = cart_fams | disp_fams | ({resolved_fam} if resolved_fam else set())
    has_unresolved_new_items = (
        not has_new_cust
        and not state.pending_quotation_confirmation
        and (
            has_addons
            or any(
                str(it.family_code or "").upper() not in known_fams
                for it in guarded_out.items
                if it.family_code
            )
        )
    )

    distinct_req_fams = {
        str(it.family_code or "").upper()
        for it in guarded_out.items
        if it.family_code
    }
    is_multi_family_request = len(distinct_req_fams) >= 2

    return FastPathPrecedence(
        allow_quotation_collect=(not is_avail_or_price) and (not has_unresolved_new_items),
        allow_chitchat_greeting=(not is_explicit_ws) and (not bool(ws_topics)),
        allow_displayed_ref_fast_path=(not is_comp) and (not has_addons) and (not is_multi_family_request),
        allow_browse_escape=(not is_deco_browse),
        is_comparison_question=is_comp,
        has_new_addon_items=has_addons,
        is_explicit_workshop_service=is_explicit_ws,
        workshop_service_topics=ws_topics,
        is_decorative_profile_browse=is_deco_browse,
        is_product_availability_or_price_question=is_avail_or_price,
    )


def _is_incompatible_family_or_op_switch(
    item: RequestedItemSpec,
    prior: Optional[RequestedItemSpec],
) -> bool:
    """True when current turn explicitly switches to an incompatible family_code or operation."""
    if prior is None:
        return False
    prev_fam = (prior.family_code or "").upper()
    new_fam = (item.family_code or "").upper()
    if prev_fam and new_fam and new_fam != prev_fam:
        compat = FAMILY_COMPATIBILITY.get(prev_fam, {prev_fam})
        if new_fam not in compat:
            return True
    prev_op = (prior.operation or "").lower()
    new_op = (item.operation or "").lower()
    if prev_op and new_op and new_op != prev_op:
        compat_ops = {
            "cutting": {"cutting", "roughing"},
            "roughing": {"roughing", "cutting", "carving_3d"},
            "carving_3d": {"carving_3d", "roughing", "v_carving"},
            "v_carving": {"v_carving", "carving_3d"},
            "profiling": {"profiling"},
            "drilling": {"drilling"},
            "collet_accessory": {"collet_accessory"},
        }
        if new_op not in compat_ops.get(prev_op, {prev_op}):
            return True
    return False


def apply_number_and_unit_guard(
    reader_out: ReaderOutput,
    customer_messages: Sequence[str],
    state: Optional[SessionState] = None,
) -> Tuple[ReaderOutput, List[Dict[str, Any]], List[str]]:
    """
    Deterministic Stage-2 Number & Unit Guard.
    - Strips any numeric value not grounded in customer messages or SessionState.
    - Normalizes cm -> mm OAL if <= 15.
    - Preserves provenance (inferred NEVER overwrites explicit).
    """
    allowed_nums, _ = _extract_allowed_numbers(customer_messages, state=state)
    stripped: List[Dict[str, Any]] = []
    normalized: List[str] = []
    guarded = reader_out.model_copy(deep=True)

    if guarded.quantity is not None:
        if round(float(guarded.quantity), 3) not in allowed_nums:
            stripped.append({"scope": "top_level", "field": "quantity", "value": guarded.quantity})
            guarded.quantity = None

    numeric_fields = (
        "ced_mm",
        "shank_d_mm",
        "cel_mm",
        "oal_mm",
        "flutes",
        "angle_deg",
        "board_thickness_mm",
        "quantity",
    )

    ambiguous_vals: Set[float] = set()
    for amb in guarded.ambiguous_numbers:
        for v in amb.values:
            ambiguous_vals.add(round(float(v), 3))
            if v <= 20:
                ambiguous_vals.add(round(float(v) * 10.0, 3))

    for idx, item in enumerate(guarded.items):
        if item.oal_mm is not None and 0 < item.oal_mm <= 15.0:
            old = item.oal_mm
            item.oal_mm = round(old * 10.0, 2)
            normalized.append(f"item[{idx}].oal_mm: {old} cm -> {item.oal_mm} mm")

        for fld in numeric_fields:
            val = getattr(item, fld, None)
            if val is None:
                continue
            src = item.field_sources.get(fld, "explicit")
            if (
                fld == "flutes"
                and val == 1
                and src == "inferred"
                and item.workpiece in ALUMINUM_ACRYLIC_WORKPIECES
            ):
                continue
            if (
                fld in ("oal_mm", "cel_mm")
                and round(float(val), 3) in ambiguous_vals
                and guarded.ambiguous_numbers
            ):
                stripped.append(
                    {"scope": f"item[{idx}]", "field": fld, "value": val, "reason": "ambiguous_number"}
                )
                setattr(item, fld, None)
                item.field_sources.pop(fld, None)
                continue
            if round(float(val), 3) not in allowed_nums:
                stripped.append(
                    {"scope": f"item[{idx}]", "field": fld, "value": val, "reason": "not_in_customer_text"}
                )
                setattr(item, fld, None)
                item.field_sources.pop(fld, None)

        if item.quantity is None and guarded.quantity is not None and len(guarded.items) == 1:
            item.set_with_provenance("quantity", guarded.quantity, "explicit")

        # Precedence #2: Incompatible family/operation context isolation (strip inherited non-explicit slots)
        if state and state.confirmed_specs and _is_incompatible_family_or_op_switch(item, state.confirmed_specs):
            for stale_fld in (
                "ced_mm",
                "shank_d_mm",
                "cel_mm",
                "oal_mm",
                "board_thickness_mm",
                "workpiece",
                "tool_material",
                "flutes",
                "milling_direction",
                "brand_or_alloy",
                "exact_sku",
            ):
                if getattr(item, stale_fld, None) is not None and item.field_sources.get(stale_fld) != "explicit":
                    setattr(item, stale_fld, None)
                    item.field_sources.pop(stale_fld, None)
            continue

        # Merge prior confirmed specs without letting inferred overwrite explicit
        if state and state.confirmed_specs and not guarded.topic_switch:
            cs = state.confirmed_specs
            item_fam_u = str(item.family_code or "").upper()
            for fld in (
                "family_code",
                "tool_material",
                "workpiece",
                "operation",
                "face_finish",
                "ced_mm",
                "shank_d_mm",
                "cel_mm",
                "oal_mm",
                "flutes",
                "milling_direction",
                "brand_or_alloy",
                "er_series",
                "board_thickness_mm",
            ):
                if fld == "er_series" and item_fam_u not in TOOL_HOLDING_FAMILIES:
                    continue
                cur_val = getattr(item, fld, None)
                cur_src = item.field_sources.get(fld)
                prev_val = getattr(cs, fld, None)
                prev_src = cs.field_sources.get(fld, "context")
                if prev_val is not None:
                    if cur_val is None:
                        item.set_with_provenance(fld, prev_val, "context")
                    elif cur_src == "inferred" and prev_src == "explicit":
                        setattr(item, fld, prev_val)
                        item.field_sources[fld] = "context"

    # Deterministic ER series extraction & tool-holding bore normalization (runs even if guarded.items is empty)
    latest_msg = customer_messages[-1] if customer_messages else ""
    norm_latest_low = normalize_digits(latest_msg).lower()
    mentions_cutting_bit = any(
        w in norm_latest_low for w in ("بنطة", "بنطه", "بنط", "اند ميل", "اندميل", "بول نوز", "حرف v", "حلية", "حليه")
    )
    mentions_cutting_bit_or_ref = (
        mentions_cutting_bit
        or bool(guarded.referenced_displayed_positions)
        or bool(guarded.referenced_attributes)
    )
    det_er = _extract_er_series(latest_msg)
    collet_slash = _extract_collet_slash_shorthand(latest_msg)
    if collet_slash is not None:
        slash_bore, slash_er = collet_slash
        if det_er is None:
            det_er = slash_er
        # Clear spurious ambiguity like "ER12 vs ER32" created by "<bore> /<ER>" shorthand
        if guarded.ambiguous_numbers:
            guarded.ambiguous_numbers = []
    det_th_fams = _detect_all_tool_holding_families(latest_msg)
    det_th_fam = _detect_tool_holding_family_from_text(latest_msg)
    cat_by_sku = load_catalog_by_sku()

    if not guarded.items and collet_slash is not None:
        slash_bore, slash_er = collet_slash
        slash_fam = det_th_fam or "COLLET"
        fs_s: Dict[str, str] = {"family_code": "explicit", "er_series": "explicit"}
        if slash_fam == "COLLET":
            fs_s["shank_d_mm"] = "explicit"
        guarded.items.append(
            RequestedItemSpec(
                family_code=slash_fam,
                er_series=slash_er,
                shank_d_mm=slash_bore if slash_fam == "COLLET" else None,
                field_sources=fs_s,  # type: ignore[arg-type]
            )
        )
    elif not guarded.items and (det_er or det_th_fam) and guarded.intent in ("direct_product", "recommendation_incomplete", "company_info"):
        if len(det_th_fams) >= 2:
            for th_f in ("COLLET", "NUT", "SPANNER", "EXT_HOLDER"):
                if th_f in det_th_fams:
                    bore = _extract_collet_bore_from_text(latest_msg) if th_f == "COLLET" else None
                    fs: Dict[str, str] = {"family_code": "explicit"}
                    if det_er:
                        fs["er_series"] = "explicit"
                    if bore is not None:
                        fs["shank_d_mm"] = "explicit"
                    guarded.items.append(
                        RequestedItemSpec(
                            family_code=th_f,
                            er_series=det_er,
                            shank_d_mm=bore,
                            field_sources=fs,  # type: ignore[arg-type]
                        )
                    )
        else:
            guarded.items.append(
                RequestedItemSpec(
                    family_code=det_th_fam,
                    er_series=det_er,
                    field_sources={k: "explicit" for k, v in (("family_code", det_th_fam), ("er_series", det_er)) if v},
                )
            )

    for item in guarded.items:
        # Clean non-catalog fake exact_sku (e.g. Reader emitting exact_sku="ER25" on a collet)
        if item.exact_sku:
            sku_u = item.exact_sku.strip().upper()
            if sku_u not in cat_by_sku:
                er_from_sku = _extract_er_series(sku_u)
                if er_from_sku and not item.er_series:
                    item.set_with_provenance("er_series", er_from_sku, "explicit")
                if er_from_sku or sku_u in ("ER11", "ER16", "ER20", "ER25", "ER32"):
                    item.exact_sku = None
                    item.field_sources.pop("exact_sku", None)
        # Clean ER series leaked into brand_or_alloy (e.g. brand_or_alloy="ER20" on a nut)
        if item.brand_or_alloy:
            er_from_brand = _extract_er_series(item.brand_or_alloy)
            if er_from_brand and re.fullmatch(r"(?:er[\s\-_]*)?\d+", item.brand_or_alloy.strip(), re.IGNORECASE):
                if not item.er_series:
                    item.set_with_provenance("er_series", er_from_brand, "explicit")
                item.brand_or_alloy = None
                item.field_sources.pop("brand_or_alloy", None)

        fam_u_pre = str(item.family_code or "").upper()
        is_cutting_bit_item = bool(
            (fam_u_pre and fam_u_pre not in TOOL_HOLDING_FAMILIES)
            and (item.cel_mm is not None or item.board_thickness_mm is not None or item.workpiece is not None)
        )
        # Only attach ER series to tool-holding or untyped items (NEVER leak ER onto cutting bits!)
        if det_er and not item.er_series and (not fam_u_pre or fam_u_pre in TOOL_HOLDING_FAMILIES):
            item.set_with_provenance("er_series", det_er, "explicit")
        if det_th_fam and not is_cutting_bit_item:
            if not item.family_code:
                item.set_with_provenance("family_code", det_th_fam, "explicit")
            elif (
                len(det_th_fams) == 1
                and det_th_fam in ("NUT", "EXT_HOLDER", "SPANNER")
                and not mentions_cutting_bit_or_ref
            ):
                # Deterministic override ONLY when a single non-collet tool-holding family is requested
                # (NEVER overwrite COLLET items in a mixed collet+nut turn!)
                item.family_code = det_th_fam
                item.field_sources["family_code"] = "explicit"

        # Also inherit prior er_series from SessionState when staying in tool-holding families
        if (
            not item.er_series
            and state
            and state.confirmed_specs
            and state.confirmed_specs.er_series
            and not guarded.topic_switch
            and str(item.family_code or "").upper() in TOOL_HOLDING_FAMILIES
        ):
            item.set_with_provenance("er_series", state.confirmed_specs.er_series, "context")
        fam_u = str(item.family_code or "").upper()
        # Prevent ER number (e.g. 20 from ER20) from leaking into ced_mm/shank_d_mm on tool-holding items
        if item.er_series and fam_u in ("COLLET", "NUT", "SPANNER", "EXT_HOLDER"):
            er_num = float(item.er_series.replace("ER", ""))
            stripped_er_msg = ER_SERIES_RE.sub(" ", normalize_digits(latest_msg))
            other_nums = {round(float(x), 3) for x in NUMBER_TOKEN_RE.findall(stripped_er_msg)}
            if item.ced_mm is not None and abs(float(item.ced_mm) - er_num) < 0.05 and round(er_num, 3) not in other_nums:
                item.ced_mm = None
                item.field_sources.pop("ced_mm", None)
            if item.shank_d_mm is not None and abs(float(item.shank_d_mm) - er_num) < 0.05 and round(er_num, 3) not in other_nums:
                item.shank_d_mm = None
                item.field_sources.pop("shank_d_mm", None)
        # Catalog stores COLLET bore size in shank_d_mm (ced_mm is None)
        if fam_u == "COLLET" and item.shank_d_mm is None and item.ced_mm is not None:
            item.shank_d_mm = item.ced_mm
            item.field_sources["shank_d_mm"] = item.field_sources.pop("ced_mm", "explicit")
            item.ced_mm = None
        if collet_slash is not None and (fam_u in ("COLLET", "NUT") or not fam_u):
            slash_bore, slash_er = collet_slash
            target_f = fam_u or det_th_fam or "COLLET"
            item.family_code = target_f
            item.field_sources["family_code"] = "explicit"
            item.er_series = slash_er
            item.field_sources["er_series"] = "explicit"
            if target_f == "COLLET":
                item.shank_d_mm = slash_bore
                item.field_sources["shank_d_mm"] = "explicit"
                item.ced_mm = None
                item.field_sources.pop("ced_mm", None)

    # Mixed COLLET + NUT integrity guard: when customer explicitly mentions BOTH كولت and صامولة
    # in the same turn, guarantee BOTH a COLLET item (with bore) AND a NUT item (bore-free) survive!
    if "COLLET" in det_th_fams and "NUT" in det_th_fams:
        has_collet = any(str(it.family_code or "").upper() == "COLLET" for it in guarded.items)
        if not has_collet:
            # Re-tag a bore-bearing non-cutting NUT item back to COLLET
            for it in guarded.items:
                fam_u = str(it.family_code or "").upper()
                has_bore = (it.ced_mm is not None or it.shank_d_mm is not None)
                is_cut = (it.cel_mm is not None or it.board_thickness_mm is not None or it.workpiece is not None)
                if fam_u == "NUT" and has_bore and not is_cut:
                    it.family_code = "COLLET"
                    it.field_sources["family_code"] = "explicit"
                    if it.shank_d_mm is None and it.ced_mm is not None:
                        it.shank_d_mm = it.ced_mm
                        it.field_sources["shank_d_mm"] = it.field_sources.pop("ced_mm", "explicit")
                        it.ced_mm = None
                    has_collet = True
                    break
        if not has_collet:
            bore = _extract_collet_bore_from_text(latest_msg)
            fs_c: Dict[str, str] = {"family_code": "explicit"}
            if det_er:
                fs_c["er_series"] = "explicit"
            if bore is not None:
                fs_c["shank_d_mm"] = "explicit"
            guarded.items.append(
                RequestedItemSpec(
                    family_code="COLLET",
                    er_series=det_er,
                    shank_d_mm=bore,
                    field_sources=fs_c,  # type: ignore[arg-type]
                )
            )
        has_nut = any(str(it.family_code or "").upper() == "NUT" for it in guarded.items)
        if not has_nut:
            fs_n: Dict[str, str] = {"family_code": "explicit"}
            if det_er:
                fs_n["er_series"] = "explicit"
            guarded.items.append(
                RequestedItemSpec(
                    family_code="NUT",
                    er_series=det_er,
                    field_sources=fs_n,  # type: ignore[arg-type]
                )
            )
        # Ensure NUT items in a mixed collet+nut turn do not carry leaked bore diameters (catalog NUT has ced/shank=None)
        for it in guarded.items:
            if str(it.family_code or "").upper() == "NUT":
                it.ced_mm = None
                it.shank_d_mm = None
                it.field_sources.pop("ced_mm", None)
                it.field_sources.pop("shank_d_mm", None)
                if det_er and not it.er_series:
                    it.set_with_provenance("er_series", det_er, "explicit")
            elif str(it.family_code or "").upper() == "COLLET":
                if det_er and not it.er_series:
                    it.set_with_provenance("er_series", det_er, "explicit")

    # Mixed SPANNER guard (wa_qq1zi90): when customer explicitly asks for "مفتاح ربط" / "مفتاح صامولة"
    # alongside another tool and Reader omitted SPANNER (or mis-tagged it as NUT), guarantee SPANNER is included!
    if "SPANNER" in det_th_fams and guarded.items:
        if "NUT" not in det_th_fams:
            for it in guarded.items:
                if (
                    str(it.family_code or "").upper() == "NUT"
                    and it.ced_mm is None
                    and it.shank_d_mm is None
                ):
                    it.family_code = "SPANNER"
                    it.field_sources["family_code"] = "explicit"
        has_spanner = any(str(it.family_code or "").upper() == "SPANNER" for it in guarded.items)
        if not has_spanner:
            fs_sp: Dict[str, str] = {"family_code": "explicit"}
            if det_er:
                fs_sp["er_series"] = "explicit"
            guarded.items.append(
                RequestedItemSpec(
                    family_code="SPANNER",
                    er_series=det_er,
                    field_sources=fs_sp,  # type: ignore[arg-type]
                )
            )

    # Board-thickness separation (wa_e1ggwjy): when a number immediately follows workpiece material
    # (e.g. "أكريليك 8 ملي، قطر 4 ملي") without explicit flute-length keywords, store as board_thickness_mm
    # and do NOT lock cel_mm to that thickness. Guard: ONLY treat as board_thickness when "سمك" is stated
    # OR a separate diameter (قطر/مقاس or item.ced_mm != wp_thick) is present (never hijack "أكريليك 6 مم كعب 6"!).
    norm_latest_digits = normalize_digits(latest_msg)
    has_explicit_flute_kw = any(k in norm_latest_digits.lower() for k in ("سلاح", "حد قطع", "طول سلاح"))
    m_wp_thick = WORKPIECE_THICKNESS_RE.search(norm_latest_digits)
    if m_wp_thick and not has_explicit_flute_kw and guarded.items:
        wp_thick = float(m_wp_thick.group(1))
        has_explicit_samk = "سمك" in m_wp_thick.group(0)
        m_explicit_ced = re.search(r"(?:قطر|مقاس)\s*(\d+(?:\.\d+)?)\s*(?:مم|ملي|مل|ملم|mm)?", norm_latest_digits, re.IGNORECASE)
        exp_ced_val = float(m_explicit_ced.group(1)) if m_explicit_ced else None
        for it in guarded.items:
            if str(it.family_code or "").upper() in TOOL_HOLDING_FAMILIES:
                continue
            has_distinct_ced = bool(
                (exp_ced_val is not None and abs(exp_ced_val - wp_thick) > 0.05)
                or (it.ced_mm is not None and abs(float(it.ced_mm) - wp_thick) > 0.05)
            )
            if not (has_explicit_samk or has_distinct_ced):
                continue
            if it.board_thickness_mm is None:
                it.set_with_provenance("board_thickness_mm", wp_thick, "explicit")
            if it.cel_mm is not None and abs(float(it.cel_mm) - wp_thick) < 0.05:
                it.cel_mm = None
                it.field_sources.pop("cel_mm", None)
            if exp_ced_val is not None:
                if it.ced_mm is None or abs(float(it.ced_mm) - wp_thick) < 0.05:
                    it.set_with_provenance("ced_mm", exp_ced_val, "explicit")
    m_sh_or = SHANK_OR_CHOICE_RE.search(norm_latest_digits)
    if m_sh_or and guarded.items:
        sh1, sh2 = float(m_sh_or.group(1)), float(m_sh_or.group(2))
        for it in guarded.items:
            if str(it.family_code or "").upper() in TOOL_HOLDING_FAMILIES:
                continue
            if it.ced_mm is not None and abs(float(it.ced_mm) - sh1) < 0.05:
                it.shank_d_mm = sh1
                it.field_sources["shank_d_mm"] = "explicit"
            elif it.ced_mm is not None and abs(float(it.ced_mm) - sh2) < 0.05:
                it.shank_d_mm = sh2
                it.field_sources["shank_d_mm"] = "explicit"

    # Cladding 90° bending/grooving guard (wa_y56tliz): prioritize ALV flat-tip T2 cladding bit over sharp wood V bits
    if _is_cladding_90_bending_ask(latest_msg, guarded.items):
        if not guarded.items:
            guarded.items.append(RequestedItemSpec())
        it0 = guarded.items[0]
        it0.workpiece = "cladding"
        it0.field_sources["workpiece"] = "explicit"
        it0.family_code = "ALV"
        it0.field_sources["family_code"] = "explicit"
        if it0.angle_deg is None and any(
            c in normalize_digits(latest_msg).lower() for c in ("90", "زاوية قايمة", "زاويه قايمه", "زاوية قائمة", "قائمة", "قايمة")
        ):
            it0.angle_deg = 90.0
            it0.field_sources["angle_deg"] = "explicit"

    return guarded, stripped, normalized


def _extract_v_angle(item: Dict[str, Any]) -> Optional[float]:
    if item.get("taper_angle_deg") is not None:
        return float(item["taper_angle_deg"])
    name = str(item.get("item_name") or "")
    m = re.search(r"-(?:AL)?V(\d+(?:\.\d+)?)", name)
    if m:
        return float(m.group(1))
    m2 = re.search(r"-A(\d+(?:\.\d+)?)", name)
    if m2:
        return float(m2.group(1))
    return None


def _is_specialty_allowed(spec: RequestedItemSpec, fam: str) -> bool:
    """
    Phase 1 Trace Fix #1 — Application-Safe Fallbacks:
    Never allow ALEM/ALV (aluminum/acrylic/cladding) or M&G_TOOL (marble/granite/glass)
    when the customer did NOT request that application or family.
    """
    if fam not in SPECIALTY_NON_WOOD_FAMILIES:
        return True
    req_fam = (spec.family_code or "").upper()
    req_wp = (spec.workpiece or "").lower()
    if fam in ("ALEM", "ALV"):
        return (req_fam in ("ALEM", "ALV")) or (req_wp in ALUMINUM_ACRYLIC_WORKPIECES)
    if fam == "M&G_TOOL":
        return (req_fam == "M&G_TOOL") or (req_wp in STONE_WORKPIECES)
    return True


class SoftCatalogMatcher:
    """Structured soft-scoring matcher over data/catalog_clean.json (733 SKUs)."""

    def __init__(self, catalog: Optional[List[Dict[str, Any]]] = None) -> None:
        self.catalog = catalog if catalog is not None else load_catalog()

    def score_item(self, spec: RequestedItemSpec, row: Dict[str, Any]) -> Tuple[float, List[str]]:
        score = 0.0
        reasons: List[str] = []

        fam = str(row.get("family_code") or "")
        mat = str(row.get("material_code") or "")
        ced = row.get("ced_mm")
        shank = row.get("shank_d_mm")
        cel = row.get("cel_mm")
        oal = row.get("oal_mm")
        flutes = row.get("flutes")
        direction = row.get("milling_direction")
        brand = str(row.get("alloy_brand") or "")

        if spec.exact_sku:
            q = spec.exact_sku.strip().upper()
            if q == str(row.get("item_code") or "").upper() or q == str(row.get("item_name") or "").upper():
                return 1000.0, ["exact_sku"]

        if spec.family_code:
            req_fam = spec.family_code.upper()
            if req_fam == "SURFACING":
                if fam in ("SEM", "SEMT") and ced is not None and ced >= 16.0:
                    score += 45.0
                    reasons.append("surfacing_match")
                else:
                    score -= 35.0
            elif fam == req_fam:
                score += 45.0
                reasons.append(f"family={fam}")
            elif (
                req_fam == "ALEM"
                and str(spec.workpiece or "").lower() == "acrylic"
                and fam == "FEM"
                and flutes == 1
                and mat == "C"
            ):
                # Acrylic cutting allows compatible 1-flute solid carbide FEM alongside ALEM (aluminum untouched!)
                score += 40.0
                reasons.append("acrylic_compat_fem_1f")
            elif fam in FAMILY_COMPATIBILITY.get(req_fam, set()):
                score += 28.0
                reasons.append(f"compat_family={fam}")
            else:
                score -= 30.0
        else:
            if fam in ACCESSORY_FAMILIES:
                score -= 25.0
            else:
                score += 5.0

        if spec.tool_material and spec.tool_material != "AMBIGUOUS_C_HSS":
            req_mat = spec.tool_material.upper()
            if mat == req_mat:
                score += 35.0
                reasons.append(f"material={mat}")
            elif req_mat == "C" and mat in ("CW", "TCT"):
                score += 12.0
                reasons.append(f"brazed_carbide={mat}")
            elif req_mat in ("CW", "TCT") and mat in ("CW", "TCT"):
                score += 30.0
                reasons.append(f"material={mat}")
            else:
                score -= 35.0

        if spec.workpiece:
            wp = spec.workpiece.lower()
            if wp == "natural_wood":
                if mat == "HSS":
                    score += 30.0
                    reasons.append("hss_for_natural_wood")
                elif mat == "C" and fam in ("FEM", "EM", "SEM"):
                    score -= 45.0
                else:
                    score -= 10.0
            elif wp in ("mdf", "mdf_melamine"):
                if mat in ("C", "CW", "TCT"):
                    score += 20.0
                    reasons.append("carbide_for_mdf")
                elif mat == "HSS":
                    score -= 35.0
                if wp == "mdf_melamine" and direction == "UM&DM":
                    score += 30.0
                    reasons.append("compression_for_melamine")
            elif wp == "plywood":
                if mat in ("C", "TCT") and flutes == 3:
                    score += 30.0
                    reasons.append("3f_for_plywood")
                elif fam in ("FEM", "EM", "BEM"):
                    score += 12.0
            elif wp in ALUMINUM_ACRYLIC_WORKPIECES:
                if wp == "cladding" and fam == "ALV":
                    score += 55.0
                    reasons.append("ALV_for_cladding")
                elif wp == "cladding" and fam == "V":
                    score -= 45.0
                elif fam == "ALEM":
                    score += 40.0
                    reasons.append(f"{fam}_for_{wp}")
                elif wp == "acrylic" and fam == "FEM" and flutes == 1 and mat == "C":
                    score += 40.0
                    reasons.append("FEM_1F_for_acrylic")
                elif flutes == 1 and mat == "C":
                    score += 20.0
                else:
                    score -= 25.0
            elif wp == "cement_board":
                if brand == "AD" and ced in (8.0, 9.5):
                    score += 40.0
                    reasons.append("ardin_for_cement_board")
            elif wp in STONE_WORKPIECES:
                if fam == "M&G_TOOL":
                    score += 45.0
                    reasons.append("marble_granite_tool")
                else:
                    score -= 35.0

        # 3b. Soft ranking boost for operation & face_finish (NEVER a hard filter!)
        if spec.operation:
            op = spec.operation.lower()
            if op == "cutting":
                if fam in ("EM", "FEM", "SEM", "SEMT", "REM", "ALEM"):
                    score += 32.0
                    reasons.append("op_cutting_boost")
                elif fam in ("BN", "TBN", "FBN", "RBN", "RE"):
                    score -= 12.0
            elif op == "roughing":
                if fam in ("REM", "RSEM", "RBN"):
                    score += 32.0
                    reasons.append("op_roughing_boost")
            elif op == "carving_3d":
                if fam in ("TBN", "BN", "FBN", "RE", "RBN"):
                    score += 30.0
                    reasons.append("op_carving3d_boost")
            elif op == "v_carving":
                if fam in ("V", "ALV"):
                    score += 35.0
                    reasons.append("op_v_boost")
            elif op == "profiling":
                if fam in ("PROFILE", "BB", "SBN"):
                    score += 32.0
                    reasons.append("op_profiling_boost")
            elif op == "drilling":
                if fam in ("DRILL", "HB"):
                    score += 35.0
                    reasons.append("op_drilling_boost")

        if spec.face_finish:
            ff = spec.face_finish.lower()
            if ff == "melamine_two_sides" and direction == "UM&DM":
                score += 30.0
                reasons.append("compression_two_sides")
            elif ff == "melamine_one_side" and direction == "DM":
                score += 20.0
                reasons.append("downcut_one_side")

        if spec.ced_mm is not None:
            if ced is not None:
                diff = abs(float(ced) - float(spec.ced_mm))
                if diff < 0.05:
                    score += 45.0
                    reasons.append(f"ced={ced}")
                elif diff <= 0.6:
                    score += 12.0
                    reasons.append(f"ced_near={ced}")
                else:
                    score -= 30.0
            else:
                score -= 15.0

        if spec.shank_d_mm is not None:
            if shank is not None:
                diff = abs(float(shank) - float(spec.shank_d_mm))
                if diff < 0.05:
                    score += 35.0
                    reasons.append(f"shank={shank}")
                else:
                    # Strict metric vs inch separation: NEVER silently score 3==3.175, 6==6.35, or 12==12.7 as equal!
                    score -= 25.0
            else:
                score -= 10.0

        if spec.cel_mm is not None:
            if cel is not None:
                diff = abs(float(cel) - float(spec.cel_mm))
                if diff < 0.5:
                    score += 30.0
                    reasons.append(f"cel={cel}")
                elif diff <= 5.0:
                    score += 15.0
                    reasons.append(f"cel_near={cel}")
                elif float(cel) > float(spec.cel_mm):
                    score += 5.0
                else:
                    score -= 15.0

        if spec.oal_mm is not None:
            if oal is not None:
                diff = abs(float(oal) - float(spec.oal_mm))
                if diff < 0.5:
                    score += 30.0
                    reasons.append(f"oal={oal}")
                elif diff <= 6.0:
                    score += 22.0
                    reasons.append(f"oal_near={oal}")
                elif diff <= 15.0:
                    score += 6.0
                else:
                    score -= 12.0

        if spec.board_thickness_mm is not None and cel is not None:
            if float(cel) >= float(spec.board_thickness_mm) + 2.0:
                score += 12.0
                reasons.append("cel_fits_thickness")
            else:
                score -= 12.0

        if spec.flutes is not None:
            if flutes is not None:
                if int(flutes) == int(spec.flutes):
                    score += 20.0
                    reasons.append(f"flutes={flutes}")
                else:
                    score -= 12.0

        if spec.milling_direction:
            if direction == spec.milling_direction:
                score += 25.0
                reasons.append(f"dir={direction}")
            else:
                score -= 15.0

        if spec.angle_deg is not None:
            v_ang = _extract_v_angle(row)
            if v_ang is not None and abs(v_ang - float(spec.angle_deg)) < 1.0:
                score += 30.0
                reasons.append(f"angle={v_ang}")
            elif fam in ("V", "ALV"):
                score -= 15.0

        if spec.brand_or_alloy:
            req_b = spec.brand_or_alloy.upper()
            if brand.upper() == req_b or req_b in str(row.get("item_name") or "").upper():
                score += 30.0
                reasons.append(f"brand={req_b}")
            else:
                score -= 15.0

        if spec.er_series:
            req_er = str(spec.er_series).upper()
            row_er = str(row.get("er_series") or "").upper() or (_extract_er_series(str(row.get("item_name") or "")) or "")
            if row_er == req_er:
                score += 45.0
                reasons.append(f"er_series={row_er}")
            elif fam in ("COLLET", "NUT", "EXT_HOLDER", "SPANNER"):
                score -= 40.0

        return score, reasons

    def search(self, spec: RequestedItemSpec, top_k: int = 15) -> List[CandidateItem]:
        scored: List[CandidateItem] = []
        for row in self.catalog:
            fam = str(row.get("family_code") or "")
            is_de = bool(row.get("is_double_ended")) or fam == "DOUBLE_ENDED"
            is_exact_sku = bool(
                spec.exact_sku
                and spec.exact_sku.strip().upper()
                in (
                    str(row.get("item_code") or "").upper(),
                    str(row.get("item_name") or "").upper(),
                )
            )
            if is_de and not spec.double_ended_requested and not is_exact_sku:
                continue

            # Application-safe gate: do not pollute wood/carving/general searches with ALEM/ALV/M&G_TOOL
            if not is_exact_sku and not _is_specialty_allowed(spec, fam):
                continue

            sc, reasons = self.score_item(spec, row)
            if sc <= 0.0:
                continue
            scored.append(
                CandidateItem(
                    item_code=str(row["item_code"]),
                    item_name=str(row["item_name"]),
                    family_code=fam,
                    family_name_ar=str(row.get("family_name_ar") or ""),
                    material_code=str(row.get("material_code") or ""),
                    tool_material_ar=str(row.get("tool_material_ar") or ""),
                    ced_mm=row.get("ced_mm"),
                    cel_mm=row.get("cel_mm"),
                    shank_d_mm=row.get("shank_d_mm"),
                    oal_mm=row.get("oal_mm"),
                    flutes=row.get("flutes"),
                    milling_direction=row.get("milling_direction"),
                    alloy_brand=row.get("alloy_brand"),
                    taper_angle_deg=row.get("taper_angle_deg"),
                    er_series=(str(row.get("er_series") or "").upper() or _extract_er_series(str(row.get("item_name") or ""))),
                    precision_or_nut=row.get("precision_or_nut"),
                    price_tier=row.get("price_tier"),
                    is_double_ended=is_de,
                    score=round(sc, 2),
                    match_reasons=reasons,
                )
            )

        if not scored:
            return []

        top_score = max(x.score for x in scored)
        if spec.sort_preference == "longest_cel":
            scored.sort(key=lambda c: (c.score >= (top_score - 10.0), c.cel_mm or 0.0, c.score), reverse=True)
        elif spec.sort_preference == "largest_ced":
            scored.sort(key=lambda c: (c.score >= (top_score - 10.0), c.ced_mm or 0.0, c.score), reverse=True)
        elif spec.sort_preference == "smallest_ced":
            scored.sort(
                key=lambda c: (-(1 if c.score >= (top_score - 10.0) else 0), c.ced_mm or 999.0, -c.score)
            )
        else:
            scored.sort(key=lambda c: (c.score, c.cel_mm or 0.0), reverse=True)

        best_score = scored[0].score
        filtered = [c for c in scored if c.score >= best_score - 25.0]
        return filtered[:top_k]


CHEAPEST_SELECTION_PHRASES = (
    "أرخص واحدة",
    "ارخص واحدة",
    "أرخص واحده",
    "ارخص واحده",
    "أرخص واحد",
    "ارخص واحد",
    "الأرخص",
    "الارخص",
)


PRECISION_VARIANT_WORDS = (
    "0.008",
    "دقة",
    "دقه",
    "دقيقة",
    "دقيقه",
    "الدقيقة",
    "الدقيقه",
)


def _select_displayed_by_descriptors(
    message: str,
    displayed: Sequence[DisplayedProduct],
) -> List[DisplayedProduct]:
    """
    Deterministically match displayed products from natural Arabic variant/material/shape selectors:
    - cheapest displayed bit ("أرخص واحدة" / "الأرخص")
    - brazed carbide ("كربيد ملحوم" / "فيديا") vs solid carbide vs HSS
    - 0.008 precision collet vs standard collet
    - hex nut ("السداسية" / "السداسبة") vs slotted/round nut
    - spanner ("المفتاح") or cladding V-bit ("الكلادينج")
    """
    if not displayed or not message:
        return []
    norm = normalize_digits(message).lower()
    selected: List[DisplayedProduct] = []
    seen_skus: Set[str] = set()

    def _add_unique(prods: Sequence[DisplayedProduct]) -> None:
        for p in prods:
            k = p.sku.strip().upper()
            if k not in seen_skus:
                seen_skus.add(k)
                selected.append(p)

    # 1. Cheapest displayed bit ("هاخد 3 قطع من أرخص واحدة") — never fire on price objections!
    if (not _is_price_objection_asking_cheaper(message)) and any(
        ph in norm for ph in CHEAPEST_SELECTION_PHRASES
    ):
        non_th = [
            p for p in displayed
            if str(p.family_code or "").upper() not in TOOL_HOLDING_FAMILIES and p.price_egp is not None
        ]
        pool = non_th or [p for p in displayed if p.price_egp is not None]
        if pool:
            cheapest = min(pool, key=lambda p: (float(p.price_egp or 1e9), p.position))
            _add_unique([cheapest])

    # 2. Cutting bit material selectors (brazed CW/TCT, solid carbide C, HSS)
    cutting_disp = [
        p for p in displayed
        if str(p.family_code or "").upper() not in TOOL_HOLDING_FAMILIES
    ]
    if cutting_disp:
        if any(w in norm for w in ("كربيد ملحوم", "ملحوم", "ملحومة", "ملحومه", "فيديا", "tct", "cw")):
            brazed = [
                p for p in cutting_disp
                if str(p.material_code or "").upper() in ("CW", "TCT")
            ]
            if brazed:
                _add_unique([brazed[0]])
        elif any(w in norm for w in ("كربيد مصمت", "مصمت")):
            solid = [
                p for p in cutting_disp
                if str(p.material_code or "").upper() == "C"
            ]
            if solid:
                _add_unique([solid[0]])
        elif ("كلادينج" in norm or "الكلادينج" in norm) and any(
            str(p.family_code or "").upper() in ("ALV", "V") for p in cutting_disp
        ):
            alv_disp = [p for p in cutting_disp if str(p.family_code or "").upper() in ("ALV", "V")]
            if alv_disp:
                _add_unique([alv_disp[0]])

    # 3. Collet precision selector ("الكولت دقة 0.008" / "العادي")
    collet_disp = [p for p in displayed if str(p.family_code or "").upper() == "COLLET"]
    wants_prec = any(w in norm for w in PRECISION_VARIANT_WORDS)
    if collet_disp:
        if "0.008" in norm or (wants_prec and ("كولت" in norm or len(displayed) == len(collet_disp))):
            prec_c = [p for p in collet_disp if "0.008" in str(p.item_name or "")]
            if prec_c:
                _add_unique([prec_c[0]])
        elif ("كولت" in norm or len(displayed) == len(collet_disp)) and any(
            w in norm for w in ("عادي", "عادية", "عاديه", "العادي")
        ):
            std_c = [p for p in collet_disp if "0.008" not in str(p.item_name or "")]
            if std_c:
                _add_unique([std_c[0]])

    # 4. Nut shape & precision selector ("الصامولة السداسية" / typo "السداسبة" / "الصامولة الدقيقة 0.008" / "المشقوقة")
    nut_disp = [p for p in displayed if str(p.family_code or "").upper() == "NUT"]
    if nut_disp:
        if any(w in norm for w in ("سداس", "مسدس", "hex", "-hn")):
            hn_nuts = [p for p in nut_disp if "-HN" in str(p.item_name or "").upper()]
            if hn_nuts:
                if wants_prec:
                    hn_prec = [p for p in hn_nuts if "0.008" in str(p.item_name or "")]
                    _add_unique([hn_prec[0] if hn_prec else hn_nuts[0]])
                else:
                    hn_std = [p for p in hn_nuts if "0.008" not in str(p.item_name or "")]
                    _add_unique([hn_std[0] if hn_std else hn_nuts[0]])
        elif any(w in norm for w in ("مشقوق", "دائر", "slotted", "-sn")):
            sn_nuts = [p for p in nut_disp if "-SN" in str(p.item_name or "").upper()]
            if sn_nuts:
                _add_unique([sn_nuts[0]])
        elif ("صامول" in norm or len(displayed) == len(nut_disp)) and wants_prec:
            prec_n = [p for p in nut_disp if "0.008" in str(p.item_name or "")]
            if prec_n:
                _add_unique([prec_n[0]])
        elif ("صامول" in norm or len(displayed) == len(nut_disp)) and any(
            w in norm for w in ("عادي", "عادية", "عاديه", "العادية", "العاديه")
        ):
            std_n = [p for p in nut_disp if "0.008" not in str(p.item_name or "")]
            if std_n:
                _add_unique([std_n[0]])

    # 5. Spanner selector ("المفتاح" / "مفتاح ربط")
    spanner_disp = [p for p in displayed if str(p.family_code or "").upper() == "SPANNER"]
    if spanner_disp and any(w in norm for w in ("المفتاح", "مفتاح ربط", "مفتاح صامول", "مفتاح كولت")):
        _add_unique([spanner_disp[0]])

    return selected


def resolve_displayed_references(
    reader_out: ReaderOutput,
    displayed: Sequence[DisplayedProduct],
    message: str = "",
) -> Tuple[List[DisplayedProduct], bool]:
    """
    Reference Resolver: runs BEFORE any new catalog search.
    Returns: (matched_displayed_products, is_ambiguous_quantity_followup)
    """
    if not displayed:
        return [], False

    # 1. Explicit positional references ("الأولى", "التانية", etc.)
    if reader_out.referenced_displayed_positions:
        pos_set = set(reader_out.referenced_displayed_positions)
        matched = [p for p in displayed if p.position in pos_set]
        if matched:
            # Allow descriptor / standard-vs-precision narrowing when multi-position ref maps to 2+ items
            # (NEVER narrow on comparison questions like "ايه الفرق بينهم"!)
            if len(matched) >= 2 and message and not _is_explicit_comparison_question(message):
                narrowed = _select_displayed_by_descriptors(message, matched)
                if narrowed:
                    return narrowed, False
                fams = {str(p.family_code or "").upper() for p in matched}
                if len(matched) == 2 and len(fams) == 1 and next(iter(fams)) in ("NUT", "COLLET"):
                    prec_items = [p for p in matched if "0.008" in str(p.item_name or "")]
                    std_items = [p for p in matched if "0.008" not in str(p.item_name or "")]
                    if len(prec_items) == 1 and len(std_items) == 1:
                        norm_m = normalize_digits(message).lower()
                        if any(w in norm_m for w in PRECISION_VARIANT_WORDS):
                            return prec_items, False
                        return std_items, False
            return matched, False

    # 1b. Natural Arabic variant/material/cheapest selectors from customer message
    if message:
        desc_matched = _select_displayed_by_descriptors(message, displayed)
        if desc_matched:
            return desc_matched, False

    # 2. Attribute matching against displayed_products ("بكام البنطة ال 6 ملي سلاح 25 وصورها")
    attrs = dict(reader_out.referenced_attributes or {})
    if not attrs and reader_out.items:
        disp_fams = {str(p.family_code or "").upper() for p in displayed if p.family_code}
        disp_has_th = bool(disp_fams & TOOL_HOLDING_FAMILIES)
        # Prefer the cutting-bit item when displayed products are cutting bits and turn adds tool-holding items
        it0 = reader_out.items[0]
        if not disp_has_th:
            for cand_it in reader_out.items:
                cf = str(cand_it.family_code or "").upper()
                if cf and cf not in TOOL_HOLDING_FAMILIES:
                    it0 = cand_it
                    break
        for k in ("ced_mm", "cel_mm", "shank_d_mm", "oal_mm", "family_code", "tool_material"):
            v = getattr(it0, k, None)
            if v is not None and it0.field_sources.get(k) == "explicit":
                attrs[k] = v

    if attrs:
        matched = []
        for p in displayed:
            ok = True
            for k, v in attrs.items():
                if v is None:
                    continue
                if k == "tool_material":
                    pv = p.material_code or p.specs.get("tool_material")
                    if not pv:
                        ok = False
                        break
                    vu = str(v).upper()
                    pvu = str(pv).upper()
                    if vu in ("CW", "TCT") and pvu in ("CW", "TCT"):
                        continue
                    if pvu != vu:
                        ok = False
                        break
                    continue
                pv = p.specs.get(k)
                if pv is None:
                    ok = False
                    break
                if isinstance(v, (int, float)) and isinstance(pv, (int, float)):
                    if abs(float(pv) - float(v)) > 0.6:
                        ok = False
                        break
                elif str(pv).upper() != str(v).upper():
                    ok = False
                    break
            if ok:
                matched.append(p)
        if matched:
            return matched, False

    # 3. Ambiguous quantity follow-up ("هات 2") with 2+ displayed items
    if reader_out.intent == "product_followup" and reader_out.quantity is not None and len(displayed) >= 2:
        return [], True

    # 4. Single displayed product follow-up ("بكام دي؟" / "هات 2" when only 1 item was shown)
    if reader_out.intent == "product_followup" and len(displayed) == 1:
        return [displayed[0]], False

    # 5. Image follow-up across displayed items ("ممكن صورة الرسم أو صورة البنطة؟")
    if reader_out.intent == "product_followup" and reader_out.wants_images and not reader_out.quantity:
        return list(displayed[:3]), False

    return [], False


def group_candidates(
    groups: Sequence[ItemMatchGroup],
) -> Tuple[List[GroupedVariantLine], List[DisplayedProduct], List[float], List[str], List[float]]:
    """
    Smart Variant Grouping in Python BEFORE Writer sees the data.
    Groups candidates sharing (family_code, material_code, ced_mm, shank_d_mm, flutes, milling_direction).
    """
    grouped_lines: List[GroupedVariantLine] = []
    displayed_list: List[DisplayedProduct] = []
    verified_prices: List[float] = []
    verified_skus: List[str] = []
    rec_stocks: List[float] = []

    pos = 1
    for g in groups:
        buckets: Dict[Tuple[Any, ...], List[CandidateItem]] = {}
        for c in g.candidates:
            key = (
                c.family_code,
                c.material_code,
                c.er_series,
                c.ced_mm,
                c.shank_d_mm,
                c.flutes,
                c.milling_direction,
            )
            buckets.setdefault(key, []).append(c)

        for key, items in buckets.items():
            fam, mat, er_ser, ced, shank, flutes, direction = key
            fam_ar = FAMILY_SHORT_AR.get(fam, items[0].family_name_ar or fam)
            mat_ar = _material_label_ar(mat)
            if fam in TOOL_HOLDING_FAMILIES and er_ser:
                # Replace generic "ER" in "كولت ER" with the exact ER series (e.g. "كولت ER20")
                if fam == "COLLET":
                    fam_ar = f"كولت {er_ser}"
                elif er_ser not in fam_ar:
                    fam_ar = f"{fam_ar} {er_ser}"
            parts = [fam_ar]
            if mat_ar and fam not in TOOL_HOLDING_FAMILIES:
                parts.append(mat_ar)
            if flutes == 1:
                parts.append("سن واحد")
            elif flutes:
                parts.append(f"{flutes} ريشة")
            if direction == "UM&DM":
                parts.append("أب أند داون")
            if ced is not None and fam != "EXT_HOLDER":
                parts.append(f"{_fmt_num(ced)} مم")
            if shank is not None:
                parts.append(f"كعب {_fmt_num(shank)}")
            label_ar = " ".join(parts)

            # Deduplicate identical lines (for tool-holding keep distinct ER/precision/nut/length variants!)
            seen_sig: Set[Tuple[Any, ...]] = set()
            variant_rows: List[Dict[str, Any]] = []
            max_avail = 0.0
            for c in items:
                price = c.live.price_egp if c.live else None
                avail = c.live.unreserved_stock if c.live else 0.0
                img_url = c.live.image_url if c.live else None
                max_avail = max(max_avail, avail)
                v_note = _build_tool_holding_variant_note(c) if fam in TOOL_HOLDING_FAMILIES else None
                sig = (
                    (c.er_series, v_note, c.item_name, price)
                    if fam in TOOL_HOLDING_FAMILIES
                    else (c.cel_mm, c.oal_mm, price)
                )
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)

                if price is not None:
                    verified_prices.append(price)
                verified_skus.append(c.item_code)
                rec_stocks.append(avail)

                row_dict: Dict[str, Any] = {
                    "position": pos,
                    "sku": c.item_code,
                    "cel_mm": c.cel_mm,
                    "oal_mm": c.oal_mm,
                    "price_egp": price,
                    "available_qty": avail,
                    "image_url": img_url,
                }
                if c.er_series:
                    row_dict["er_series"] = c.er_series
                if v_note:
                    row_dict["variant_note"] = v_note
                variant_rows.append(row_dict)
                displayed_list.append(
                    DisplayedProduct(
                        position=pos,
                        sku=c.item_code,
                        item_name=c.item_name,
                        family_code=c.family_code,
                        family_name_ar=fam_ar,
                        material_code=c.material_code,
                        specs={
                            "ced_mm": c.ced_mm,
                            "shank_d_mm": c.shank_d_mm,
                            "cel_mm": c.cel_mm,
                            "oal_mm": c.oal_mm,
                            "flutes": c.flutes,
                            "family_code": c.family_code,
                            "er_series": c.er_series,
                        },
                        price_egp=price,
                        available_qty=avail,
                        image_url=img_url,
                    )
                )
                pos += 1

            # Compact differentiator_ar (STRICTLY <= 25 chars, 2-3 words max):
            # Populate ONLY when 2+ variants in this same group share identical cel_mm at DIFFERENT prices
            # (e.g. 6x22 at 370/420/500/575 EGP or 8x32 at 850/990 EGP). Unique-length variants stay untouched!
            if fam not in TOOL_HOLDING_FAMILIES and len(variant_rows) >= 2:
                cat_by_sku_grp = load_catalog_by_sku()
                by_cel: Dict[Any, List[Dict[str, Any]]] = {}
                for vr in variant_rows:
                    by_cel.setdefault(vr.get("cel_mm"), []).append(vr)
                for _cel_k, sub_rows in by_cel.items():
                    distinct_prices = {r.get("price_egp") for r in sub_rows if r.get("price_egp") is not None}
                    if len(sub_rows) < 2 or len(distinct_prices) < 2:
                        continue
                    oals = {r.get("oal_mm") for r in sub_rows if r.get("oal_mm") is not None}
                    brands = {
                        str((cat_by_sku_grp.get(str(r["sku"]).upper()) or {}).get("alloy_brand") or "").strip().upper()
                        for r in sub_rows
                    } - {""}
                    tiers = {
                        str((cat_by_sku_grp.get(str(r["sku"]).upper()) or {}).get("price_tier") or "").strip().lower()
                        for r in sub_rows
                    } - {""}
                    srcs = {
                        str((cat_by_sku_grp.get(str(r["sku"]).upper()) or {}).get("source_type") or "").strip().lower()
                        for r in sub_rows
                    } - {""}
                    for vr in sub_rows:
                        cat_row = cat_by_sku_grp.get(str(vr["sku"]).upper()) or {}
                        diff_ar: Optional[str] = None
                        if len(oals) >= 2 and vr.get("oal_mm") is not None:
                            diff_ar = f"طول {_fmt_num(vr['oal_mm'])}"
                        elif len(brands) >= 2:
                            b_raw = str(cat_row.get("alloy_brand") or "").strip().upper()
                            if b_raw in BRAND_SHORT_AR:
                                diff_ar = BRAND_SHORT_AR[b_raw]
                            elif b_raw:
                                diff_ar = f"سبيكة {b_raw}"
                            elif cat_row.get("price_tier"):
                                diff_ar = TIER_SHORT_AR.get(str(cat_row["price_tier"]).lower())
                        elif len(tiers) >= 2:
                            diff_ar = TIER_SHORT_AR.get(str(cat_row.get("price_tier") or "").lower())
                        elif len(srcs) >= 2:
                            st_v = str(cat_row.get("source_type") or "").lower()
                            diff_ar = "تصنيع الرواد" if st_v == "manufactured" else ("مستوردة" if st_v == "purchased" else None)
                        if diff_ar:
                            vr["differentiator_ar"] = diff_ar[:25]

            shortfall = bool(
                g.requested_qty is not None and 0 < max_avail < float(g.requested_qty)
            )
            grouped_lines.append(
                GroupedVariantLine(
                    group_label_ar=label_ar,
                    family_code=fam,
                    material_code=mat,
                    er_series=er_ser,
                    ced_mm=ced,
                    shank_d_mm=shank,
                    flutes=flutes,
                    milling_direction=direction,
                    variants=variant_rows,
                    other_lengths_available=g.other_lengths_available,
                    stock_shortfall=shortfall,
                    requested_qty=g.requested_qty,
                    max_available_qty=max_avail,
                )
            )

    return grouped_lines, displayed_list, verified_prices, verified_skus, rec_stocks


def _has_preventive_safety_phrasing(text: str) -> bool:
    norm = normalize_digits(text or "").lower()
    return any(p in norm for p in SAFETY_PREVENTIVE_PHRASES)


def _is_pre_reader_safety_emergency(message: str) -> bool:
    """Deterministic Pre-Reader safety check with false-positive protection for preventive phrasing."""
    norm = normalize_digits(message or "").lower()
    if not norm or _has_preventive_safety_phrasing(norm):
        return False
    return any(kw in norm for kw in PRE_READER_SAFETY_TRIGGERS)


def _detect_safety_trigger(message: str, symptom: Optional[str]) -> bool:
    if _has_preventive_safety_phrasing(message):
        return False
    combined = normalize_digits(f"{message} {symptom or ''}").lower()
    return any(kw in combined for kw in SAFETY_TRIGGER_KEYWORDS)


def _parse_bare_number_mm(message: str) -> Optional[float]:
    """Parse a short bare-number reply like '35' or '35 مم'."""
    norm = normalize_digits(message or "").strip()
    m = BARE_NUMBER_REPLY_RE.match(norm)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _ground_spec_from_catalog(
    spec: RequestedItemSpec,
    prior_confirmed: Optional[RequestedItemSpec] = None,
) -> None:
    """
    Deterministically ground tool_material (and missing family_code) from catalog_clean.json
    whenever exact_sku is known — and NEVER overwrite an already-confirmed workpiece.
    """
    sku = spec.exact_sku or (prior_confirmed.exact_sku if prior_confirmed else None)
    if sku:
        cat_item = load_catalog_by_sku().get(str(sku).strip().upper())
        if cat_item:
            mat = str(cat_item.get("material_code") or "").strip().upper()
            if mat in ("C", "HSS", "CW", "TCT", "CM"):
                spec.tool_material = mat  # type: ignore[assignment]
                spec.field_sources["tool_material"] = "explicit"
            if not spec.family_code and cat_item.get("family_code"):
                spec.family_code = str(cat_item["family_code"])
                spec.field_sources.setdefault("family_code", "explicit")
            if not spec.exact_sku:
                spec.exact_sku = str(cat_item["item_code"])
                spec.field_sources.setdefault("exact_sku", "context")
    if prior_confirmed and prior_confirmed.workpiece:
        # Preserve already-confirmed workpiece (e.g., acrylic) against catalog-name ambiguity ("ألومنيوم/أكريليك")
        cur_src = spec.field_sources.get("workpiece")
        if spec.workpiece != prior_confirmed.workpiece and cur_src != "explicit":
            spec.workpiece = prior_confirmed.workpiece
            spec.field_sources["workpiece"] = "context"


def _bind_pending_spec_number(
    message: str,
    guarded_out: ReaderOutput,
    state: SessionState,
) -> bool:
    """
    If SessionState.pending_spec_field is set (single-field question) and customer replies with
    a bare number (e.g., '35' or '35 مم'), deterministically bind it to pending_spec_field
    and clear any misassigned numeric slot (such as cel_mm).
    """
    target_field = state.pending_spec_field
    if not target_field or guarded_out.topic_switch:
        return False
    val = _parse_bare_number_mm(message)
    if val is None:
        return False
    valid_numeric_slots = {"board_thickness_mm", "ced_mm", "shank_d_mm", "cel_mm", "oal_mm", "angle_deg", "flutes"}
    if target_field not in valid_numeric_slots:
        return False

    if not guarded_out.items:
        base = state.confirmed_specs.model_copy(deep=True) if state.confirmed_specs else RequestedItemSpec()
        guarded_out.items.append(base)

    item = guarded_out.items[0]
    prior = state.confirmed_specs

    # Clear misassigned numeric slots where the Reader placed this same bare number
    for other_fld in ("cel_mm", "oal_mm", "ced_mm", "shank_d_mm", "board_thickness_mm"):
        if other_fld == target_field:
            continue
        other_val = getattr(item, other_fld, None)
        prior_val = getattr(prior, other_fld, None) if prior else None
        if other_val is not None and abs(float(other_val) - val) < 1e-4 and prior_val is None:
            setattr(item, other_fld, None)
            item.field_sources.pop(other_fld, None)

    bound_val: Any = int(round(val)) if target_field == "flutes" else val
    setattr(item, target_field, bound_val)
    item.field_sources[target_field] = "explicit"

    # Clear pending_spec_field and remove from pending_question_fields
    state.pending_spec_field = None
    state.pending_question_fields = [f for f in state.pending_question_fields if f != target_field]
    if guarded_out.intent in ("chitchat", "product_followup"):
        guarded_out.intent = "recommendation_incomplete"
    return True


def _is_non_emergency_troubleshooting_complaint(message: str) -> bool:
    """
    Detect authentic non-emergency workshop complaints (bit snapping, rapid dulling, chatter/rough finish, bending)
    even if the Reader classifies them as direct_product/product_followup due to mentioned dimensions.
    Strictly excludes preventive phrasing (e.g. 'عشان متتكسرش') and chamfer bit names ('كسر سوكة').
    """
    text = normalize_digits(message or "").strip()
    if not text:
        return False
    if TROUBLESHOOTING_PREVENTIVE_RE.search(text):
        return False
    return bool(TROUBLESHOOTING_COMPLAINT_RE.search(text))


def _match_troubleshooting_mode(message: str, symptom: Optional[str]) -> Dict[str, Any]:
    tb = load_troubleshooting()
    combined = normalize_digits(f"{message} {symptom or ''}")
    modes = tb.get("diagnostic_modes") or []
    best = None
    best_hits = 0
    for mode in modes:
        hits = sum(1 for trig in (mode.get("triggers_ar") or []) if trig in combined)
        if hits > best_hits:
            best_hits = hits
            best = mode
    if best is not None:
        return best

    by_id = {str(m.get("id") or ""): m for m in modes}
    if any(k in combined for k in ACRYLIC_MELTING_QA_WORDS):
        if "aluminum_melting_sticking" in by_id:
            return by_id["aluminum_melting_sticking"]
    if any(k in combined for k in ("بتتلم", "تلمت", "بتبرد بسرع", "ضعيفه في شغل", "ضعيفة في شغل", "بتعجن")):
        return {
            "id": "rapid_dulling",
            "likely_causes_ar": [
                "سرعة دوران عالية مع مشي بطيء (البنطة بتمسح وتحتك بدل ما تقطع فالحرارة بتتلم الحد القاطع)",
                "استخدام بنطة غير مناسبة للخامة (مثلاً صلب على MDF بدل كربيد مصمت، أو سن عدل بدل حلزوني/داون كت)",
                "وجود شوائب أو غراء أو رمال في اللوح",
            ],
            "diagnostic_questions_ar": [
                "الخامة إيه بالظبط (MDF سادة ولا ملبس قشرة ولا خشب طبيعي)، ونوع البنطة اللي شغال بيها إيه، وهل الرايش بيطلع بودرة ولا قشور؟",
            ],
            "fixes_ar": [
                "موازنة سرعة الدوران مع المشي بحيث يطلع الرايش قشور مش بودرة.",
                "استخدام كربيد مصمت للـ MDF (أو داون كت/ضغطي للملبس قشرة)، ولو الحد القاطع تلم بسيط ممكن تتسن في المصنع.",
            ],
            "upsell_collet": False,
        }
    if any(k in combined for k in ("رعش", "اهتزاز", "مش نضيف", "ريج", "تموج", "تنسيل", "تشليع", "بتصفر")):
        if "rough_surface_chatter" in by_id:
            return by_id["rough_surface_chatter"]
    if any(k in combined for k in ("بتكسر", "بتتكسر", "اتكسر", "قطم", "مش بتستحمل", "مبتستحملش")):
        if "carbide_snap" in by_id:
            return by_id["carbide_snap"]
    return modes[0] if modes else {}


def _build_company_fast_path(
    reader_out: ReaderOutput,
    commercial_stage: str,
) -> Optional[DialogDecision]:
    """Deterministic Fast-Path for verified company facts & commercial guards (zero Writer LLM call)."""
    facts = load_company_facts()
    topic = (reader_out.company_topic or "").lower()
    company = facts.get("company") or {}
    shipping = facts.get("shipping") or {}
    payment = facts.get("payment") or {}
    services = facts.get("services") or {}
    refusals: List[str] = []

    # Discount push and/or early payment number probe
    if reader_out.discount_requested or reader_out.payment_number_requested:
        parts: List[str] = []
        if reader_out.discount_requested:
            refusals.append("unauthorized_discount_refused")
            parts.append("بخصوص الخصم، الأسعار عندنا ثابتة وأي خصم جملة بيحدده فريق المبيعات فقط في عرض السعر.")
        if reader_out.payment_number_requested and commercial_stage != "payment":
            refusals.append("early_payment_number_blocked")
            methods = " أو ".join(payment.get("methods_ar") or ["إنستا باي", "فودافون كاش", "اتصالات كاش"])
            parts.append(
                f"وبالنسبة للدفع متاح {methods} (تحويل المحفظة عليه رسوم 1%)، وبيانات التحويل بنبعتها وقت تأكيد الأوردر."
            )
        parts.append("تحب نجهزلك عرض السعر الأول؟")
        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="commercial_guard_fast_path",
            fast_path=True,
            fast_path_bubbles=[" ".join(parts)],
            refusal_flags=refusals,
        )

    if topic in ("location", "hours", "address", "location_hours"):
        addr = company.get("address_ar", "")
        hrs = company.get("working_hours_ar", "")
        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="company_location_hours_fast_path",
            fast_path=True,
            fast_path_bubbles=[
                f"عنواننا: {addr}\nومواعيد الشغل: {hrs} تحب تسأل عن بنطة معينة؟"
            ],
            company_fact_snippet={"address_ar": addr, "working_hours_ar": hrs},
        )

    if topic == "shipping":
        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="company_shipping_fast_path",
            fast_path=True,
            fast_path_bubbles=[
                "بنشحن لكل المحافظات عن طريق الموقف (أسرع وبيوصل في نفس اليوم) أو شركة الشحن (يوم ليومين)، وتكلفة الشحن حسب الوزن وفريق المبيعات بيأكدها وقت تأكيد الأوردر. تحب نكمل على طلبك؟"
            ],
            company_fact_snippet=shipping,
        )

    if topic == "resharpening":
        rs = services.get("resharpening") or {}
        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="company_resharpening_fast_path",
            fast_path=True,
            fast_path_bubbles=[
                f"{rs.get('summary_ar', '')} {rs.get('required_from_customer_ar', '')}"
            ],
            company_fact_snippet=rs,
        )

    if topic == "payment":
        methods = " أو ".join(payment.get("methods_ar") or ["إنستا باي", "فودافون كاش", "اتصالات كاش"])
        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="company_payment_methods_fast_path",
            fast_path=True,
            fast_path_bubbles=[
                f"الدفع قبل الشحن عن طريق {methods} (تحويل المحفظة عليه رسوم 1%)، وبيانات التحويل بنبعتها بعد تأكيد الطلب. تحب أجهزلك عرض السعر؟"
            ],
            company_fact_snippet=payment,
        )

    return None


def _detect_workshop_service_topics(message: str, reader_out: ReaderOutput) -> List[str]:
    """
    Deterministically detect company/workshop service topics from customer text + Reader metadata.
    Strictly guards against false positives on cutting-bit turns (e.g., 'سن واحد' = 1-flute != resharpening).
    """
    text = (message or "").translate(ARABIC_TO_LATIN_DIGITS)
    topic = (reader_out.company_topic or "").strip().lower()
    sec = {str(s or "").strip().lower() for s in (reader_out.secondary_intents or [])}

    found: List[str] = []

    def _add(name: str) -> None:
        if name not in found:
            found.append(name)

    # Guard "سن واحد" / "1 سن" (1-flute cutting bit) from ever false-triggering resharpening
    is_single_flute_only = bool(re.search(r"(?:سن\s+واحد|1\s*سن|سن\s*1)", text)) and not bool(
        re.search(r"(?:سن\s+(?:ال)?بنط|سن\s+للبنط|إعادة\s+سن|اعاد[ةه]\s+سن|شحذ|تسنين|\bresharpen\w*)", text, re.IGNORECASE)
    )
    # Detect dull bits needing factory resharpening ("5 بنط كربيد متلمين") without catching troubleshooting complaints ("بتتلم بسرعة")
    has_dull_bits_for_resharp = bool(
        re.search(r"(?:متلم(?:ين|[ةه])?)", text)
        and not _is_non_emergency_troubleshooting_complaint(message)
        and any(w in text for w in ("مصنع", "المصنع", "بتعملوا", "تعملوا", "أقصر", "اقصر", "تقصير", "سن", "بنط"))
    )
    if (not is_single_flute_only) and (
        topic == "resharpening" or WORKSHOP_RESHARPENING_RE.search(text) or has_dull_bits_for_resharp
    ):
        _add("resharpening")
    if topic in ("bit_shortening", "shortening") or WORKSHOP_BIT_SHORTENING_RE.search(text):
        _add("bit_shortening")
    if topic in ("custom_manufacturing", "custom", "manufacturing") or WORKSHOP_CUSTOM_MFG_RE.search(text):
        _add("custom_manufacturing")
    if (
        topic == "shipping"
        or bool(sec & {"shipping", "shipping_time", "delivery", "delivery_time"})
        or WORKSHOP_SHIPPING_RE.search(text)
    ):
        _add("shipping")
    if (
        topic in ("location", "hours", "address", "location_hours")
        or bool(sec & {"location", "address", "hours"})
        or WORKSHOP_LOCATION_HOURS_RE.search(text)
    ):
        _add("location_hours")
    if topic == "catalog_pdf" or WORKSHOP_CATALOG_PDF_RE.search(text):
        _add("catalog_pdf")

    return found


def _build_workshop_services_decision(
    message: str,
    reader_out: ReaderOutput,
    already_confirmed: Dict[str, Any],
    secondary_answers: List[str],
) -> Optional[DialogDecision]:
    """
    Route compound service questions (2+ topics), custom manufacturing / bit shortening,
    or nuanced resharpening/shipping edge questions to Stage-3 Writer with `workshop_services`
    skill + strictly verified slices from `data/company_facts.yaml` (and ZERO product dump).
    Simple single-topic company queries stay on zero-LLM Fast-Path.
    """
    if reader_out.discount_requested or reader_out.payment_number_requested:
        return None

    topics = _detect_workshop_service_topics(message, reader_out)
    if not topics:
        return None

    norm_text = (message or "").translate(ARABIC_TO_LATIN_DIGITS)
    is_compound = len(topics) >= 2
    has_non_fastpath_service = any(
        t in ("custom_manufacturing", "bit_shortening", "catalog_pdf") for t in topics
    )
    is_nuanced_resharpening = ("resharpening" in topics) and bool(
        WORKSHOP_RESHARP_NUANCE_RE.search(norm_text)
    )
    is_nuanced_shipping = ("shipping" in topics) and bool(
        WORKSHOP_SHIPPING_NUANCE_RE.search(norm_text)
    )

    if not (is_compound or has_non_fastpath_service or is_nuanced_resharpening or is_nuanced_shipping):
        return None

    facts = load_company_facts()
    services = facts.get("services") or {}
    company = facts.get("company") or {}
    fact_slice: Dict[str, Any] = {}
    for t in topics:
        if t == "resharpening" and services.get("resharpening"):
            fact_slice["resharpening"] = services["resharpening"]
        elif t == "bit_shortening" and services.get("bit_shortening"):
            fact_slice["bit_shortening"] = services["bit_shortening"]
        elif t == "custom_manufacturing" and services.get("custom_manufacturing"):
            fact_slice["custom_manufacturing"] = services["custom_manufacturing"]
        elif t == "catalog_pdf" and services.get("catalog_pdf"):
            fact_slice["catalog_pdf"] = services["catalog_pdf"]
        elif t == "shipping" and facts.get("shipping"):
            fact_slice["shipping"] = facts["shipping"]
        elif t == "location_hours":
            fact_slice["location_hours"] = {
                "address_ar": company.get("address_ar", ""),
                "working_hours_ar": company.get("working_hours_ar", ""),
            }

    return DialogDecision(
        action="workshop_services_reply",
        dialog_rule_fired="workshop_services_writer",
        fast_path=False,
        grouped_variants=[],
        already_confirmed_specs=already_confirmed,
        company_fact_snippet=fact_slice,
        active_skill="workshop_services",
        followup_context={
            "asked_topics": topics,
            "no_product_dump": True,
            "answer_all_topics_from_facts_ar": (
                "أجب على كل الخدمات والاستفسارات المطلوبة في الرسالة اعتماداً فقط على company_fact_snippet "
                "بدون اختراع أسعار أو مواعيد تسليم مؤكدة أو عرض قائمة منتجات."
            ),
        },
        secondary_answers_ar=secondary_answers,
    )


def _normalize_short_phrase(message: str) -> str:
    return re.sub(r"[\s\.,،؟?!:;\-\(\)\[\]\"']+", " ", (message or "").strip().lower()).strip()


def _is_bare_affirmative(message: str) -> bool:
    """True ONLY when customer message is a short bare affirmative (e.g. 'اه', 'ايوا', 'تمام', 'موافق')."""
    cleaned = _normalize_short_phrase(message)
    if not cleaned:
        return False
    tokens = cleaned.split()
    return len(tokens) <= 2 and all(t in BARE_AFFIRMATIVES for t in tokens)


def _is_bare_greeting(message: str) -> bool:
    """True ONLY for unambiguous bare greetings (no product/question content)."""
    return _normalize_short_phrase(message) in BARE_GREETINGS


def _is_bare_sku_request(message: str) -> bool:
    """True ONLY for unambiguous bare explicit SKU requests (no extra dimensions/questions)."""
    return _normalize_short_phrase(message) in BARE_SKU_REQUESTS


def _is_explicit_sku_request(message: str) -> bool:
    """True ONLY when customer explicitly asks for the item code / SKU."""
    low = (message or "").strip().lower()
    return any(kw in low for kw in EXPLICIT_SKU_KEYWORDS)


def _has_new_customer_info(reader_ci: Optional[CustomerInfo], state_ci: CustomerInfo) -> bool:
    """True ONLY if Reader extracted new/changed customer info not already stored in SessionState."""
    if not reader_ci:
        return False
    for fld in ("full_name", "phone", "address"):
        new_v = (getattr(reader_ci, fld, None) or "").strip()
        old_v = (getattr(state_ci, fld, None) or "").strip()
        if new_v and new_v != old_v:
            return True
    return False


def _resolve_secondary_answers(secondary_intents: Sequence[str]) -> List[str]:
    """Answer secondary questions (e.g., 'هتوصل امتى') honestly from company_facts.yaml."""
    if not secondary_intents:
        return []
    facts = load_company_facts()
    answers: List[str] = []
    seen: Set[str] = set()
    for raw in secondary_intents:
        tag = str(raw or "").lower().strip()
        if tag in ("shipping_time", "shipping", "delivery_time", "delivery") and "shipping" not in seen:
            seen.add("shipping")
            answers.append(
                "وبالنسبة للتوصيل: الموقف أسرع وبيوصل في نفس اليوم، وشركة الشحن خلال يوم ليومين (وتكلفة الشحن وميعاد الخروج بيأكدهم فريق المبيعات وقت تأكيد الأوردر)."
            )
        elif tag in ("location", "address", "hours") and "location" not in seen:
            seen.add("location")
            c = facts.get("company") or {}
            answers.append(f"عنواننا: {c.get('address_ar', '')} ومواعيدنا {c.get('working_hours_ar', '')}")
        elif tag in ("payment", "payment_methods") and "payment" not in seen:
            seen.add("payment")
            answers.append("الدفع قبل الشحن عن طريق إنستا باي أو فودافون كاش أو اتصالات كاش (المحفظة عليها 1% رسوم).")
    return answers


def _compute_state_diff(before: SessionState, after: SessionState) -> Dict[str, Any]:
    diff: Dict[str, Any] = {}
    if before.active_intent != after.active_intent:
        diff["active_intent"] = {"from": before.active_intent, "to": after.active_intent}
    b_specs = before.confirmed_specs.model_dump(exclude_none=True) if before.confirmed_specs else None
    a_specs = after.confirmed_specs.model_dump(exclude_none=True) if after.confirmed_specs else None
    if b_specs != a_specs:
        diff["confirmed_specs"] = {"from": b_specs, "to": a_specs}
    if before.pending_question_fields != after.pending_question_fields:
        diff["pending_question_fields"] = {
            "from": before.pending_question_fields,
            "to": after.pending_question_fields,
        }
    b_skus = [p.sku for p in before.displayed_products]
    a_skus = [p.sku for p in after.displayed_products]
    if b_skus != a_skus:
        diff["displayed_skus"] = {"from": b_skus, "to": a_skus}
    return diff


def _format_cart_item_label(prod: DisplayedProduct) -> str:
    """Build a concise, customer-facing Arabic label for a quotation cart item (zero internal SKU codes)."""
    fam = str(prod.family_code or "").upper()
    name_u = str(prod.item_name or "").upper()
    er_s = prod.specs.get("er_series") or _extract_er_series(prod.item_name or "")
    if fam in TOOL_HOLDING_FAMILIES:
        lbl = prod.family_name_ar or FAMILY_SHORT_AR.get(fam, fam)
        if er_s and str(er_s).upper() not in lbl.upper():
            lbl = f"{lbl} {str(er_s).upper()}"
        if fam == "COLLET" and prod.specs.get("shank_d_mm") is not None:
            lbl += f" مقاس {_fmt_num(prod.specs.get('shank_d_mm'))} مم"
        if fam == "NUT":
            if "-HN" in name_u and "سداس" not in lbl:
                lbl += " سداسية"
            elif "-SN" in name_u and "دائر" not in lbl:
                lbl += " دائرية"
        if "0.008" in name_u and "0.008" not in lbl:
            lbl += " دقة 0.008"
        return lbl.strip()

    ced_s = _fmt_num(prod.specs.get("ced_mm"))
    sh_s = _fmt_num(prod.specs.get("shank_d_mm"))
    cel_s = _fmt_num(prod.specs.get("cel_mm"))
    lbl = f"{prod.family_name_ar}"
    if ced_s:
        lbl += f" {ced_s} مم"
    if sh_s:
        lbl += f" كعب {sh_s}"
    if cel_s:
        lbl += f" سلاح {cel_s}"
    return lbl.strip()


def _upsert_cart_item(
    state: SessionState,
    prod: Optional[DisplayedProduct],
    qty: int,
) -> Optional[CartItem]:
    """
    SKU-keyed cumulative ledger upsert for SessionState.quotation_cart:
    - If SKU already exists in cart, update qty & line_total IN PLACE (no duplicate rows).
    - If SKU is new, append it WITHOUT wiping previously confirmed SKUs.
    """
    if prod is None or qty is None or int(qty) <= 0:
        return None
    sku_u = str(prod.sku or "").strip().upper()
    if not sku_u:
        return None
    unit_p = float(prod.price_egp or 0.0)
    for existing in state.quotation_cart:
        if existing.sku.strip().upper() == sku_u:
            existing.qty = int(qty)
            if unit_p > 0:
                existing.unit_price = unit_p
            existing.line_total = round(existing.qty * existing.unit_price, 2)
            return existing
    new_item = CartItem(
        sku=prod.sku,
        item_name=prod.item_name,
        label_ar=_format_cart_item_label(prod),
        qty=int(qty),
        unit_price=unit_p,
        line_total=round(int(qty) * unit_p, 2),
    )
    state.quotation_cart.append(new_item)
    return new_item


def _infer_isolated_qty_for_product(
    prod: DisplayedProduct,
    message: str,
    guarded_out: ReaderOutput,
    existing_cart: Sequence[CartItem],
    *,
    is_additive: bool,
) -> Optional[int]:
    """
    Strict Quantity Isolation Guard: determine the quantity belonging ONLY to `prod`,
    NEVER borrowing another item's quantity (e.g., never turn 1x ER32 nut into 3x,
    and never borrow 4x aluminum bits onto 1x ER25 spanner or 1x cladding bit).
    """
    norm = normalize_digits(message or "").lower()
    prod_fam = str(prod.family_code or "").upper()
    is_th = prod_fam in TOOL_HOLDING_FAMILIES
    existing_qtys = {c.qty for c in existing_cart}

    if is_additive:
        if prod_fam == "SPANNER" and any(w in norm for w in ("المفتاح", "مفتاح ربط", "مفتاح صامول")):
            m_sp = re.search(r"(\d+)\s*(?:مفتاح|مفاتيح)", norm)
            return int(m_sp.group(1)) if m_sp else 1
        if prod_fam == "NUT" and any(w in norm for w in ("الصامولة", "الصاموله", "صامولة", "صاموله")):
            m_n = re.search(r"(\d+)\s*(?:صامول|صواميل)", norm)
            return int(m_n.group(1)) if m_n else 1
        if prod_fam == "COLLET" and any(w in norm for w in ("الكولت", "كولت")):
            m_c = re.search(r"(\d+)\s*(?:كولت|كواليت)", norm)
            return int(m_c.group(1)) if m_c else 1
        if any(w in norm for w in ("واحدة منها", "واحده منها", "ضيف واحدة", "ضيف واحده", "قطعة واحدة", "قطعه واحده")):
            return 1
        if prod_fam in ("ALV", "V") and ("كلادينج" in norm or "الكلادينج" in norm):
            m_cl = re.search(r"(\d+)\s*(?:بنط[ةه]?\s*(?:ال)?كلادينج|كلادينج)", norm)
            if m_cl:
                return int(m_cl.group(1))
            return 1

    # Check if an explicit RequestedItemSpec matches this product's family with its own quantity
    for it in guarded_out.items:
        it_fam = str(it.family_code or "").upper()
        if it_fam and (it_fam == prod_fam or prod_fam in FAMILY_COMPATIBILITY.get(it_fam, {it_fam})):
            if it.quantity and it.quantity > 0:
                if is_additive and is_th and it.quantity in existing_qtys and not re.search(
                    rf"\b{it.quantity}\s*(?:كولت|صامول|مفتاح|تطويل)", norm
                ):
                    return 1
                return int(it.quantity)

    if is_additive:
        return 1

    if guarded_out.quantity and guarded_out.quantity > 0:
        if is_th and existing_cart and not re.search(
            rf"\b{guarded_out.quantity}\s*(?:كولت|صامول|مفتاح|تطويل)", norm
        ):
            return 1
        return int(guarded_out.quantity)
    return None


def _is_cart_item_targeted_for_qty_update(
    cart_item: CartItem,
    message: str,
    guarded_out: ReaderOutput,
    cat_by_sku: Dict[str, Dict[str, Any]],
) -> bool:
    """
    True ONLY when the turn's quantity clearly targets `cart_item`'s family/SKU
    (Strict Quantity Isolation Guard: prevents '3 بنط' from updating an ER32 NUT!).
    """
    norm = normalize_digits(message or "").lower()
    c_fam = str((cat_by_sku.get(cart_item.sku.upper()) or {}).get("family_code") or "").upper()
    if c_fam in TOOL_HOLDING_FAMILIES:
        if c_fam == "NUT":
            return any(w in norm for w in ("صامول", "صواميل"))
        if c_fam == "COLLET":
            return any(w in norm for w in ("كولت", "كواليت"))
        if c_fam == "SPANNER":
            return any(w in norm for w in ("مفتاح", "مفاتيح"))
        if c_fam == "EXT_HOLDER":
            return "تطويل" in norm
        return False

    if any(w in norm for w in ("كلادينج", "الكلادينج")) and c_fam not in ("ALV", "V"):
        return False
    req_fams = {str(it.family_code or "").upper() for it in guarded_out.items if it.family_code}
    if req_fams and all(rf in TOOL_HOLDING_FAMILIES for rf in req_fams):
        return False
    return True


class CoreEngine:
    """Full 3-Stage Pipeline Engine (Phase 1 Core + Phase 2 State, Resolver, Grouping, Fast-Path, Writer, Telemetry)."""

    def __init__(
        self,
        reader: Optional[AIReader] = None,
        matcher: Optional[SoftCatalogMatcher] = None,
        erp_client: Optional[ERPNextReadOnlyClient] = None,
        telemetry: Optional[TelemetryStore] = None,
        writer: Optional[Any] = None,
    ) -> None:
        self.reader = reader or AIReader()
        self.matcher = matcher or SoftCatalogMatcher()
        self.erp = erp_client or ERPNextReadOnlyClient()
        self.telemetry = telemetry or TelemetryStore()
        self._writer = writer

    @property
    def writer(self):
        if self._writer is None:
            from src.writer import EgyptianWriter

            self._writer = EgyptianWriter()
        return self._writer

    def match_specs_with_live_erp(
        self,
        specs: Sequence[RequestedItemSpec],
        *,
        is_direct_exact_ask: bool = False,
        max_display_per_group: int = 6,
    ) -> Tuple[List[ItemMatchGroup], Optional[str], float]:
        """Run Soft Matcher + batched Live ERPNext lookup + application-safe zero-stock & shortfall policies."""
        raw_groups: List[Tuple[RequestedItemSpec, List[CandidateItem]]] = []
        all_skus: List[str] = []
        for sp in specs:
            req_depth = sp.board_thickness_mm if sp.board_thickness_mm is not None else sp.cel_mm
            is_th_er = bool(sp.er_series or str(sp.family_code or "").upper() in TOOL_HOLDING_FAMILIES)
            fetch_k = 30 if (is_th_er or (sp.ced_mm is None and req_depth is not None and float(req_depth) >= 12.0)) else 15
            cands = self.matcher.search(sp, top_k=fetch_k)
            raw_groups.append((sp, cands))
            all_skus.extend(c.item_code for c in cands)

        if not all_skus:
            return [ItemMatchGroup(requested=sp) for sp in specs], None, 0.0

        live_map, erp_error, erp_ms = self.erp.fetch_items_live(all_skus)

        groups: List[ItemMatchGroup] = []
        for sp, cands in raw_groups:
            if erp_error:
                groups.append(ItemMatchGroup(requested=sp, erp_error=erp_error))
                continue

            enriched = [c.model_copy(update={"live": live_map.get(c.item_code)}) for c in cands]
            in_stock_cands = [c for c in enriched if c.live and c.live.in_stock]
            if sp.sort_preference == "cheapest":
                in_stock_cands.sort(
                    key=lambda c: (
                        c.live.price_egp if (c.live and c.live.price_egp is not None) else 1e9,
                        -c.score,
                    )
                )

            exact_spec_ask = bool(
                sp.exact_sku
                or (
                    sp.ced_mm is not None
                    and sp.shank_d_mm is not None
                    and (sp.cel_mm is not None or sp.oal_mm is not None)
                )
            )
            top_cand = enriched[0] if enriched else None
            top_score = top_cand.score if top_cand else 0.0
            in_stock_top_tier = [c for c in in_stock_cands if c.score >= top_score - 1.0]

            # Application-safe alternative filtering:
            # If the top OOS item is a wood/carving family, never offer ALEM/ALV/M&G_TOOL as fallback!
            same_app_in_stock = [
                c for c in in_stock_cands if _is_specialty_allowed(sp, c.family_code)
            ]

            # Precedence #4a: Strict ER series filtering for tool-holding families (ER20 never silently returns ER32)
            if sp.er_series:
                req_er = str(sp.er_series).upper()
                exact_er_cands = [
                    c for c in same_app_in_stock if str(c.er_series or "").upper() == req_er
                ]
                if exact_er_cands:
                    same_app_in_stock = exact_er_cands

            # Precedence #4a2: Strict metric/inch shank separation (3 != 3.175, 6 != 6.35, 12 != 12.7)
            if (
                sp.shank_d_mm is not None
                and sp.field_sources.get("shank_d_mm", "explicit") == "explicit"
            ):
                exact_shank_cands = [
                    c
                    for c in same_app_in_stock
                    if c.shank_d_mm is not None and abs(float(c.shank_d_mm) - float(sp.shank_d_mm)) < 0.05
                ]
                if exact_shank_cands:
                    same_app_in_stock = exact_shank_cands

            # Precedence #4b: Min-CEL depth coverage filter (filter out shorter CELs when sufficient CEL exists)
            req_depth = sp.board_thickness_mm if sp.board_thickness_mm is not None else sp.cel_mm
            if req_depth is not None and float(req_depth) > 0:
                sufficient_cel = [
                    c
                    for c in same_app_in_stock
                    if c.cel_mm is not None and float(c.cel_mm) >= float(req_depth) - 0.05
                ]
                if sufficient_cel:
                    same_app_in_stock = sufficient_cel

            # Deep-cut rigidity ordering: when ced_mm is unspecified and depth >= 15 mm, rank stiffer larger diameters first
            if (
                sp.ced_mm is None
                and req_depth is not None
                and float(req_depth) >= 15.0
                and sp.sort_preference is None
            ):
                same_app_in_stock.sort(
                    key=lambda c: (
                        -(float(c.ced_mm) if c.ced_mm is not None else 0.0),
                        -c.score,
                        float(c.cel_mm) if c.cel_mm is not None else 999.0,
                    )
                )

            req_qty = sp.quantity
            best_avail = max((c.live.unreserved_stock for c in same_app_in_stock if c.live), default=0.0)
            shortfall = bool(req_qty is not None and 0.0 < best_avail < float(req_qty))

            if exact_spec_ask and top_cand and top_cand.live and not top_cand.live.in_stock and not in_stock_top_tier:
                groups.append(
                    ItemMatchGroup(
                        requested=sp,
                        candidates=[],
                        out_of_stock=True,
                        exact_out_of_stock=True,
                        out_of_stock_requested_item=top_cand,
                        alternatives=same_app_in_stock[:3],
                        other_lengths_available=len(same_app_in_stock) > 3,
                        stock_shortfall=shortfall,
                        requested_qty=req_qty,
                        available_qty=best_avail if best_avail > 0 else 0.0,
                    )
                )
            else:
                # Hide zero-stock items from recommendations
                shown = same_app_in_stock[:max_display_per_group]
                all_oos = len(enriched) > 0 and len(shown) == 0
                groups.append(
                    ItemMatchGroup(
                        requested=sp,
                        candidates=shown,
                        out_of_stock=all_oos,
                        exact_out_of_stock=all_oos,
                        out_of_stock_requested_item=(top_cand if all_oos else None),
                        alternatives=[],
                        other_lengths_available=len(same_app_in_stock) > max_display_per_group,
                        stock_shortfall=shortfall,
                        requested_qty=req_qty,
                        available_qty=best_avail if best_avail > 0 else 0.0,
                    )
                )

        return groups, erp_error, erp_ms

    def process_turn(
        self,
        message: str,
        *,
        state: Optional[SessionState] = None,
        recent_turns: Optional[List[Dict[str, str]]] = None,
    ) -> Tuple[MatchResult, SessionState]:
        """Phase-1 compatible Stage 1 + Stage 2 entrypoint."""
        cur_state = state.model_copy(deep=True) if state is not None else SessionState()
        turns_for_reader = recent_turns if recent_turns is not None else cur_state.recent_turns

        reader_out, reader_ms, reader_usage = self.reader.read_with_usage(
            message, state=cur_state, recent_turns=turns_for_reader
        )
        if reader_out.llm_error:
            return (
                MatchResult(
                    reader_output=reader_out,
                    llm_error=reader_out.llm_error,
                    reader_latency_ms=reader_ms,
                    reader_usage=reader_usage,
                ),
                cur_state,
            )

        cust_msgs = [t.get("content", "") for t in turns_for_reader if t.get("role") == "user"]
        cust_msgs.append(message)

        guarded_out, stripped, normalized = apply_number_and_unit_guard(
            reader_out, cust_msgs, state=cur_state
        )

        cur_state.recent_turns.append({"role": "user", "content": message})
        if not guarded_out.topic_switch:
            cur_state.active_intent = guarded_out.intent
            if guarded_out.items:
                cur_state.confirmed_specs = guarded_out.items[0].model_copy(deep=True)

        groups: List[ItemMatchGroup] = []
        erp_error: Optional[str] = None
        erp_ms = 0.0
        if guarded_out.intent in ("direct_product", "product_followup", "recommendation_incomplete") and guarded_out.items:
            groups, erp_error, erp_ms = self.match_specs_with_live_erp(
                guarded_out.items,
                is_direct_exact_ask=(guarded_out.intent == "direct_product"),
            )

        return (
            MatchResult(
                reader_output=guarded_out,
                stripped_hallucinated_numbers=stripped,
                normalized_units=normalized,
                groups=groups,
                erp_error=erp_error,
                reader_latency_ms=reader_ms,
                erp_latency_ms=erp_ms,
                reader_usage=reader_usage,
            ),
            cur_state,
        )

    def _handle_explicit_sku_request(self, state: SessionState) -> Optional[DialogDecision]:
        """
        Fix #3: Fast-Path for explicit SKU request ("ممكن كود البنطة").
        Returns exact verified item_code + item_name from last_created_quotation,
        last_resolved_product, quotation_cart, or displayed_products.
        """
        entries: List[Tuple[str, str, str]] = []  # (sku, item_name, label_ar)
        if state.last_created_quotation and state.last_created_quotation.get("items"):
            for it in state.last_created_quotation["items"]:
                entries.append((str(it["sku"]), str(it["item_name"]), str(it.get("label_ar") or "")))
        elif state.last_resolved_product:
            p = state.last_resolved_product
            entries.append((p.sku, p.item_name, p.family_name_ar))
        elif state.quotation_cart:
            for it in state.quotation_cart:
                entries.append((it.sku, it.item_name, it.label_ar))
        elif state.displayed_products:
            src = state.displayed_products[:1] if len(state.displayed_products) == 1 else state.displayed_products[:3]
            for p in src:
                entries.append((p.sku, p.item_name, p.family_name_ar))

        if not entries:
            return None

        lines: List[str] = []
        v_skus: List[str] = []
        for sku, item_name, lbl in entries:
            v_skus.append(sku)
            prefix = f"{lbl} — " if lbl else ""
            lines.append(f"- {prefix}كود الصنف: `{sku}` ({item_name})")

        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="explicit_sku_request_fast_path",
            fast_path=True,
            fast_path_bubbles=["\n".join(lines) + "\nتحب أساعدك في حاجة تانية؟"],
            verified_skus=v_skus,
        )

    def _handle_quotation_workflow(
        self,
        message: str,
        guarded_out: ReaderOutput,
        state: SessionState,
        secondary_answers: List[str],
        dry_run_erp_writes: Optional[bool] = None,
    ) -> DialogDecision:
        """
        Phase 4 Controlled Draft Quotation Workflow (100% deterministic Python totals & ERP writes):
        - Cumulative SKU-keyed quotation_cart ledger across turns (never drops confirmed items or mixes quantities!)
        - Collects missing customer_info (full_name, phone, address) in 1 message
        - Shows concise Draft Summary + Python grand total + secondary answers + explicit confirmation ask
        - Creates ERPNext Draft ONLY (docstatus = 0) AFTER explicit confirmation with SessionState idempotency
        """
        # 1. Idempotency Guard: ONLY when post_quotation & bare affirmative right after creation!
        if state.created_quotation_id and state.commercial_stage == "post_quotation" and _is_bare_affirmative(message):
            last_q = state.last_created_quotation or {}
            grand = float(last_q.get("grand_total_egp") or 0.0)
            q_items = last_q.get("items") or []
            extra = ("\n" + " ".join(secondary_answers)) if secondary_answers else ""
            return DialogDecision(
                action="fast_path_reply",
                dialog_rule_fired="quotation_draft_idempotent_reuse",
                fast_path=True,
                fast_path_bubbles=[
                    f"عرض السعر اتسجل فعلاً برقم *{state.created_quotation_id}* (مسودة) بإجمالي {_fmt_num(grand)} ج.م.{extra}\nفريق المبيعات هيتواصل معاك للتأكيد والشحن."
                ],
                verified_prices=[float(it.get("unit_price") or 0.0) for it in q_items] + [grand],
                verified_skus=[str(it.get("sku")) for it in q_items if it.get("sku")],
                secondary_answers_ar=secondary_answers,
                quotation_draft_result={
                    "quotation_id": state.created_quotation_id,
                    "docstatus": 0,
                    "reused": True,
                    "grand_total_egp": grand,
                },
            )

        # 2. Cumulative SKU-Keyed Quotation Cart Resolution & Merge (Strict Quantity Isolation Guard)
        cat_by_sku = load_catalog_by_sku()
        is_additive = _has_additive_cart_cue(message)
        qty_override = guarded_out.quantity
        matched_disp, _ = resolve_displayed_references(
            guarded_out, state.displayed_products, message=message
        )

        if not state.quotation_cart:
            if len(matched_disp) == 1:
                m_qty = (
                    _infer_isolated_qty_for_product(
                        matched_disp[0], message, guarded_out, state.quotation_cart, is_additive=is_additive
                    )
                    or state.last_confirmed_qty
                )
                if m_qty and m_qty > 0:
                    _upsert_cart_item(state, matched_disp[0], int(m_qty))
                    state.last_resolved_product = matched_disp[0]
                    state.last_confirmed_qty = int(m_qty)
            elif len(matched_disp) >= 2 and len({p.family_code for p in matched_disp}) == len(matched_disp):
                for mp in matched_disp:
                    mp_qty = _infer_isolated_qty_for_product(
                        mp, message, guarded_out, state.quotation_cart, is_additive=is_additive
                    )
                    if not mp_qty:
                        mp_qty = (
                            state.last_confirmed_qty
                            if (str(mp.family_code or "").upper() not in TOOL_HOLDING_FAMILIES and state.last_confirmed_qty)
                            else 1
                        )
                    _upsert_cart_item(state, mp, int(mp_qty))
            else:
                src_prod = state.last_resolved_product or (
                    state.displayed_products[0] if len(state.displayed_products) == 1 else None
                )
                qty = qty_override or state.last_confirmed_qty
                if src_prod and qty and qty > 0:
                    _upsert_cart_item(state, src_prod, int(qty))
        else:
            # Cart is ALREADY non-empty: preserve every existing SKU, add any newly referenced/displayed SKU(s),
            # and NEVER overwrite an unrelated SKU's quantity!
            cart_skus = {c.sku.strip().upper() for c in state.quotation_cart}
            cart_fams = {
                str((cat_by_sku.get(c.sku.upper()) or {}).get("family_code") or "").upper()
                for c in state.quotation_cart
            }
            new_prods: List[DisplayedProduct] = [
                p for p in matched_disp if p.sku.strip().upper() not in cart_skus
            ]
            if not new_prods and is_additive and state.displayed_products:
                unadded_disp = [
                    p
                    for p in state.displayed_products
                    if p.sku.strip().upper() not in cart_skus
                    and str(p.family_code or "").upper() not in cart_fams
                ]
                if len(unadded_disp) == 1:
                    new_prods = unadded_disp
                elif len(unadded_disp) >= 2:
                    det_th = _detect_all_tool_holding_families(message)
                    req_new_fams = {
                        str(it.family_code or "").upper()
                        for it in guarded_out.items
                        if it.family_code and str(it.family_code).upper() not in cart_fams
                    } | (det_th - cart_fams)
                    for rf in req_new_fams:
                        cands_rf = [p for p in unadded_disp if str(p.family_code or "").upper() == rf]
                        if len(cands_rf) == 1:
                            new_prods.append(cands_rf[0])

            # Live ERP fallback ONLY if an additive quotation turn explicitly names a new item family
            # not present in cart OR displayed_products (and has enough spec to resolve uniquely).
            if not new_prods and is_additive and guarded_out.items:
                missing_specs = [
                    it
                    for it in guarded_out.items
                    if it.family_code
                    and str(it.family_code).upper() not in cart_fams
                    and not any(
                        str(p.family_code or "").upper() == str(it.family_code).upper()
                        for p in state.displayed_products
                    )
                    and (
                        it.er_series is not None
                        or it.ced_mm is not None
                        or it.exact_sku is not None
                        or it.angle_deg is not None
                    )
                ]
                if missing_specs:
                    add_groups, add_err, _ = self.match_specs_with_live_erp(
                        missing_specs, is_direct_exact_ask=True
                    )
                    if not add_err and add_groups:
                        _, add_disp, _, _, _ = group_candidates(add_groups)
                        by_fam: Dict[str, List[DisplayedProduct]] = {}
                        for ap in add_disp:
                            if ap.sku.strip().upper() not in cart_skus:
                                by_fam.setdefault(str(ap.family_code or "").upper(), []).append(ap)
                        for _fk, flist in by_fam.items():
                            if len(flist) == 1:
                                new_prods.append(flist[0])

            added_any_new = False
            for np in new_prods:
                np_qty = (
                    _infer_isolated_qty_for_product(
                        np, message, guarded_out, state.quotation_cart, is_additive=True
                    )
                    or 1
                )
                if _upsert_cart_item(state, np, int(np_qty)) is not None:
                    added_any_new = True
                    cart_skus.add(np.sku.strip().upper())

            # Update quantity of an existing cart SKU ONLY when explicitly targeting that same SKU/family
            if (
                not added_any_new
                and not is_additive
                and qty_override
                and qty_override > 0
                and len(state.quotation_cart) == 1
                and _is_cart_item_targeted_for_qty_update(
                    state.quotation_cart[0], message, guarded_out, cat_by_sku
                )
            ):
                it0_c = state.quotation_cart[0]
                it0_c.qty = int(qty_override)
                it0_c.line_total = round(it0_c.qty * it0_c.unit_price, 2)
            elif (
                not added_any_new
                and not is_additive
                and qty_override
                and qty_override > 0
                and len(matched_disp) == 1
                and matched_disp[0].sku.strip().upper() in cart_skus
            ):
                _upsert_cart_item(state, matched_disp[0], int(qty_override))

        # 3. Merge newly provided customer_info
        if guarded_out.customer_info:
            ci = guarded_out.customer_info
            if ci.full_name and ci.full_name.strip():
                state.customer_info.full_name = ci.full_name.strip()
            if ci.phone and ci.phone.strip():
                norm_p = self.erp.normalize_egyptian_phone(ci.phone) or ci.phone.strip()
                state.customer_info.phone = norm_p
            if ci.address and ci.address.strip():
                state.customer_info.address = ci.address.strip()

        state.commercial_stage = "quotation_draft"
        v_prices = [c.unit_price for c in state.quotation_cart] + [c.line_total for c in state.quotation_cart]
        grand_total = round(sum(c.line_total for c in state.quotation_cart), 2)
        if state.quotation_cart:
            v_prices.append(grand_total)
        v_skus = [c.sku for c in state.quotation_cart]

        # 4. Explicit confirmation received on Draft Summary -> create Draft-only ERPNext Quotation!
        if (
            state.pending_quotation_confirmation
            and guarded_out.affirms_previous
            and state.quotation_cart
            and state.customer_info.is_complete()
        ):
            res = self.erp.create_draft_quotation(
                cart=state.quotation_cart,
                customer=state.customer_info,
                dry_run=dry_run_erp_writes,
            )
            if res.get("erp_error"):
                return DialogDecision(
                    action="infra_error",
                    dialog_rule_fired="quotation_draft_erp_error",
                    fast_path=True,
                    fast_path_bubbles=[
                        "معلش يا هندسة حصل عطل مؤقت في تسجيل عرض السعر على السيستم، جرب تأكد تاني بعد لحظة وهسجلهولك فوراً."
                    ],
                    error_message_ar=res["erp_error"],
                    quotation_draft_result=res,
                )
            q_id = res["quotation_id"]
            state.created_quotation_id = q_id
            state.pending_quotation_confirmation = False
            state.last_created_quotation = {
                "quotation_id": q_id,
                "grand_total_egp": grand_total,
                "items": [c.model_dump() for c in state.quotation_cart],
                "customer_info": state.customer_info.model_dump(exclude_none=True),
            }
            state.quotation_cart = []
            state.last_resolved_product = None
            state.last_confirmed_qty = None
            state.confirmed_specs = None
            state.pending_question_fields = []
            state.pending_spec_field = None
            state.last_asked_missing_sig = None
            state.troubleshooting_turns = 0
            state.wants_finishing = False
            state.commercial_stage = "post_quotation"
            dry_tag = " (تجريبي)" if res.get("dry_run") else ""
            extra = ("\n" + " ".join(secondary_answers)) if secondary_answers else ""
            return DialogDecision(
                action="fast_path_reply",
                dialog_rule_fired="quotation_draft_created",
                fast_path=True,
                fast_path_bubbles=[
                    f"تم تسجيل عرض السعر بنجاح كمسودة{dry_tag} برقم *{q_id}* بإجمالي *{_fmt_num(grand_total)} ج.م*.{extra}\nالدفع قبل الشحن (إنستا باي أو فودافون كاش أو اتصالات كاش)، وفريق المبيعات هيتواصل معاك لتأكيد الشحن والدفع."
                ],
                verified_prices=v_prices,
                verified_skus=v_skus,
                secondary_answers_ar=secondary_answers,
                quotation_draft_result=res,
            )

        # 5. If cart is still empty, ask ONLY for missing product/qty (never re-ask complete customer_info!)
        if not state.quotation_cart:
            extra = ("\n" + " ".join(secondary_answers)) if secondary_answers else ""
            if state.customer_info.is_complete():
                prompt_msg = f"أنهي بنطة فيهم اللي محتاجها عشان أجهزلك عرض السعر؟{extra}"
            else:
                missing_cust = state.customer_info.missing_fields_ar()
                missing_str = "، ".join(missing_cust)
                prompt_msg = f"أكيد يا هندسة، قولي محتاج أنهي بنطة فيهم وكمية كام مع: {missing_str}؟{extra}"
            return DialogDecision(
                action="fast_path_reply",
                dialog_rule_fired="quotation_missing_cart_items",
                fast_path=True,
                fast_path_bubbles=[prompt_msg],
                secondary_answers_ar=secondary_answers,
            )

        # 6. If customer info is incomplete, ask ONLY for missing fields (NEVER re-ask confirmed qty!)
        missing_cust = state.customer_info.missing_fields_ar()
        if missing_cust:
            missing_str = "، ".join(missing_cust)
            extra = ("\n" + " ".join(secondary_answers)) if secondary_answers else ""
            return DialogDecision(
                action="fast_path_reply",
                dialog_rule_fired="quotation_collect_customer_info",
                fast_path=True,
                fast_path_bubbles=[
                    f"تمام يا هندسة، عشان أجهزلك عرض السعر ابعتلي بس: {missing_str}.{extra}"
                ],
                verified_prices=v_prices,
                verified_skus=v_skus,
                secondary_answers_ar=secondary_answers,
            )

        # 7. Cart + Customer Info complete -> show concise Draft Summary & require explicit confirmation!
        state.pending_quotation_confirmation = True
        item_lines = [
            f"- {c.label_ar}: {c.qty} × {_fmt_num(c.unit_price)} = {_fmt_num(c.line_total)} ج.م"
            for c in state.quotation_cart
        ]
        summary_bubble = (
            f"*ملخص عرض السعر:*\n"
            f"الاسم: {state.customer_info.full_name}\n"
            f"الموبايل: {state.customer_info.phone}\n"
            f"العنوان: {state.customer_info.address}\n"
            + "\n".join(item_lines)
            + f"\n*الإجمالي: {_fmt_num(grand_total)} ج.م*"
        )
        confirm_parts = []
        if secondary_answers:
            confirm_parts.extend(secondary_answers)
        confirm_parts.append("أأكدلك عرض السعر بالبيانات دي؟")
        return DialogDecision(
            action="fast_path_reply",
            dialog_rule_fired="quotation_draft_summary_confirm",
            fast_path=True,
            fast_path_bubbles=[summary_bubble, "\n".join(confirm_parts)],
            verified_prices=v_prices,
            verified_skus=v_skus,
            secondary_answers_ar=secondary_answers,
        )

    def _handle_profile_index_turn(
        self,
        *,
        message: str,
        items: Sequence[RequestedItemSpec],
        guarded_out: ReaderOutput,
        state: SessionState,
        target_group: Optional[str],
        is_broad: bool,
        already_confirmed: Dict[str, Any],
        secondary_answers: List[str],
    ) -> Optional[Tuple[DialogDecision, List[ItemMatchGroup], Optional[str], float]]:
        """
        Deterministic Profile / Decorative / V-Engraving Visual Index Matcher (`data/profile_index.json`).
        - Broad asks (no shape/width/shank): clarifies shape/photo + shank with `active_skill="profile_bits"`,
          ZERO random SKU dump.
        - Specific asks: scores against `data/profile_index.json`, checks live ERPNext stock/prices (hiding
          0-stock items), returns top 2–4 matches, populates `displayed_products` with `drawing_path` +
          `image_url`, and attaches dual visual assets (`profile_drawing` + `erp_photo`).
        """
        if is_broad:
            state.pending_question_fields = ["profile_shape", "shank_d_mm"]
            state.pending_spec_field = None
            return (
                DialogDecision(
                    action="profile_broad_clarify",
                    dialog_rule_fired="profile_broad_clarify_writer",
                    fast_path=False,
                    grouped_variants=[],
                    missing_fields=["profile_shape", "shank_d_mm"],
                    already_confirmed_specs=already_confirmed,
                    active_skill="profile_bits",
                    followup_context={
                        "is_broad_profile_ask": True,
                        "no_product_dump": True,
                        "ask_shape_photo_and_shank_ar": (
                            "الطلب عام بدون تحديد شكل الحلية أو المقاس. اذكر المجموعات باختصار واسأل في سؤال واحد فقط "
                            "عن شكل الحلية المطلوب (أو يبعت صورة للشكل/الضلفة) ومقاس الكولت/الكعب عنده (8 أو 12 أو 12.7 مم) بدون عرض منتجات عشوائية."
                        ),
                    },
                    secondary_answers_ar=secondary_answers,
                ),
                [],
                None,
                0.0,
            )

        index_rows = load_profile_index()
        if not index_rows:
            return None

        item = items[0] if items else RequestedItemSpec()
        norm_msg = _norm_ar_profile(message)

        req_ced = float(item.ced_mm) if item.ced_mm is not None else None
        req_shank = float(item.shank_d_mm) if item.shank_d_mm is not None else None
        req_cel = float(item.cel_mm) if item.cel_mm is not None else None
        v_angle = _extract_profile_v_angle(message, item)

        # Fallback explicit-text parsing ONLY for numbers explicitly present in message
        if req_shank is None:
            m_sh = re.search(r"كعب\s*(\d+(?:\.\d+)?)", norm_msg)
            if m_sh:
                req_shank = float(m_sh.group(1))
        if req_ced is None:
            m_ced = re.search(r"(?:قطر|مقاس)\s*(\d+(?:\.\d+)?)", norm_msg)
            if m_ced:
                cand_ced = float(m_ced.group(1))
                if req_shank is None or abs(cand_ced - req_shank) > 1e-4 or norm_msg.count(_fmt_num(cand_ced)) >= 2:
                    req_ced = cand_ced

        pool = list(index_rows)
        if target_group:
            grp_pool = [r for r in pool if r.get("catalog_group") == target_group]
            if grp_pool:
                pool = grp_pool

        exact_spec_unavailable: List[Dict[str, Any]] = []

        if v_angle is not None:
            ang_str = _fmt_num(v_angle)
            ang_pool = [
                r
                for r in pool
                if f"زاوية {ang_str}" in (r.get("arabic_shape_tags") or [])
                or re.search(rf"\bV{re.escape(ang_str)}(?:/|\b|-)", str(r.get("item_name") or ""), re.I)
            ]
            if ang_pool:
                pool = ang_pool

        if req_shank is not None:
            sh_pool = [
                r
                for r in pool
                if r.get("shank_d_mm") is not None and abs(float(r["shank_d_mm"]) - req_shank) < 0.05
            ]
            if sh_pool:
                pool = sh_pool
            else:
                exact_spec_unavailable.append(
                    {
                        "field": "shank_d_mm",
                        "requested_value": req_shank,
                        "message_ar": f"كعب {_fmt_num(req_shank)} مم غير متاح في المجموعة دي، وأقرب الكعوب المتاحة:",
                    }
                )

        # Tokenize normalized query for shape-tag overlap scoring
        q_tokens = {tok for tok in re.findall(r"[a-z0-9\u0600-\u06ff]+", norm_msg) if len(tok) >= 2}
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for r in pool:
            sc = 0.0
            tags = r.get("arabic_shape_tags") or []
            desc_norm = _norm_ar_profile(str(r.get("short_visual_desc_ar") or ""))
            for tg in tags:
                tg_norm = _norm_ar_profile(str(tg))
                if tg_norm and tg_norm in norm_msg:
                    sc += 20.0
                else:
                    tg_toks = {t for t in tg_norm.split() if len(t) >= 2}
                    overlap = len(tg_toks & q_tokens)
                    if overlap:
                        sc += 6.0 * overlap
            if desc_norm:
                desc_toks = {t for t in re.findall(r"[a-z0-9\u0600-\u06ff]+", desc_norm) if len(t) >= 3}
                sc += 1.5 * len(desc_toks & q_tokens)

            cw = r.get("cut_width_mm")
            ch = r.get("cut_height_mm")
            if req_ced is not None and cw is not None:
                diff = abs(float(cw) - req_ced)
                if diff < 0.1:
                    sc += 45.0
                elif diff <= 2.5:
                    sc += 15.0
                else:
                    sc -= min(15.0, diff * 0.5)
            if req_cel is not None and ch is not None:
                diff_h = abs(float(ch) - req_cel)
                if diff_h < 0.5:
                    sc += 15.0
            if cw is not None:
                sc += 2.0
            scored.append((sc, r))

        scored.sort(key=lambda pair: (-pair[0], float(pair[1].get("cut_width_mm") or 999.0), str(pair[1].get("item_code") or "")))
        top_pool = [r for _, r in scored[:16]]
        skus = [str(r["item_code"]) for r in top_pool]

        live_map, erp_err, erp_ms = self.erp.fetch_items_live(skus)
        if erp_err and not live_map:
            return (
                DialogDecision(
                    action="infra_error",
                    dialog_rule_fired="erp_error_honest_fallback",
                    fast_path=True,
                    fast_path_bubbles=[
                        "معلش يا هندسة سيستم المخزن والأسعار فيه عطل مؤقت حالياً، مش هقدر أأكد السعر أو التوفر دلوقتي. جرب تاني بعد دقيقتين."
                    ],
                    error_message_ar=erp_err,
                ),
                [],
                erp_err,
                erp_ms,
            )

        in_stock_rows: List[Tuple[Dict[str, Any], ERPItemLive]] = []
        for r in top_pool:
            sku = str(r["item_code"])
            lv = live_map.get(sku)
            if lv and lv.in_stock and lv.unreserved_stock > 0 and not lv.disabled:
                in_stock_rows.append((r, lv))

        if not in_stock_rows:
            return (
                DialogDecision(
                    action="out_of_stock_notice",
                    dialog_rule_fired="exact_out_of_stock_no_misleading_substitute",
                    out_of_stock_details=[
                        {
                            "requested": {
                                "profile_group": target_group,
                                "cut_width_mm": req_ced,
                                "shank_d_mm": req_shank,
                                "v_angle": v_angle,
                            },
                            "has_same_app_alternatives": False,
                        }
                    ],
                    exact_spec_unavailable=exact_spec_unavailable,
                    active_skill="profile_bits",
                    requested_qty=guarded_out.quantity,
                ),
                [],
                erp_err,
                erp_ms,
            )

        # If explicit cut width matched in-stock items, narrow to exact-width matches so we don't pad unrelated widths
        if req_ced is not None:
            exact_ced_in_stock = [
                (r, lv)
                for r, lv in in_stock_rows
                if r.get("cut_width_mm") is not None and abs(float(r["cut_width_mm"]) - req_ced) < 0.1
            ]
            if exact_ced_in_stock:
                in_stock_rows = exact_ced_in_stock
            else:
                exact_spec_unavailable.append(
                    {
                        "field": "ced_mm",
                        "requested_value": req_ced,
                        "message_ar": f"قطر {_fmt_num(req_ced)} مم غير متاح حالياً، وأقرب المقاسات المتاحة:",
                    }
                )

        picked = in_stock_rows[:4]

        grouped_lines: List[GroupedVariantLine] = []
        new_displayed: List[DisplayedProduct] = []
        v_prices: List[float] = []
        v_skus: List[str] = []
        r_stocks: List[float] = []
        dual_images: List[ImageAttachment] = []
        shortfalls: List[Dict[str, Any]] = []
        cat_by_sku = load_catalog_by_sku()
        has_wide_bit = False

        for pos, (rec, lv) in enumerate(picked, start=1):
            sku = str(rec["item_code"])
            fam = str(rec.get("family_code") or "PROFILE")
            cat_it = cat_by_sku.get(sku.upper()) or {}
            mat_code = str(cat_it.get("material_code") or "CW")
            cw = rec.get("cut_width_mm")
            ch = rec.get("cut_height_mm")
            sh = rec.get("shank_d_mm")
            if cw is not None and float(cw) >= 25.0:
                has_wide_bit = True

            desc_ar = str(rec.get("short_visual_desc_ar") or FAMILY_NAMES_AR.get(fam, "بنطة حلية")).strip()
            dim_parts = []
            if cw is not None:
                dim_parts.append(f"قطر {_fmt_num(cw)} مم")
            if sh is not None:
                dim_parts.append(f"كعب {_fmt_num(sh)} مم")
            if ch is not None:
                dim_parts.append(f"ارتفاع سلاح {_fmt_num(ch)} مم")
            dim_suffix = "، ".join(dim_parts)
            label_ar = desc_ar if (dim_suffix and dim_parts[0] in desc_ar) else (f"{desc_ar} ({dim_suffix})" if dim_suffix else desc_ar)

            erp_url = lv.image_url or rec.get("erp_image_url")
            d_path = rec.get("drawing_path")

            is_shortfall = bool(guarded_out.quantity and 0 < lv.unreserved_stock < guarded_out.quantity)
            if is_shortfall:
                shortfalls.append({"requested_qty": guarded_out.quantity, "available_qty": lv.unreserved_stock})

            variant_row = {
                "sku": sku,
                "cel_mm": ch,
                "oal_mm": rec.get("total_length_mm"),
                "price_egp": lv.price_egp,
                "available_qty": lv.unreserved_stock,
                "drawing_path": d_path,
                "erp_image_url": erp_url,
                "arabic_shape_tags": rec.get("arabic_shape_tags") or [],
            }
            grouped_lines.append(
                GroupedVariantLine(
                    group_label_ar=label_ar,
                    family_code=fam,
                    material_code=mat_code,
                    ced_mm=cw,
                    shank_d_mm=sh,
                    variants=[variant_row],
                    stock_shortfall=is_shortfall,
                    requested_qty=guarded_out.quantity,
                    max_available_qty=lv.unreserved_stock,
                )
            )
            new_displayed.append(
                DisplayedProduct(
                    position=pos,
                    sku=sku,
                    item_name=str(rec.get("item_name") or sku),
                    family_code=fam,
                    family_name_ar=desc_ar,
                    material_code=mat_code,
                    specs={
                        "ced_mm": cw,
                        "shank_d_mm": sh,
                        "cel_mm": ch,
                        "oal_mm": rec.get("total_length_mm"),
                        "catalog_group": rec.get("catalog_group"),
                    },
                    price_egp=lv.price_egp,
                    available_qty=lv.unreserved_stock,
                    image_url=erp_url,
                    drawing_path=d_path,
                    visual_desc_ar=desc_ar,
                )
            )
            if lv.price_egp is not None:
                v_prices.append(lv.price_egp)
            v_skus.append(sku)
            r_stocks.append(lv.unreserved_stock)
            dual_images.extend(_build_dual_profile_images(sku, label_ar, erp_url, d_path))

        state.displayed_products = new_displayed
        state.pending_question_fields = []
        state.pending_spec_field = None
        state.last_asked_missing_sig = None

        return (
            DialogDecision(
                action="show_products",
                dialog_rule_fired="profile_index_matched_products",
                grouped_variants=grouped_lines,
                exact_spec_unavailable=exact_spec_unavailable,
                stock_shortfalls=shortfalls,
                verified_prices=v_prices,
                verified_skus=v_skus,
                recommended_stocks=r_stocks,
                images_to_attach=dual_images,
                active_skill="profile_bits",
                followup_context={
                    "dual_visual_attached": True,
                    "wide_profile_safety_needed": has_wide_bit,
                    "profile_group": target_group,
                },
                secondary_answers_ar=secondary_answers,
                requested_qty=guarded_out.quantity,
            ),
            [],
            erp_err,
            erp_ms,
        )

    def _handle_mixed_confirmed_and_addon_turn(
        self,
        *,
        message: str,
        matched_disp: List[DisplayedProduct],
        guarded_out: ReaderOutput,
        state: SessionState,
        already_confirmed: Dict[str, Any],
        secondary_answers: List[str],
    ) -> Tuple[DialogDecision, List[ItemMatchGroup], Optional[str], float]:
        """
        Cart Completeness Invariant (v1.4.6 Root 2):
        When a customer confirms a previously displayed bit AND adds new tool-holding / accessory item(s)
        in the same turn (e.g. "هاخد 2 من كعب 6 سلاح 28 وزودلي معاهم كولت 6 ملي وصامولة ER20" or
        "هاخد سلاح 32 و ابعتلي 2 منها وكولت ER25 يركب عليها"):
        1. Preserve the confirmed displayed bit(s) with exact line total (or explicit disambiguation when 2+ match).
        2. Infer collet bore from the confirmed bit's shank_d_mm when omitted ("يركب عليها").
        3. Resolve EVERY newly added item via live ERPNext so zero items are silently dropped.
        4. Never jump to quotation_collect_customer_info while any item is ambiguous or unresolved.
        """
        disp_fams = {str(p.family_code or "").upper() for p in matched_disp if p.family_code}
        confirmed_shank = matched_disp[0].specs.get("shank_d_mm") if matched_disp else None
        det_er = _extract_er_series(message)
        prior_er = state.confirmed_specs.er_series if state.confirmed_specs else None
        effective_er = det_er or prior_er
        if det_er:
            if state.confirmed_specs is None:
                state.confirmed_specs = RequestedItemSpec(
                    er_series=det_er,
                    field_sources={"er_series": "explicit"},
                )
            else:
                state.confirmed_specs.set_with_provenance("er_series", det_er, "explicit")
        det_th_fams = _detect_all_tool_holding_families(message)

        # Extract newly added specs (tool-holding items or families incompatible with matched_disp)
        addon_specs: List[RequestedItemSpec] = []
        seen_addon_fams: Set[str] = set()
        for it in guarded_out.items:
            fam_u = str(it.family_code or "").upper()
            if not fam_u:
                continue
            is_new_th = fam_u in TOOL_HOLDING_FAMILIES and not (disp_fams & TOOL_HOLDING_FAMILIES)
            is_other_new = (
                bool(disp_fams)
                and fam_u not in disp_fams
                and not any(fam_u in FAMILY_COMPATIBILITY.get(df, {df}) for df in disp_fams)
            )
            if is_new_th or is_other_new:
                spec_copy = it.model_copy(deep=True)
                if fam_u in TOOL_HOLDING_FAMILIES and effective_er and not spec_copy.er_series:
                    spec_copy.set_with_provenance(
                        "er_series", effective_er, "explicit" if det_er else "context"
                    )
                if fam_u == "NUT":
                    spec_copy.ced_mm = None
                    spec_copy.shank_d_mm = None
                addon_specs.append(spec_copy)
                seen_addon_fams.add(fam_u)

        # Guarantee zero dropped tool-holding items mentioned in customer text
        for th_f in ("COLLET", "NUT", "SPANNER", "EXT_HOLDER"):
            if th_f in det_th_fams and th_f not in seen_addon_fams:
                bore = _extract_collet_bore_from_text(message) if th_f == "COLLET" else None
                fs: Dict[str, str] = {"family_code": "explicit"}
                if effective_er:
                    fs["er_series"] = "explicit" if det_er else "context"
                if bore is not None:
                    fs["shank_d_mm"] = "explicit"
                addon_specs.append(
                    RequestedItemSpec(
                        family_code=th_f,
                        er_series=effective_er,
                        shank_d_mm=bore,
                        field_sources=fs,  # type: ignore[arg-type]
                    )
                )
                seen_addon_fams.add(th_f)

        # Infer collet bore from confirmed bit's shank_d_mm when customer omits bore (e.g., "كولت ER25 يركب عليها")
        inferred_collet_bore_mm: Optional[float] = None
        for sp in addon_specs:
            if str(sp.family_code or "").upper() == "COLLET":
                if sp.shank_d_mm is None and sp.ced_mm is not None:
                    sp.shank_d_mm = sp.ced_mm
                    sp.field_sources["shank_d_mm"] = sp.field_sources.pop("ced_mm", "explicit")
                    sp.ced_mm = None
                if sp.shank_d_mm is None and confirmed_shank is not None:
                    sp.set_with_provenance("shank_d_mm", float(confirmed_shank), "inferred")
                    inferred_collet_bore_mm = float(confirmed_shank)

        # Separate ready add-ons vs collet add-ons missing ER series
        searchable_addons: List[RequestedItemSpec] = []
        clarify_missing_er_addons: List[Dict[str, Any]] = []
        for sp in addon_specs:
            fam_u = str(sp.family_code or "").upper()
            if fam_u in ("COLLET", "NUT", "SPANNER", "EXT_HOLDER") and not sp.er_series:
                clarify_missing_er_addons.append(
                    {
                        "family_code": fam_u,
                        "shank_d_mm": sp.shank_d_mm,
                        "status": "needs_er_series",
                        "note_ar": f"محتاج نعرف مقاس الـ ER (ER16 / ER20 / ER25 / ER32) عشان نحدد سعر {FAMILY_SHORT_AR.get(fam_u, fam_u)} بالظبط.",
                    }
                )
            else:
                searchable_addons.append(sp)

        addon_groups: List[ItemMatchGroup] = []
        erp_ms = 0.0
        if searchable_addons:
            addon_groups, erp_error, erp_ms = self.match_specs_with_live_erp(
                searchable_addons, is_direct_exact_ask=True
            )
            if erp_error:
                return (
                    DialogDecision(
                        action="infra_error",
                        dialog_rule_fired="erp_error_honest_fallback",
                        fast_path=True,
                        fast_path_bubbles=[
                            "معلش يا هندسة سيستم الأسعار والمخزن فيه بطء مؤقت دلوقتي، جرب تبعتلي تاني بعد لحظة وهأكدلك السعر والمتاح فوراً."
                        ],
                        error_message_ar=erp_error,
                    ),
                    addon_groups,
                    erp_error,
                    erp_ms,
                )

        # Narrow COLLET addon candidates to 0.008 when customer explicitly asks for 0.008 precision
        if "0.008" in normalize_digits(message or ""):
            for ag in addon_groups:
                if str(ag.requested.family_code or "").upper() == "COLLET" and ag.candidates:
                    prec_cands = [
                        c for c in ag.candidates
                        if "0.008" in str(c.item_name or "") or c.precision_or_nut == 0.008
                    ]
                    if prec_cands:
                        ag.candidates = prec_cands

        addon_grouped, addon_displayed, addon_prices, addon_skus, addon_stocks = (
            group_candidates(addon_groups) if addon_groups else ([], [], [], [], [])
        )

        # Build verified GroupedVariantLine for the confirmed displayed bit(s)
        cat_by_sku = load_catalog_by_sku()
        confirmed_qty = guarded_out.quantity
        if confirmed_qty is None:
            for it in guarded_out.items:
                if str(it.family_code or "").upper() not in TOOL_HOLDING_FAMILIES and it.quantity:
                    confirmed_qty = it.quantity
                    break

        v_prices: List[float] = list(addon_prices)
        v_skus: List[str] = list(addon_skus)
        r_stocks: List[float] = list(addon_stocks)
        confirmed_variants_rows: List[Dict[str, Any]] = []
        for idx, p in enumerate(matched_disp[:4], 1):
            cat = cat_by_sku.get(str(p.sku or "").strip().upper()) or {}
            src_type = str(cat.get("source_type") or "").strip().lower()
            src_ar = "تصنيع الرواد" if src_type == "manufactured" else ("مستوردة" if src_type == "purchased" else "")
            alloy = str(cat.get("alloy_brand") or "").strip()
            v_note_parts = [x for x in (alloy, src_ar) if x]
            row_d: Dict[str, Any] = {
                "position": idx,
                "sku": p.sku,
                "cel_mm": p.specs.get("cel_mm"),
                "oal_mm": p.specs.get("oal_mm") or cat.get("oal_mm"),
                "price_egp": p.price_egp,
                "available_qty": p.available_qty,
            }
            if v_note_parts and len(matched_disp) >= 2:
                row_d["variant_note"] = " — ".join(v_note_parts)
            if confirmed_qty and p.price_egp is not None:
                lt = round(confirmed_qty * p.price_egp, 2)
                row_d["requested_qty"] = confirmed_qty
                row_d["line_total_egp"] = lt
                v_prices.append(lt)
            if p.price_egp is not None:
                v_prices.append(p.price_egp)
            v_skus.append(p.sku)
            r_stocks.append(p.available_qty)
            confirmed_variants_rows.append(row_d)

        p0 = matched_disp[0]
        bit_label_parts = [p0.family_name_ar]
        if p0.specs.get("ced_mm") is not None:
            bit_label_parts.append(f"{_fmt_num(p0.specs.get('ced_mm'))} مم")
        if p0.specs.get("shank_d_mm") is not None:
            bit_label_parts.append(f"كعب {_fmt_num(p0.specs.get('shank_d_mm'))}")
        confirmed_group_line = GroupedVariantLine(
            group_label_ar=" ".join(bit_label_parts),
            family_code=p0.family_code,
            material_code=p0.material_code,
            ced_mm=p0.specs.get("ced_mm"),
            shank_d_mm=p0.specs.get("shank_d_mm"),
            flutes=p0.specs.get("flutes"),
            variants=confirmed_variants_rows,
            stock_shortfall=bool(confirmed_qty and 0 < p0.available_qty < confirmed_qty and len(matched_disp) == 1),
        )

        # Collect OOS / unavailable status for any unresolved add-ons
        oos_details: List[Dict[str, Any]] = []
        exact_spec_unavailable: List[Dict[str, Any]] = []
        for g in addon_groups:
            if g.exact_out_of_stock or g.out_of_stock:
                oos_details.append(
                    {
                        "requested": g.requested.model_dump(exclude_none=True),
                        "out_of_stock_family": g.requested.family_code,
                        "has_same_app_alternatives": bool(g.alternatives),
                    }
                )
            if g.requested.er_series:
                req_er = str(g.requested.er_series).upper()
                if not any(str(c.er_series or "").upper() == req_er for c in g.candidates):
                    exact_spec_unavailable.append(
                        {
                            "field": "er_series",
                            "requested_value": req_er,
                            "family_code": g.requested.family_code,
                            "message_ar": f"مقاس {req_er} غير متاح حالياً في المخزن.",
                        }
                    )

        # Preserve state.displayed_products with matched_disp FIRST (so next-turn "ايه الفرق بينهم"
        # compares the exact 2 cutting-bit variants!) followed by deduplicated newly matched add-on items.
        combined_displayed: List[DisplayedProduct] = []
        seen_comb_skus: Set[str] = set()
        pos_i = 1
        for p in matched_disp[:4]:
            sku_k = str(p.sku or "").strip().upper()
            if sku_k in seen_comb_skus:
                continue
            seen_comb_skus.add(sku_k)
            pc = p.model_copy(deep=True)
            pc.position = pos_i
            combined_displayed.append(pc)
            pos_i += 1
        for ap in addon_displayed:
            sku_k = str(ap.sku or "").strip().upper()
            if sku_k in seen_comb_skus:
                continue
            seen_comb_skus.add(sku_k)
            apc = ap.model_copy(deep=True)
            apc.position = pos_i
            combined_displayed.append(apc)
            pos_i += 1
        state.displayed_products = combined_displayed
        if confirmed_qty and confirmed_qty > 0:
            state.last_confirmed_qty = int(confirmed_qty)
        if len(matched_disp) == 1:
            state.last_resolved_product = combined_displayed[0]
            if confirmed_qty and confirmed_qty > 0:
                _upsert_cart_item(state, combined_displayed[0], int(confirmed_qty))

        # Cumulative cart upsert for any uniquely resolved (1-SKU) addon item (e.g. single ER32 8mm collet).
        # Deduplicate fam_prods by SKU so duplicate addon groups never block single-SKU cart upsert!
        # Strict Quantity Isolation Guard: NEVER borrow cutting bit's confirmed_qty onto an addon!
        addon_by_fam: Dict[str, Dict[str, DisplayedProduct]] = {}
        for ap in addon_displayed:
            fam_k = str(ap.family_code or "").upper()
            sku_k = str(ap.sku or "").strip().upper()
            if fam_k and sku_k:
                addon_by_fam.setdefault(fam_k, {}).setdefault(sku_k, ap)
        seen_upserted_addon_fams: Set[str] = set()
        for ag in addon_groups:
            ag_fam = str(ag.requested.family_code or "").upper()
            if not ag_fam or ag_fam in seen_upserted_addon_fams:
                continue
            unique_skus = addon_by_fam.get(ag_fam) or {}
            if len(unique_skus) == 1:
                seen_upserted_addon_fams.add(ag_fam)
                only_addon = next(iter(unique_skus.values()))
                ag_qty = (
                    int(ag.requested.quantity)
                    if (
                        ag.requested.quantity
                        and ag.requested.quantity > 0
                        and ag.requested.quantity != confirmed_qty
                    )
                    else 1
                )
                _upsert_cart_item(state, only_addon, ag_qty)

        needs_bit_choice = len(matched_disp) >= 2
        cart_status_summary = {
            "confirmed_bit": {
                "needs_disambiguation": needs_bit_choice,
                "requested_qty": confirmed_qty,
                "items": _enrich_displayed_summary_for_qa(matched_disp[:4]),
            },
            "inferred_collet_bore_mm": inferred_collet_bore_mm,
            "resolved_addons_count": len(addon_grouped),
            "unresolved_addons_missing_er": clarify_missing_er_addons,
            "out_of_stock_addons": oos_details,
            "instructions_ar": (
                "اعرض حالة كل صنف طلبه العميل بوضوح واختصار (بدون إسقاط أي صنف!): "
                "أولاً البنطة المختارة بالكمية والسعر (ولو فيها نسختين بسعرين مختلفين وضّح السعرين واسأل أنهي نسخة)، "
                "وبعدها كل إضافة جديدة (الكولت بمقاسه المطابق لكعب البنطة / الصامولة) بسعرها الحي من البيانات. "
                "اختم بسؤال واحد قصير لتأكيد النسخ المطلوبة قبل تجهيز عرض السعر (لا تطلب بيانات عرض السعر طالما فيه اختيار مفتوح)."
            ),
        }

        all_grouped = [confirmed_group_line] + addon_grouped
        return (
            DialogDecision(
                action="show_products",
                dialog_rule_fired="mixed_confirmed_and_addon_writer",
                fast_path=False,
                grouped_variants=all_grouped,
                resolved_products=matched_disp,
                out_of_stock_details=oos_details,
                exact_spec_unavailable=exact_spec_unavailable,
                verified_prices=v_prices,
                verified_skus=v_skus,
                recommended_stocks=r_stocks,
                already_confirmed_specs=already_confirmed,
                active_skill="collets_and_nuts",
                followup_context=cart_status_summary,
                secondary_answers_ar=secondary_answers,
                requested_qty=confirmed_qty,
            ),
            addon_groups,
            None,
            erp_ms,
        )

    def _handle_price_objection_cheaper_tier(
        self,
        *,
        message: str,
        state: SessionState,
        already_confirmed: Dict[str, Any],
        secondary_answers: List[str],
    ) -> Tuple[DialogDecision, List[ItemMatchGroup], Optional[str], float]:
        """
        On price objection asking for a cheaper option on displayed bits (e.g. 'مفيش حاجة أرخص شوية؟'),
        run ONE live ERP check for lower-tier in-stock alternatives (TCT / CW / economy cutting bits at same ced_mm).
        Passes verified `cheaper_alternatives` if found, or `cheaper_tier_available=False` (zero hedging).
        """
        displayed = state.displayed_products[:4]
        disp_skus = {p.sku for p in displayed}
        disp_prices = [p.price_egp for p in displayed if p.price_egp is not None]
        min_disp_price = min(disp_prices) if disp_prices else None

        target_ced = None
        for p in displayed:
            if p.specs.get("ced_mm") is not None:
                target_ced = float(p.specs["ced_mm"])
                break
        if target_ced is None and already_confirmed.get("ced_mm") is not None:
            target_ced = float(already_confirmed["ced_mm"])

        target_wp = str(already_confirmed.get("workpiece") or "").lower()
        target_depth = already_confirmed.get("board_thickness_mm") or already_confirmed.get("cel_mm")

        cand_rows: List[Dict[str, Any]] = []
        if target_ced is not None:
            for row in self.matcher.catalog:
                sku = str(row.get("item_code") or "")
                if not sku or sku in disp_skus:
                    continue
                if row.get("is_double_ended") or str(row.get("family_code") or "") == "DOUBLE_ENDED":
                    continue
                fam = str(row.get("family_code") or "").upper()
                mat = str(row.get("material_code") or "").upper()
                ced = row.get("ced_mm")
                if ced is None or abs(float(ced) - target_ced) > 0.1:
                    continue
                if fam not in ("EM", "FEM", "SEM", "REM", "RSEM", "ALEM"):
                    continue
                if target_wp in ("mdf", "mdf_melamine", "plywood", "acrylic", "aluminum", "cladding") and mat == "HSS":
                    continue
                if target_wp not in ALUMINUM_ACRYLIC_WORKPIECES and fam == "ALEM":
                    continue
                if target_depth is not None and row.get("cel_mm") is not None:
                    if float(row["cel_mm"]) < float(target_depth) - 0.1:
                        continue
                tier = str(row.get("price_tier") or "").lower()
                if mat in ("TCT", "CW") or tier == "economy":
                    cand_rows.append(row)

        cand_rows.sort(
            key=lambda r: (
                0 if str(r.get("material_code") or "").upper() in ("TCT", "CW") else 1,
                float(r.get("cel_mm") or 99.0),
                str(r.get("item_code") or ""),
            )
        )
        cand_skus = [str(r["item_code"]) for r in cand_rows[:14]]
        live_map, erp_err, erp_ms = self.erp.fetch_items_live(cand_skus) if cand_skus else ({}, None, 0.0)

        cheaper_alts: List[Dict[str, Any]] = []
        cheaper_pairs: List[Tuple[Dict[str, Any], Dict[str, Any], ERPItemLive]] = []
        v_prices = [p.price_egp for p in displayed if p.price_egp is not None]
        v_skus = [p.sku for p in displayed]
        r_stocks = [p.available_qty for p in displayed]

        for r in cand_rows[:14]:
            sku = str(r["item_code"])
            lv = live_map.get(sku)
            if not (lv and lv.in_stock and lv.unreserved_stock > 0 and lv.price_egp is not None and not lv.disabled):
                continue
            if min_disp_price is not None and lv.price_egp >= min_disp_price - 0.5:
                continue
            fam = str(r.get("family_code") or "")
            mat = str(r.get("material_code") or "")
            fam_ar = FAMILY_SHORT_AR.get(fam, r.get("family_name_ar") or fam)
            mat_ar = _material_label_ar(mat)
            alt_dict = {
                "sku": sku,
                "label_ar": f"{fam_ar} {mat_ar}".strip(),
                "material_code": mat,
                "ced_mm": r.get("ced_mm"),
                "shank_d_mm": r.get("shank_d_mm"),
                "cel_mm": r.get("cel_mm"),
                "price_egp": lv.price_egp,
                "available_qty": lv.unreserved_stock,
            }
            cheaper_pairs.append((alt_dict, r, lv))

        cheaper_pairs.sort(key=lambda t: (float(t[0]["price_egp"]), float(t[0].get("cel_mm") or 99.0)))
        cheaper_pairs = cheaper_pairs[:2]
        cheaper_alts = [t[0] for t in cheaper_pairs]

        # Persist displayed cheaper-tier alternatives into state.displayed_products so follow-ups like
        # "هاخد البنطة دي 5 بنط" or "هاخد البنطة كربيد ملحوم" resolve to CW/TCT instead of reverting to solid carbide!
        if cheaper_pairs:
            cheaper_displayed: List[DisplayedProduct] = []
            for idx_c, (alt, r, lv) in enumerate(cheaper_pairs, 1):
                fam = str(r.get("family_code") or "")
                mat = str(r.get("material_code") or "")
                fam_ar = FAMILY_SHORT_AR.get(fam, r.get("family_name_ar") or fam)
                mat_ar = _material_label_ar(mat)
                cheaper_displayed.append(
                    DisplayedProduct(
                        position=idx_c,
                        sku=str(r["item_code"]),
                        item_name=str(r.get("item_name") or r["item_code"]),
                        family_code=fam,
                        family_name_ar=f"{fam_ar} {mat_ar}".strip(),
                        material_code=mat,
                        specs={
                            "ced_mm": r.get("ced_mm"),
                            "shank_d_mm": r.get("shank_d_mm"),
                            "cel_mm": r.get("cel_mm"),
                            "oal_mm": r.get("oal_mm"),
                            "flutes": r.get("flutes"),
                            "family_code": fam,
                            "tool_material": mat,
                        },
                        price_egp=lv.price_egp,
                        available_qty=lv.unreserved_stock,
                        image_url=lv.image_url,
                    )
                )
            state.displayed_products = cheaper_displayed
            if len(cheaper_displayed) == 1:
                state.last_resolved_product = cheaper_displayed[0]

        for alt in cheaper_alts:
            v_prices.append(float(alt["price_egp"]))
            v_skus.append(str(alt["sku"]))
            r_stocks.append(float(alt["available_qty"]))

        qa_instr = (
            "اشرح بثقة (بدون كلمة 'غالبًا' أو تهرب) ليه الكربيد المصمت يعيش أكتر ويحمي الألواح، "
            "وبعدها اعرض البديل الأرخص المتاح فعلياً في cheaper_alternatives بسعره المؤكد ومقاس كعبه، واختم بسؤال واحد قصير."
            if cheaper_alts
            else "اشرح بثقة (بدون كلمة 'غالبًا') قيمة الكربيد المصمت في العمر وجودة القطع، "
            "وأكّد بصراحة إنه مفيش فئة أرخص متاحة حالياً في المخزن لنفس المقاس، واختم بسؤال واحد قصير."
        )
        return (
            DialogDecision(
                action="product_followup_qa",
                dialog_rule_fired="price_objection_cheaper_tier_writer",
                fast_path=False,
                resolved_products=displayed,
                already_confirmed_specs=already_confirmed,
                active_skill="sales_and_objections",
                followup_context={
                    "do_not_relist_table": True,
                    "is_price_objection": True,
                    "cheaper_tier_available": bool(cheaper_alts),
                    "cheaper_alternatives": cheaper_alts,
                    "displayed_summary": _enrich_displayed_summary_for_qa(displayed),
                    "answer_concisely_ar": qa_instr,
                },
                verified_prices=v_prices,
                verified_skus=v_skus,
                recommended_stocks=r_stocks,
                secondary_answers_ar=secondary_answers,
            ),
            [],
            erp_err,
            erp_ms,
        )

    def build_dialog_decision(
        self,
        message: str,
        guarded_out: ReaderOutput,
        state: SessionState,
        *,
        dry_run_erp_writes: Optional[bool] = None,
    ) -> Tuple[DialogDecision, List[ItemMatchGroup], Optional[str], float]:
        """Deterministic Stage-2 Dialog Decision Engine (Zero LLM)."""
        secondary_answers = _resolve_secondary_answers(guarded_out.secondary_intents)
        switched_family_or_op = bool(
            guarded_out.items
            and state.confirmed_specs
            and _is_incompatible_family_or_op_switch(guarded_out.items[0], state.confirmed_specs)
        )
        if switched_family_or_op:
            state.wants_finishing = False
        if any(w in normalize_digits(message or "").lower() for w in FINISHING_INTENT_WORDS):
            state.wants_finishing = True
        already_confirmed = (
            {}
            if switched_family_or_op
            else (state.confirmed_specs.model_dump(exclude_none=True) if state.confirmed_specs else {})
        )
        if guarded_out.items:
            _ground_spec_from_catalog(
                guarded_out.items[0],
                None if switched_family_or_op else state.confirmed_specs,
            )
            for k, v in guarded_out.items[0].model_dump(exclude_none=True).items():
                if k != "field_sources":
                    if k == "workpiece" and already_confirmed.get("workpiece") and guarded_out.items[0].field_sources.get("workpiece") != "explicit":
                        continue
                    already_confirmed[k] = v
        # Ensure exact_sku from state or last_resolved/last_created grounds tool_material in already_confirmed
        known_sku = (
            already_confirmed.get("exact_sku")
            or (state.last_resolved_product.sku if state.last_resolved_product else None)
            or (
                (state.last_created_quotation or {}).get("items", [{}])[0].get("sku")
                if state.last_created_quotation and state.last_created_quotation.get("items")
                else None
            )
        )
        if known_sku:
            cat_it = load_catalog_by_sku().get(str(known_sku).strip().upper())
            if cat_it and cat_it.get("material_code"):
                already_confirmed["exact_sku"] = str(cat_it["item_code"])
                already_confirmed["tool_material"] = str(cat_it["material_code"]).upper()
                if not already_confirmed.get("family_code") and cat_it.get("family_code"):
                    already_confirmed["family_code"] = str(cat_it["family_code"])

        is_tb_complaint = _is_non_emergency_troubleshooting_complaint(message)
        is_melting_qa = _is_acrylic_melting_qa(message)

        # Reset troubleshooting turn counter on normal product / quotation / company turns
        if (not is_tb_complaint) and (not is_melting_qa) and guarded_out.intent in (
            "direct_product",
            "recommendation_incomplete",
            "recommendation_confused",
            "quotation_request",
            "product_followup",
            "company_info",
        ):
            state.troubleshooting_turns = 0

        # 1. Explicit LLM error
        if guarded_out.llm_error:
            return (
                DialogDecision(
                    action="infra_error",
                    dialog_rule_fired="llm_error_honest_fallback",
                    fast_path=True,
                    fast_path_bubbles=[
                        "معلش يا هندسة فيه عطل تقني مؤقت حالياً، جرب تبعتلي رسالتك تاني بعد دقيقة."
                    ],
                    error_message_ar=guarded_out.llm_error,
                ),
                [],
                None,
                0.0,
            )

        # 2. Out of catalog (Fast-Path — covers CNC router machines AND machine spare parts)
        if guarded_out.intent == "out_of_catalog" or _is_cnc_machine_sale_inquiry(message):
            return (
                DialogDecision(
                    action="fast_path_reply",
                    dialog_rule_fired="out_of_catalog_fast_path",
                    fast_path=True,
                    fast_path_bubbles=[
                        "للأسف يا هندسة مبنبعش مكن راوتر CNC ولا قطع غيار المكن — تخصصنا بنط وأدوات القطع والكولتات ومستلزماتها. تحب تسأل عن أي بنطة أو كولت؟"
                    ],
                ),
                [],
                None,
                0.0,
            )

        # 2b. Fix #3: Explicit SKU request Fast-Path ("ممكن كود البنطة") — runs BEFORE quotation/new search
        if _is_explicit_sku_request(message):
            sku_dec = self._handle_explicit_sku_request(state)
            if sku_dec is not None:
                return sku_dec, [], None, 0.0

        # Unified Fast-Path Precedence Guard (evaluated ONCE before any fast-path can fire)
        precedence = _compute_fast_path_precedence(message, guarded_out, state)
        ws_service_topics = precedence.workshop_service_topics
        is_explicit_workshop_service = precedence.is_explicit_workshop_service

        # 3. Phase 4 Controlled Draft Quotation Workflow (NEVER hijack availability/price questions or unresolved new items!)
        bare_yes = _is_bare_affirmative(message)
        if state.commercial_stage == "post_quotation" and state.created_quotation_id and bare_yes:
            dec = self._handle_quotation_workflow(
                message, guarded_out, state, secondary_answers, dry_run_erp_writes=dry_run_erp_writes
            )
            return dec, [], None, 0.0

        is_explicit_quote_order = _is_explicit_quotation_or_additive_order(message, guarded_out, state)
        is_unrelated_product_or_info = (
            (
                guarded_out.intent
                in (
                    "direct_product",
                    "product_followup",
                    "recommendation_incomplete",
                    "recommendation_confused",
                    "troubleshooting",
                    "company_info",
                )
                and not (is_explicit_quote_order and precedence.allow_quotation_collect)
            )
            or (
                is_explicit_workshop_service
                and not state.quotation_cart
                and not state.pending_quotation_confirmation
            )
            or (not precedence.allow_quotation_collect)
        )
        if guarded_out.intent == "quotation_request" and not precedence.allow_quotation_collect:
            guarded_out.intent = "direct_product"
        has_new_cust = (not is_unrelated_product_or_info) and _has_new_customer_info(
            guarded_out.customer_info, state.customer_info
        )
        affirming_quote = bool(
            (guarded_out.affirms_previous or bare_yes)
            and not is_unrelated_product_or_info
            and (
                state.pending_quotation_confirmation
                or state.commercial_stage == "quotation_draft"
                or (state.last_resolved_product is not None and state.last_confirmed_qty is not None)
            )
        )
        if (
            (guarded_out.intent == "quotation_request" and not is_unrelated_product_or_info)
            or (is_explicit_quote_order and not is_unrelated_product_or_info)
            or has_new_cust
            or affirming_quote
        ):
            dec = self._handle_quotation_workflow(
                message, guarded_out, state, secondary_answers, dry_run_erp_writes=dry_run_erp_writes
            )
            return dec, [], None, 0.0

        # 4. Company info, workshop services & commercial guards
        # Do NOT let commercial_guard_fast_path swallow natural price-value questions like "ليه اول واحدة غالية كدا"
        is_q_or_obj = _is_followup_question_or_objection(message)
        if (guarded_out.discount_requested and not is_q_or_obj) or (
            guarded_out.payment_number_requested and state.commercial_stage != "payment"
        ):
            fp = _build_company_fast_path(guarded_out, state.commercial_stage)
            if fp is not None:
                return fp, [], None, 0.0

        # 4a. Compound / nuanced workshop services (resharpening + bit_shortening, custom manufacturing,
        #     nuanced resharpening feasibility, or shipping timing edge questions) -> Writer + workshop_services skill
        if (
            guarded_out.intent == "company_info"
            or is_explicit_workshop_service
            or ("shipping" in ws_service_topics and not guarded_out.items)
        ):
            ws_dec = _build_workshop_services_decision(
                message, guarded_out, already_confirmed, secondary_answers
            )
            if ws_dec is not None:
                return ws_dec, [], None, 0.0
            # Simple single-topic explicit workshop service (e.g., "في سن بنط حضرتك" misclassified as chitchat)
            # -> route cleanly to company fast-path instead of falling through to chitchat_greeting_fast_path!
            if is_explicit_workshop_service:
                synth_out = guarded_out.model_copy(deep=True)
                synth_out.intent = "company_info"
                if not synth_out.company_topic:
                    synth_out.company_topic = ws_service_topics[0]
                fp_ws = _build_company_fast_path(synth_out, state.commercial_stage)
                if fp_ws is not None:
                    return fp_ws, [], None, 0.0

        if guarded_out.intent == "company_info" and not (
            is_q_or_obj and not guarded_out.company_topic and not guarded_out.payment_number_requested
        ):
            fp = _build_company_fast_path(guarded_out, state.commercial_stage)
            if fp is not None:
                return fp, [], None, 0.0

        # 4b. Pure Material / Bit-Type Comparison without dimensions (e.g., "إيه الفرق بين بنطة الفيديا والبنطة الكربيد المصمت في تقطيع الـ MDF؟")
        # -> Answer concisely using sales_and_objections skill; NEVER dump unrelated catalog SKUs!
        if _is_pure_material_comparison(message, guarded_out, already_confirmed):
            return (
                DialogDecision(
                    action="material_comparison_qa",
                    dialog_rule_fired="material_comparison_qa_writer",
                    fast_path=False,
                    grouped_variants=[],
                    already_confirmed_specs=already_confirmed,
                    active_skill="sales_and_objections",
                    followup_context={
                        "do_not_relist_table": True,
                        "no_dimensions_given": True,
                        "answer_concisely_ar": "قدّم مقارنة ورشة عملية وواضحة في 2–3 جمل بدون عرض قائمة منتجات عشوائية، واختم بسؤال واحد عن سمك اللوح ومقاس الكولت لو حابب ترشيح.",
                    },
                    secondary_answers_ar=secondary_answers,
                ),
                [],
                None,
                0.0,
            )

        # 4c. Pure Technical Collet / Holder Q&A without purchase/price intent
        # (e.g., "إيه الفرق بين الكولت العادي والكولت الدقة 0.008؟" or "عندي بنطة كعب 6 مم ينفع أركبها على كولت 6.35؟")
        # -> Answer cleanly with collets_and_nuts skill and ZERO random product dump!
        if _is_pure_collet_technical_qa(message, guarded_out):
            return (
                DialogDecision(
                    action="collet_technical_qa",
                    dialog_rule_fired="collet_technical_qa_writer",
                    fast_path=False,
                    grouped_variants=[],
                    already_confirmed_specs=already_confirmed,
                    active_skill="collets_and_nuts",
                    followup_context={
                        "do_not_relist_table": True,
                        "no_product_dump": True,
                        "answer_concisely_ar": "أجب على السؤال الفني أو سؤال أمان الكولت بوضوح في 2–3 جمل بدون عرض قائمة مقاسات عشوائية، واختم بسؤال قصير عن مقاس الـ ER أو كعب البنطة لو محتاج ترشيح.",
                    },
                    secondary_answers_ar=secondary_answers,
                ),
                [],
                None,
                0.0,
            )

        # 5. Troubleshooting & Safety Escalation (Stateful + SKU Grounded + Fast Human Handoff)
        # Note: safety_stop_immediate_fast_path ALWAYS evaluates FIRST inside Step 5;
        # acrylic melting Q&A (is_melting_qa) runs STRICTLY AFTER safety stop!
        if guarded_out.intent == "troubleshooting" or is_tb_complaint or is_melting_qa:
            is_safety = _detect_safety_trigger(message, guarded_out.troubleshooting_symptom)
            mode = _match_troubleshooting_mode(message, guarded_out.troubleshooting_symptom)
            if is_safety:
                tb = load_troubleshooting()
                stop_msg = (tb.get("safety_escalation_triggers") or {}).get(
                    "immediate_action_ar",
                    "وقف الماكينة فوراً للأمان قبل أي فحص أو تشغيل تاني.",
                )
                # Precedence #1: Reset stale product-search state on safety stop
                state.confirmed_specs = None
                state.displayed_products = []
                state.pending_question_fields = []
                state.pending_spec_field = None
                state.last_asked_missing_sig = None
                state.last_resolved_product = None
                state.last_confirmed_qty = None
                state.wants_finishing = False
                state.troubleshooting_turns += 1
                return (
                    DialogDecision(
                        action="safety_escalation",
                        dialog_rule_fired="safety_stop_immediate_fast_path",
                        fast_path=True,
                        fast_path_bubbles=[
                            f"يا هندسة {stop_msg} الأعراض دي خطر على الماكينة وعليك — هحوّلك فوراً لفني الدعم الفني يراجع معاك الحالة قبل ما تشغل تاني."
                        ],
                        safety_stop_required=True,
                        troubleshooting_snippet=mode,
                        already_confirmed_specs=already_confirmed,
                    ),
                    [],
                    None,
                    0.0,
                )
            norm_msg = normalize_digits(message or "").lower()
            is_frustrated = any(p in norm_msg for p in FRUSTRATION_ESCALATION_PHRASES)
            if state.troubleshooting_turns >= 1 or is_frustrated:
                state.troubleshooting_turns += 1
                return (
                    DialogDecision(
                        action="troubleshooting_human_handoff",
                        dialog_rule_fired="troubleshooting_human_handoff_fast_path",
                        fast_path=True,
                        fast_path_bubbles=[
                            "تمام يا هندسة، وصلتني الصورة كاملة وحقك علينا. عشان نراجع معاك ظروف التشغيل والسرعات بدقة وما تتكررش المشكلة، هحوّلك دلوقتي لفني الدعم الفني يتواصل معاك فوراً."
                        ],
                        troubleshooting_snippet=mode,
                        already_confirmed_specs=already_confirmed,
                    ),
                    [],
                    None,
                    0.0,
                )
            state.troubleshooting_turns += 1
            return (
                DialogDecision(
                    action="troubleshooting_reply",
                    dialog_rule_fired=f"troubleshooting_{mode.get('id', 'general')}",
                    grouped_variants=[],
                    troubleshooting_snippet=mode,
                    already_confirmed_specs=already_confirmed,
                    active_skill="troubleshooting_deep",
                ),
                [],
                None,
                0.0,
            )

        # 6. Confused / beginner customer — AUTO-EXIT once workpiece AND (operation OR board_thickness_mm) exist!
        if guarded_out.intent == "recommendation_confused":
            has_core_ctx = bool(
                already_confirmed.get("workpiece")
                and (already_confirmed.get("operation") or already_confirmed.get("board_thickness_mm"))
            )
            if not has_core_ctx:
                missing_c = []
                if not already_confirmed.get("workpiece"):
                    missing_c.append("workpiece")
                if not already_confirmed.get("operation"):
                    missing_c.append("operation")
                state.pending_question_fields = missing_c
                return (
                    DialogDecision(
                        action="ask_confused",
                        dialog_rule_fired="confused_beginner_clarify",
                        missing_fields=missing_c,
                        already_confirmed_specs=already_confirmed,
                    ),
                    [],
                    None,
                    0.0,
                )
            # Auto-exit confused mode into recommendation_incomplete asking ONLY still-missing dimensions!
            guarded_out.intent = "recommendation_incomplete"

        # 7. Chitchat (Fast-Path — gated by Unified Fast-Path Precedence Guard)
        if guarded_out.intent == "chitchat" and precedence.allow_chitchat_greeting:
            return (
                DialogDecision(
                    action="fast_path_reply",
                    dialog_rule_fired="chitchat_greeting_fast_path",
                    fast_path=True,
                    fast_path_bubbles=["أهلاً بيك يا هندسة في الرواد لبنط الـ CNC! محتاج بنطة لإيه النهاردة؟"],
                ),
                [],
                None,
                0.0,
            )

        # 7b. Price Objection Asking for Cheaper Option (wa_op57h8m T2):
        # Run ONE live ERP cheaper-tier lookup on displayed products instead of dodging or hedging!
        if state.displayed_products and _is_price_objection_asking_cheaper(message):
            return self._handle_price_objection_cheaper_tier(
                message=message,
                state=state,
                already_confirmed=already_confirmed,
                secondary_answers=secondary_answers,
            )

        # Precedence #3: Pure evaluative/quality Q&A OR product_followup with displayed_products & NO spec/qty/price/image change
        # -> Answer concisely in 1-2 sentences; NEVER hijack to browse_escape or re-list the full table!
        # (Explicit comparison questions on displayed products are handled by displayed_reference_qa_writer in Section 8.)
        is_pure_eval_qa = _is_pure_evaluative_quality_question(message, guarded_out)
        if (
            not (state.displayed_products and precedence.is_comparison_question)
            and (is_pure_eval_qa or (state.displayed_products and guarded_out.intent == "product_followup"))
        ):
            has_explicit_spec_change = any(
                any(
                    it.field_sources.get(f) == "explicit" and getattr(it, f, None) is not None
                    for f in ("ced_mm", "shank_d_mm", "cel_mm", "oal_mm", "board_thickness_mm", "family_code")
                )
                for it in guarded_out.items
            )
            is_actionable_ref_or_order = (
                False
                if is_pure_eval_qa
                else bool(
                    guarded_out.quantity is not None
                    or guarded_out.wants_price
                    or guarded_out.wants_images
                    or guarded_out.wants_list
                    or guarded_out.referenced_displayed_positions
                    or guarded_out.referenced_attributes
                    or has_explicit_spec_change
                )
            )
            if not is_actionable_ref_or_order:
                disp_mats = sorted(
                    {str(p.material_code or "").upper() for p in state.displayed_products if p.material_code}
                )
                same_mat_note = ""
                if len(disp_mats) == 1:
                    m0 = disp_mats[0]
                    if m0 == "C":
                        same_mat_note = "كل البنط المعروضة حالياً كربيد مصمت، فالفرق بينها في القطر والثبات مع العمق."
                    elif m0 == "HSS":
                        same_mat_note = "كل البنط المعروضة حالياً صلب، مرنة ومناسبة للخشب الطبيعي والأطوال الكبيرة."
                    else:
                        same_mat_note = f"كل البنط المعروضة حالياً من نفس الخامة ({m0})، فالفرق بينها في القطر والثبات."
                elif not disp_mats:
                    norm_qa = normalize_digits(message or "").lower()
                    if "صلب" in norm_qa or "hss" in norm_qa:
                        same_mat_note = "البنط الصلب مرنة وممتازة للخشب الطبيعي (زي الزان والأرو) والأطوال الكبيرة ومبتتقطمش بسهولة مع الصدمات، لكن في الـ MDF الكربيد أنسب."
                    elif "كربيد" in norm_qa:
                        same_mat_note = "الكربيد المصمت بيعيش أطول بكتير في الـ MDF والأكريليك والألومنيوم ويدي تشطيب أنعم، لكن في الخشب الطبيعي الصلب أأمن ضد الكسر."
                v_prices = [p.price_egp for p in state.displayed_products if p.price_egp is not None]
                v_skus = [p.sku for p in state.displayed_products]
                disp_summary = [
                    {
                        "family": p.family_name_ar,
                        "material": p.material_code,
                        "ced_mm": p.specs.get("ced_mm"),
                        "cel_mm": p.specs.get("cel_mm"),
                        "shank_d_mm": p.specs.get("shank_d_mm"),
                        "price_egp": p.price_egp,
                    }
                    for p in state.displayed_products[:4]
                ]
                confirmed_wp = (
                    already_confirmed.get("workpiece")
                    or (state.confirmed_specs.workpiece if state.confirmed_specs else None)
                )
                if confirmed_wp:
                    already_confirmed["workpiece"] = confirmed_wp
                answer_hint = (
                    "أجب على سؤال العميل مباشرة في جملة أو جملتين من غير إعادة سرد قائمة البنط والأسعار، "
                    "وممنوع تماماً تعيد السؤال عن الخامة لأن confirmed_workpiece معروف بالفعل، واختم بسؤال واحد قصير عن الخطوة الجاية."
                    if confirmed_wp
                    else "أجب على سؤال العميل مباشرة في جملة أو جملتين من غير إعادة سرد قائمة البنط والأسعار، واختم بسؤال واحد قصير."
                )
                return (
                    DialogDecision(
                        action="product_followup_qa",
                        dialog_rule_fired="product_followup_qa_no_relist",
                        grouped_variants=[],
                        already_confirmed_specs=already_confirmed,
                        followup_context={
                            "do_not_relist_table": True,
                            "confirmed_workpiece": confirmed_wp,
                            "answer_concisely_ar": answer_hint,
                            "displayed_materials": disp_mats,
                            "same_material_note_ar": same_mat_note,
                            "displayed_summary": disp_summary,
                        },
                        verified_prices=v_prices,
                        verified_skus=v_skus,
                        secondary_answers_ar=secondary_answers,
                    ),
                    [],
                    None,
                    0.0,
                )

        # 8. Reference Resolver BEFORE any new catalog search!
        desc_matched_pre = (
            _select_displayed_by_descriptors(message, state.displayed_products)
            if state.displayed_products
            else []
        )
        if state.displayed_products and (
            guarded_out.intent == "product_followup"
            or guarded_out.referenced_displayed_positions
            or guarded_out.referenced_attributes
            or precedence.is_comparison_question
            or precedence.has_new_addon_items
            or (bool(desc_matched_pre) and not precedence.is_product_availability_or_price_question)
        ):
            matched_disp, is_ambig_qty = resolve_displayed_references(
                guarded_out, state.displayed_products, message=message
            )
            if precedence.has_new_addon_items and not matched_disp:
                # Preserve just-displayed cutting bits (e.g. cheaper CW/TCT options) when turn adds tool-holding items!
                non_th_fallback = [
                    p for p in state.displayed_products
                    if str(p.family_code or "").upper() not in TOOL_HOLDING_FAMILIES
                ]
                if non_th_fallback:
                    matched_disp = non_th_fallback[:4]
                    is_ambig_qty = False
            if precedence.is_comparison_question:
                # Prioritize comparing 2+ variants of the same family/dimensions (e.g. 850 vs 990 EGP)
                if not matched_disp or len(matched_disp) == 1:
                    non_th_disp = [
                        p for p in state.displayed_products
                        if str(p.family_code or "").upper() not in TOOL_HOLDING_FAMILIES
                    ]
                    if len(non_th_disp) >= 2:
                        matched_disp = non_th_disp[:4]
                    else:
                        matched_disp = list(state.displayed_products[:4])
                is_ambig_qty = False
            if is_ambig_qty and precedence.allow_displayed_ref_fast_path:
                return (
                    DialogDecision(
                        action="ask_which_product",
                        dialog_rule_fired="ambiguous_quantity_clarification_fast_path",
                        fast_path=True,
                        fast_path_bubbles=[
                            "أنهي مقاس فيهم بالظبط اللي محتاج منه القطعتين يا هندسة عشان أجهزهولك؟"
                        ],
                        requested_qty=guarded_out.quantity,
                    ),
                    [],
                    None,
                    0.0,
                )
            if matched_disp:
                has_compound_tech_q = _has_compound_technical_question(message)
                # Cart Completeness: confirming a displayed bit + adding new item(s) (e.g. collet/nut)
                # -> Preserve the confirmed bit AND resolve every newly added item via live ERPNext!
                # (Do NOT hijack compound technical capability questions like "هاخد واحدة، وبالمناسبة لو هعمل أويمة 3D...")
                if precedence.has_new_addon_items and not precedence.is_comparison_question and not has_compound_tech_q:
                    return self._handle_mixed_confirmed_and_addon_turn(
                        message=message,
                        matched_disp=matched_disp,
                        guarded_out=guarded_out,
                        state=state,
                        already_confirmed=already_confirmed,
                        secondary_answers=secondary_answers,
                    )
                # Do NOT hijack comparison/difference questions ("ايه الفرق بينهم"), natural objections
                # ("ليه اول واحدة غالية كدا"), OR compound confirm + technical capability questions
                # ("تمام هاخد واحدة من أول نوع، وبالمناسبة لو هعمل أويمة 3D...") into rigid Fast-Path!
                has_explicit_qty_in_msg = bool(
                    guarded_out.quantity is not None
                    and any(
                        it.field_sources.get("quantity") == "explicit"
                        for it in guarded_out.items
                    )
                )
                if (
                    precedence.is_comparison_question
                    or has_compound_tech_q
                    or (
                        _is_followup_question_or_objection(message)
                        and not (has_explicit_qty_in_msg or guarded_out.wants_images or _has_selection_verb(message))
                    )
                ):
                    v_prices_qa = [
                        p.price_egp
                        for p in state.displayed_products
                        if p.price_egp is not None
                    ]
                    v_skus_qa = [p.sku for p in state.displayed_products]
                    r_stocks_qa = [p.available_qty for p in matched_disp]
                    state.last_resolved_product = matched_disp[0]
                    if has_compound_tech_q and len(matched_disp) == 1 and _has_selection_verb(message):
                        c_qty = guarded_out.quantity or 1
                        _upsert_cart_item(state, matched_disp[0], int(c_qty))
                        state.last_confirmed_qty = int(c_qty)
                    if precedence.is_comparison_question:
                        qa_instruction = "اشرح الفرق الفعلي والحقيقي بين النسخ المعروضة بناءً على البيانات (الخامة/السبيكة/المصدر مستوردة ولا تصنيع الرواد/المقاسات/السعر) بوضوح في جملتين بدون تكرار سرد القائمة بنفس الشكل، واختم بسؤال واحد قصير عن أنهي نسخة يختارها."
                    elif has_compound_tech_q:
                        qa_instruction = "أكّد اختيار العميل للبنطة المحددة بسعرها المؤكد باختصار، ثم جاوب بصراحة وبوضوح على سؤاله الفني الإضافي (مثلاً للأويمة 3D بارز وغائر وتفاصيل دقيقة الأنسب بنطة بول نوز مسلوبة TBN مش نص كورة عادية)، واختم بسؤال واحد قصير."
                    else:
                        qa_instruction = "أجب على سؤال أو ملاحظة العميل بخصوص البنطة دي بشكل طبيعي في جملة أو جملتين من غير إعادة سرد القائمة، واختم بسؤال واحد قصير."
                    return (
                        DialogDecision(
                            action="product_followup_qa",
                            dialog_rule_fired="displayed_reference_qa_writer",
                            fast_path=False,
                            resolved_products=matched_disp,
                            already_confirmed_specs=already_confirmed,
                            active_skill="sales_and_objections",
                            followup_context={
                                "do_not_relist_table": True,
                                "is_comparison_question": precedence.is_comparison_question,
                                "is_compound_technical_question": has_compound_tech_q,
                                "confirmed_qty": guarded_out.quantity if has_compound_tech_q else None,
                                "answer_concisely_ar": qa_instruction,
                                "resolved_summary": _enrich_displayed_summary_for_qa(matched_disp[:4]),
                                "all_displayed_summary": _enrich_displayed_summary_for_qa(
                                    state.displayed_products[:4]
                                ),
                            },
                            verified_prices=v_prices_qa,
                            verified_skus=v_skus_qa,
                            recommended_stocks=r_stocks_qa,
                            secondary_answers_ar=secondary_answers,
                        ),
                        [],
                        None,
                        0.0,
                    )

                # Multi-item distinct-family selection already resolved inside state.displayed_products
                # (e.g., "هاخد البنطة كربيد ملحوم والكولت دقة 0.008" after both were displayed in T3)
                is_multi_disp_selection = bool(
                    len(matched_disp) >= 2
                    and len({str(p.family_code or "").upper() for p in matched_disp}) == len(matched_disp)
                    and _has_selection_verb(message)
                    and not precedence.is_product_availability_or_price_question
                    and not precedence.is_comparison_question
                )
                if is_multi_disp_selection:
                    lines_m: List[str] = []
                    v_prices_m: List[float] = []
                    v_skus_m: List[str] = []
                    r_stocks_m: List[float] = []
                    for mp in matched_disp:
                        mp_fam = str(mp.family_code or "").upper()
                        mp_qty = _infer_isolated_qty_for_product(
                            mp, message, guarded_out, state.quotation_cart, is_additive=False
                        )
                        if not mp_qty:
                            mp_qty = (
                                state.last_confirmed_qty
                                if (mp_fam not in TOOL_HOLDING_FAMILIES and state.last_confirmed_qty)
                                else 1
                            )
                        _upsert_cart_item(state, mp, int(mp_qty))
                        lbl_m = _format_cart_item_label(mp)
                        if mp.price_egp is not None:
                            v_prices_m.append(mp.price_egp)
                            lt_m = round(int(mp_qty) * mp.price_egp, 2)
                            v_prices_m.append(lt_m)
                            if int(mp_qty) > 1:
                                lines_m.append(
                                    f"- {lbl_m}: {int(mp_qty)} × {_fmt_num(mp.price_egp)} = {_fmt_num(lt_m)} ج.م"
                                )
                            else:
                                lines_m.append(f"- {lbl_m}: {_fmt_num(mp.price_egp)} ج.م")
                        else:
                            lines_m.append(f"- {lbl_m}: السعر مع عرض السعر")
                        v_skus_m.append(mp.sku)
                        r_stocks_m.append(mp.available_qty)
                    state.last_resolved_product = matched_disp[0]
                    extra_m = ("\n" + " ".join(secondary_answers)) if secondary_answers else ""
                    return (
                        DialogDecision(
                            action="fast_path_reply",
                            dialog_rule_fired="displayed_reference_resolved_fast_path",
                            fast_path=True,
                            fast_path_bubbles=[
                                "تمام يا هندسة، ثبتنا اختيارك:\n"
                                + "\n".join(lines_m)
                                + f"{extra_m}\n\nتحب أجهزلك عرض السعر بيهم؟"
                            ],
                            resolved_products=matched_disp,
                            verified_prices=v_prices_m,
                            verified_skus=v_skus_m,
                            recommended_stocks=r_stocks_m,
                            secondary_answers_ar=secondary_answers,
                        ),
                        [],
                        None,
                        0.0,
                    )

                # Fast-Path direct price/image + Python line-total calculation!
                # Gated by Unified Fast-Path Precedence Guard (MUST NOT fire if turn adds new item/family!)
                if precedence.allow_displayed_ref_fast_path:
                    lines: List[str] = []
                    images: List[ImageAttachment] = []
                    v_prices: List[float] = []
                    v_skus: List[str] = []
                    r_stocks: List[float] = []
                    for p in matched_disp[:3]:
                        desc = _format_cart_item_label(p)
                        if p.price_egp is not None:
                            v_prices.append(p.price_egp)
                        if guarded_out.quantity and p.price_egp is not None and len(matched_disp) == 1:
                            line_total = round(guarded_out.quantity * p.price_egp, 2)
                            v_prices.append(line_total)
                            price_str = f"{guarded_out.quantity} × {_fmt_num(p.price_egp)} = {_fmt_num(line_total)} ج.م"
                        else:
                            price_str = f"{_fmt_num(p.price_egp)} ج.م" if p.price_egp is not None else "السعر مع عرض السعر"
                        lines.append(f"- {desc}: {price_str}")
                        v_skus.append(p.sku)
                        r_stocks.append(p.available_qty)
                        if guarded_out.wants_images or any(w in _norm_ar_profile(message) for w in ("صوره الرسم", "الرسم", "صورها", "صورتها", "صوره")):
                            prof_rec = load_profile_index_by_sku().get(p.sku.upper())
                            d_path = p.drawing_path or (prof_rec.get("drawing_path") if prof_rec else None)
                            e_url = p.image_url or (prof_rec.get("erp_image_url") if prof_rec else None)
                            if d_path or e_url:
                                images.extend(_build_dual_profile_images(p.sku, desc, e_url, d_path))

                    state.last_resolved_product = matched_disp[0]
                    if guarded_out.quantity and str(matched_disp[0].family_code or "").upper() not in TOOL_HOLDING_FAMILIES:
                        state.last_confirmed_qty = guarded_out.quantity

                    # Cumulative cart upsert ONLY when customer confirms/selects (NOT pure price/image browse!)
                    norm_sel = normalize_digits(message or "").lower()
                    explicit_price_ask = any(w in norm_sel for w in ("بكام", "سعر", "أسعار", "اسعار"))
                    is_confirming_pick = bool(
                        len(matched_disp) == 1
                        and (
                            (guarded_out.quantity and guarded_out.quantity > 0)
                            or (bool(state.quotation_cart) and not explicit_price_ask and not guarded_out.wants_images)
                            or (_has_selection_verb(message) and not explicit_price_ask)
                        )
                    )
                    if is_confirming_pick:
                        p_sel = matched_disp[0]
                        sel_fam = str(p_sel.family_code or "").upper()
                        if guarded_out.quantity and guarded_out.quantity > 0:
                            sel_qty = int(guarded_out.quantity)
                        elif state.quotation_cart or sel_fam in TOOL_HOLDING_FAMILIES:
                            sel_qty = 1
                        else:
                            sel_qty = int(state.last_confirmed_qty or 1)
                        _upsert_cart_item(state, p_sel, sel_qty)

                    closing = "محتاج كام بنطة منها؟"
                    if guarded_out.quantity:
                        if 0 < matched_disp[0].available_qty < guarded_out.quantity:
                            closing = f"المتاح حالياً في المخزن {_fmt_num(matched_disp[0].available_qty)} قطعة بس، تحب أجهزلك بيهم؟"
                        else:
                            closing = f"تحب أجهزلك عرض سعر بالـ {guarded_out.quantity} قطع؟"
                    elif len(state.quotation_cart) >= 2 and is_confirming_pick:
                        closing = "تمام اتضافت لطلبك، تحب أجهزلك عرض السعر بكل الأصناف دلوقتي؟"

                    extra = ("\n" + " ".join(secondary_answers)) if secondary_answers else ""
                    return (
                        DialogDecision(
                            action="fast_path_reply",
                            dialog_rule_fired="displayed_reference_resolved_fast_path",
                            fast_path=True,
                            fast_path_bubbles=["\n".join(lines) + f"{extra}\n\n{closing}"],
                            fast_path_images=images,
                            resolved_products=matched_disp,
                            verified_prices=v_prices,
                            verified_skus=v_skus,
                            recommended_stocks=r_stocks,
                            images_to_attach=images,
                            secondary_answers_ar=secondary_answers,
                        ),
                        [],
                        None,
                        0.0,
                    )

        # 9. Ambiguous numbers check (e.g., "بول نوز كعب ٣ طول ٦،١٢")
        if guarded_out.ambiguous_numbers:
            return (
                DialogDecision(
                    action="ask_ambiguous_number",
                    dialog_rule_fired="ambiguous_number_clarification",
                    ambiguous_numbers=guarded_out.ambiguous_numbers,
                ),
                [],
                None,
                0.0,
            )

        # 9b. Deterministic Profile / Decorative / V-Engraving Visual Index Matcher (`data/profile_index.json`)
        #     Attaches `active_skill="profile_bits"` and dual visual assets (drawing + real ERP photo).
        #     Strictly bypassed for standard cutting bits (EM/FEM/SEM/REM/BM/ALEM/ALV/BN/TBN) -> 0 extra tokens.
        is_profile_q, prof_group, prof_is_broad = _detect_profile_intent_and_group(
            message, guarded_out.items, guarded_out
        )
        if is_profile_q:
            prof_res = self._handle_profile_index_turn(
                message=message,
                items=guarded_out.items,
                guarded_out=guarded_out,
                state=state,
                target_group=prof_group,
                is_broad=prof_is_broad,
                already_confirmed=already_confirmed,
                secondary_answers=secondary_answers,
            )
            if prof_res is not None:
                return prof_res

        # Track optional On-Demand Skill (strictly None on standard catalog/spec/quotation turns!)
        selected_skill: Optional[str] = None
        is_explicit_rec = _is_explicit_recommendation_ask(message)
        has_depth_or_shank = bool(
            already_confirmed.get("board_thickness_mm") is not None
            or already_confirmed.get("cel_mm") is not None
            or already_confirmed.get("shank_d_mm") is not None
        )
        has_family_or_wp_ctx = bool(
            already_confirmed.get("workpiece") or already_confirmed.get("family_code")
        )

        # 9c. Marble / Granite Dry-Cutting Guard (wa_zvt7qya):
        # Block existence_check / drill dump when customer explicitly wants DRY marble/granite cutting.
        # Wet marble/granite requests (without dry cues) continue to M&G_TOOL search normally.
        if _is_marble_dry_cutting_ask(message, guarded_out.items, already_confirmed):
            return (
                DialogDecision(
                    action="fast_path_reply",
                    dialog_rule_fired="marble_dry_cutting_guard_fast_path",
                    fast_path=True,
                    fast_path_bubbles=[
                        "يا هندسة عندنا بنط ألمظ مخصصة للرخام والجرانيت، لكن كلها بتحتاج تبريد مية مستمر 100% أثناء الشغل — للأسف مفيش عندنا بنط رخام أو جرانيت للشغل على الناشف لأن الحرارة العالية بتحرق وتدمر البنطة فوراً. لو تقدر تجهز تبريد مية مستمر قولي قطر الحفر والكعب عشان أرشحلك المناسب؟"
                    ],
                    already_confirmed_specs=already_confirmed,
                    secondary_answers_ar=secondary_answers,
                ),
                [],
                None,
                0.0,
            )

        # 9d. Wet Marble / Granite Routing (wa_d60bvbn T1):
        # Remap DRILL / generic cutting families to M&G_TOOL diamond marble/granite bits (with mandatory 100% water cooling fact)
        # ONLY when stone/marble/granite is requested WITHOUT dry-cutting cues. Regular wood/metal drilling stays DRILL!
        is_wet_marble = _is_wet_marble_granite_ask(message, guarded_out.items, already_confirmed)
        if is_wet_marble:
            if not guarded_out.items:
                guarded_out.items.append(
                    RequestedItemSpec(
                        family_code="M&G_TOOL",
                        workpiece="marble",
                        ced_mm=already_confirmed.get("ced_mm"),
                        shank_d_mm=already_confirmed.get("shank_d_mm"),
                        field_sources={"family_code": "explicit", "workpiece": "explicit"},
                    )
                )
            else:
                for it in guarded_out.items:
                    f_u = str(it.family_code or "").upper()
                    if f_u in ("", "DRILL", "HB", "EM", "FEM", "SEM", "REM", "BN", "TBN"):
                        it.family_code = "M&G_TOOL"
                        it.field_sources["family_code"] = "explicit"
                    if not it.workpiece:
                        it.workpiece = "marble"
                        it.field_sources.setdefault("workpiece", "explicit")
            already_confirmed["family_code"] = "M&G_TOOL"
            already_confirmed.setdefault("workpiece", "marble")

        # 9e. 3D Carving (TBN) Protection (wa_ccqgcmn T1):
        # If customer explicitly asks for 3D relief carving (أويمة / بارز وغائر / carving_3d),
        # never let "ضلفة باب" misroute family_code to PROFILE — keep TBN/3D carving!
        norm_3d = _norm_ar_profile(message)
        is_explicit_3d_carving = bool(
            any(w in norm_3d for w in ("اويمه", "اويمة", "بارز وغائر", "بارز وغاءر", "3d", "ثري دي", "ثرى دى"))
            or any(str(it.operation or "").lower() == "carving_3d" for it in guarded_out.items)
        )
        if is_explicit_3d_carving:
            for it in guarded_out.items:
                if str(it.family_code or "").upper() in ("PROFILE", "BB", ""):
                    it.family_code = "TBN"
                    it.field_sources["family_code"] = "explicit"
            if str(already_confirmed.get("family_code") or "").upper() in ("PROFILE", "BB", ""):
                already_confirmed["family_code"] = "TBN"

        # 10. Incomplete recommendation (bundle ONLY still-missing fields; NEVER re-ask confirmed specs!)
        # Tool-holding items (COLLET/NUT/EXT_HOLDER/SPANNER) with known er_series or shank do NOT need workpiece/board_thickness!
        is_ready_tool_holding = any(
            str(it.family_code or "").upper() in ("COLLET", "NUT", "EXT_HOLDER", "SPANNER")
            and (it.er_series is not None or it.shank_d_mm is not None)
            for it in guarded_out.items
        )
        is_mixed_bit_with_spanner = (
            len(guarded_out.items) >= 2
            and any(str(it.family_code or "").upper() == "SPANNER" for it in guarded_out.items)
            and any(it.ced_mm is not None for it in guarded_out.items)
        )
        is_cladding_90_ready = _is_cladding_90_bending_ask(message, guarded_out.items)
        is_wet_marble_ready = bool(
            is_wet_marble and any(it.ced_mm is not None or it.shank_d_mm is not None for it in guarded_out.items)
        )
        if guarded_out.intent == "recommendation_incomplete" and not (
            is_ready_tool_holding or is_mixed_bit_with_spanner or is_cladding_90_ready or is_wet_marble_ready
        ):
            missing: List[str] = []
            if not already_confirmed.get("workpiece"):
                missing.append("workpiece")
            if already_confirmed.get("ced_mm") is None:
                missing.append("ced_mm")
            if already_confirmed.get("shank_d_mm") is None:
                missing.append("shank_d_mm")
            if already_confirmed.get("board_thickness_mm") is None and already_confirmed.get("cel_mm") is None:
                missing.append("board_thickness_mm")

            # Explicit recommendation ask ("رشحلي" / "شوفلي" / "الأنسب") when material + depth/shank are known
            # -> Skip missing-diameter gate and recommend directly from matching in-stock options!
            if missing and is_explicit_rec and has_family_or_wp_ctx and has_depth_or_shank:
                selected_skill = "sales_and_objections"
                if not guarded_out.items:
                    guarded_out.items = [
                        RequestedItemSpec(
                            family_code=already_confirmed.get("family_code"),
                            tool_material=already_confirmed.get("tool_material"),
                            workpiece=already_confirmed.get("workpiece"),
                            operation=already_confirmed.get("operation"),
                            ced_mm=already_confirmed.get("ced_mm"),
                            shank_d_mm=already_confirmed.get("shank_d_mm"),
                            cel_mm=already_confirmed.get("cel_mm"),
                            board_thickness_mm=already_confirmed.get("board_thickness_mm"),
                            flutes=already_confirmed.get("flutes"),
                        )
                    ]
                missing = []

            if missing:
                missing_sig = "|".join(sorted(missing))
                norm_msg = normalize_digits(message or "").lower()
                has_family_or_wp = has_family_or_wp_ctx
                is_browse_phrase = any(p in norm_msg for p in BROWSE_ESCAPE_PHRASES)
                is_repeat_ask = bool(state.last_asked_missing_sig and state.last_asked_missing_sig == missing_sig)

                if precedence.allow_browse_escape and has_family_or_wp and (is_browse_phrase or is_repeat_ask):
                    browse_spec = RequestedItemSpec(
                        family_code=already_confirmed.get("family_code"),
                        tool_material=already_confirmed.get("tool_material"),
                        workpiece=already_confirmed.get("workpiece"),
                        operation=already_confirmed.get("operation"),
                        ced_mm=already_confirmed.get("ced_mm"),
                        shank_d_mm=already_confirmed.get("shank_d_mm"),
                        flutes=already_confirmed.get("flutes"),
                    )
                    cands = self.matcher.search(browse_spec, top_k=40)
                    skus = [c.item_code for c in cands]
                    live_map, erp_err, erp_ms = self.erp.fetch_items_live(skus) if skus else ({}, None, 0.0)
                    in_stock_cands = [
                        c for c in cands
                        if (not erp_err) and live_map.get(c.item_code) and live_map[c.item_code].in_stock
                    ]
                    known_depth = (
                        already_confirmed.get("board_thickness_mm")
                        if already_confirmed.get("board_thickness_mm") is not None
                        else already_confirmed.get("cel_mm")
                    )
                    if known_depth is not None and float(known_depth) > 0:
                        depth_ok = [
                            c
                            for c in in_stock_cands
                            if c.cel_mm is not None and float(c.cel_mm) >= float(known_depth) - 0.05
                        ]
                        if not depth_ok:
                            max_cel = max(
                                (float(c.cel_mm) for c in in_stock_cands if c.cel_mm is not None),
                                default=0.0,
                            )
                            max_note = (
                                f" (أطول سلاح متاح حالياً {_fmt_num(max_cel)} مم)"
                                if max_cel > 0
                                else ""
                            )
                            state.pending_question_fields = missing
                            state.pending_spec_field = missing[0] if len(missing) == 1 else None
                            state.last_asked_missing_sig = None
                            return (
                                DialogDecision(
                                    action="browse_available_options",
                                    dialog_rule_fired="browse_escape_or_anti_repeat_fast_path",
                                    fast_path=True,
                                    fast_path_bubbles=[
                                        f"للأسف يا هندسة مفيش حالياً في المخزن بنط في الفئة دي طول سلاحها يغطي {_fmt_num(float(known_depth))} مم{max_note}. تحب نشوفلك عمق أقل أو خامة تانية؟"
                                    ],
                                    missing_fields=missing,
                                    already_confirmed_specs=already_confirmed,
                                    existence_summary={
                                        "available_shanks_mm": [],
                                        "available_diameters_mm": [],
                                        "requested_depth_mm": float(known_depth),
                                        "max_available_cel_mm": max_cel,
                                    },
                                    secondary_answers_ar=secondary_answers,
                                ),
                                [],
                                None,
                                erp_ms,
                            )
                        in_stock_cands = depth_ok

                    in_stock_shanks = sorted({c.shank_d_mm for c in in_stock_cands if c.shank_d_mm is not None})
                    in_stock_diams = sorted({c.ced_mm for c in in_stock_cands if c.ced_mm is not None})

                    # Single-option browse_escape: when ONLY ONE in-stock diameter covers the known depth/shank,
                    # NEVER ask "محتاج أنهي قطر فيهم؟" — recommend that in-stock product directly!
                    if len(in_stock_diams) == 1 and has_depth_or_shank:
                        selected_skill = "sales_and_objections"
                        rec_spec = RequestedItemSpec(
                            family_code=already_confirmed.get("family_code"),
                            tool_material=already_confirmed.get("tool_material"),
                            workpiece=already_confirmed.get("workpiece"),
                            operation=already_confirmed.get("operation"),
                            ced_mm=in_stock_diams[0],
                            shank_d_mm=already_confirmed.get("shank_d_mm"),
                            cel_mm=already_confirmed.get("cel_mm"),
                            board_thickness_mm=already_confirmed.get("board_thickness_mm"),
                            flutes=already_confirmed.get("flutes"),
                            field_sources={"ced_mm": "inferred"},
                        )
                        guarded_out.items = [rec_spec]
                        missing = []
                    elif in_stock_shanks or in_stock_diams:
                        parts_ar: List[str] = []
                        if in_stock_shanks:
                            sh_str = "، ".join(f"{_fmt_num(x)} مم" for x in in_stock_shanks[:8])
                            parts_ar.append(f"الكعوب المتاحة حالياً في المخزن: {sh_str}")
                        if in_stock_diams and "ced_mm" in missing:
                            dm_str = "، ".join(f"{_fmt_num(x)} مم" for x in in_stock_diams[:8])
                            parts_ar.append(f"والأقطار المتاحة: {dm_str}")
                        # Respect already-known depth/thickness: NEVER re-ask for board_thickness_mm when known!
                        if "board_thickness_mm" in missing:
                            if "shank_d_mm" not in missing:
                                ask_tail = "سمك اللوح عندك كام مم؟"
                            else:
                                ask_tail = "محتاج أنهي كعب فيهم وسمك اللوح عندك كام مم؟"
                        else:
                            if "shank_d_mm" in missing and "ced_mm" in missing:
                                ask_tail = "محتاج أنهي كعب وقطر فيهم؟"
                            elif "shank_d_mm" in missing:
                                ask_tail = "محتاج أنهي كعب فيهم؟"
                            elif "ced_mm" in missing:
                                ask_tail = "محتاج أنهي قطر فيهم؟"
                            else:
                                ask_tail = "محتاج أنهي مقاس فيهم؟"
                        state.pending_question_fields = missing
                        state.pending_spec_field = missing[0] if len(missing) == 1 else None
                        state.last_asked_missing_sig = None
                        return (
                            DialogDecision(
                                action="browse_available_options",
                                dialog_rule_fired="browse_escape_or_anti_repeat_fast_path",
                                fast_path=True,
                                fast_path_bubbles=[f"المتاح عندنا حالياً يا هندسة — {'، '.join(parts_ar)}. {ask_tail}"],
                                missing_fields=missing,
                                already_confirmed_specs=already_confirmed,
                                existence_summary={
                                    "available_shanks_mm": in_stock_shanks,
                                    "available_diameters_mm": in_stock_diams,
                                },
                                secondary_answers_ar=secondary_answers,
                            ),
                            [],
                            None,
                            erp_ms,
                        )

            if missing:
                state.pending_question_fields = missing
                state.pending_spec_field = missing[0] if len(missing) == 1 else None
                state.last_asked_missing_sig = missing_sig
                return (
                    DialogDecision(
                        action="ask_missing_specs",
                        dialog_rule_fired="bundle_missing_specs_one_message",
                        missing_fields=missing,
                        already_confirmed_specs=already_confirmed,
                        short_fact_ar=_select_once_per_session_fact(message, guarded_out, state),
                        secondary_answers_ar=secondary_answers,
                    ),
                    [],
                    None,
                    0.0,
                )

        # Also activate sales_and_objections skill when customer explicitly asks for a recommendation
        # even if Reader classified the turn as direct_product!
        if is_explicit_rec and has_family_or_wp_ctx and has_depth_or_shank:
            selected_skill = "sales_and_objections"
            if not guarded_out.items:
                guarded_out.items = [
                    RequestedItemSpec(
                        family_code=already_confirmed.get("family_code"),
                        tool_material=already_confirmed.get("tool_material"),
                        workpiece=already_confirmed.get("workpiece"),
                        operation=already_confirmed.get("operation"),
                        ced_mm=already_confirmed.get("ced_mm"),
                        shank_d_mm=already_confirmed.get("shank_d_mm"),
                        cel_mm=already_confirmed.get("cel_mm"),
                        board_thickness_mm=already_confirmed.get("board_thickness_mm"),
                        flutes=already_confirmed.get("flutes"),
                    )
                ]

        # 10b. Multi-Bore Collet Missing ER Series (WA_R01):
        # When customer requests 2+ distinct collet bore sizes (e.g. 12, 10, 6, 8 mm) with NO ER series
        # specified (and none in session), ask for their ER series (ER16/ER20/ER25/ER32) first instead of
        # dumping 12+ prices across every ER series!
        all_items_collet_no_er = bool(guarded_out.items) and all(
            str(it.family_code or "").upper() == "COLLET" and not it.er_series
            for it in guarded_out.items
        )
        distinct_collet_bores = sorted(
            {
                round(float(it.shank_d_mm if it.shank_d_mm is not None else it.ced_mm), 3)
                for it in guarded_out.items
                if str(it.family_code or "").upper() == "COLLET"
                and (it.shank_d_mm is not None or it.ced_mm is not None)
            }
        )
        if all_items_collet_no_er and len(distinct_collet_bores) >= 2 and not (
            state.confirmed_specs and state.confirmed_specs.er_series
        ):
            state.pending_question_fields = ["er_series"]
            state.pending_spec_field = None
            bores_str = "، ".join(f"{_fmt_num(b)} مم" for b in distinct_collet_bores)
            return (
                DialogDecision(
                    action="ask_missing_specs",
                    dialog_rule_fired="multi_bore_collet_missing_er_writer",
                    fast_path=False,
                    grouped_variants=[],
                    missing_fields=["er_series"],
                    already_confirmed_specs=already_confirmed,
                    active_skill="collets_and_nuts",
                    followup_context={
                        "no_product_dump": True,
                        "requested_collet_bores_mm": distinct_collet_bores,
                        "requested_qty": guarded_out.quantity,
                        "ask_er_series_ar": (
                            f"العميل طلب كولتات بمقاسات ({bores_str}) بدون تحديد مقاس الـ ER. "
                            "اسأله الأول في سؤال واحد قصير عن رقم الـ ER المحفور على صامولة السبندل (ER16 / ER20 / ER25 / ER32) "
                            "عشان تبعتله الأسعار الصح لكل مقاس بدل سرد كل سلاسل الـ ER."
                        ),
                    },
                    secondary_answers_ar=secondary_answers,
                    requested_qty=guarded_out.quantity,
                ),
                [],
                None,
                0.0,
            )

        # 11. Product Search + Live ERPNext Enrichment
        if not guarded_out.items:
            state.pending_question_fields = ["workpiece", "ced_mm", "shank_d_mm"]
            return (
                DialogDecision(
                    action="ask_missing_specs",
                    dialog_rule_fired="no_specs_extracted_ask_all",
                    missing_fields=["workpiece", "ced_mm", "shank_d_mm"],
                ),
                [],
                None,
                0.0,
            )

        groups, erp_error, erp_ms = self.match_specs_with_live_erp(
            guarded_out.items,
            is_direct_exact_ask=(guarded_out.intent == "direct_product"),
        )
        if erp_error:
            return (
                DialogDecision(
                    action="infra_error",
                    dialog_rule_fired="erp_error_honest_fallback",
                    fast_path=True,
                    fast_path_bubbles=[
                        "معلش يا هندسة سيستم الأسعار والمخزن فيه بطء مؤقت دلوقتي، جرب تبعتلي تاني بعد لحظة وهأكدلك السعر والمتاح فوراً."
                    ],
                    error_message_ar=erp_error,
                ),
                groups,
                erp_error,
                erp_ms,
            )

        # Existence check ("عندكم بنط ألومنيوم؟") -> ONLY when BOTH ced_mm and shank_d_mm are None
        # AND NOT a direct tool-holding ER/price inquiry (NUT/EXT_HOLDER/SPANNER have no ced_mm/shank_d_mm!).
        all_dims_unspecified = all(
            (it.ced_mm is None and it.shank_d_mm is None) for it in guarded_out.items
        )
        is_direct_tool_holding_lookup = any(
            str(it.family_code or "").upper() in ("NUT", "EXT_HOLDER", "SPANNER", "COLLET")
            and (it.er_series is not None or guarded_out.wants_price)
            for it in guarded_out.items
        )
        if guarded_out.is_existence_check and all_dims_unspecified and not is_direct_tool_holding_lookup and not is_cladding_90_ready:
            in_stock_diams = sorted(
                {c.ced_mm for g in groups for c in g.candidates if c.ced_mm is not None}
            )
            diams_str = "، ".join(f"{_fmt_num(d)} مم" for d in in_stock_diams[:8])
            summary = {"available_diameters_mm": in_stock_diams, "count": sum(len(g.candidates) for g in groups)}
            return (
                DialogDecision(
                    action="confirm_existence",
                    dialog_rule_fired="existence_check_brief_confirmation",
                    fast_path=bool(in_stock_diams),
                    fast_path_bubbles=(
                        [f"أيوه يا هندسة متاح عندنا مقاسات: {diams_str}. محتاج مقاس كام وكعب كام؟"]
                        if in_stock_diams
                        else []
                    ),
                    existence_summary=summary,
                ),
                groups,
                None,
                erp_ms,
            )

        # Narrow COLLET search candidates to 0.008 when customer explicitly asks for 0.008 precision
        if "0.008" in normalize_digits(message or ""):
            for g in groups:
                if str(g.requested.family_code or "").upper() == "COLLET" and g.candidates:
                    prec_cands = [
                        c for c in g.candidates
                        if "0.008" in str(c.item_name or "") or c.precision_or_nut == 0.008
                    ]
                    if prec_cands:
                        g.candidates = prec_cands

        # Smart Grouping + Displayed Products update
        grouped_lines, new_displayed, v_prices, v_skus, r_stocks = group_candidates(groups)
        if guarded_out.topic_switch and not state.quotation_cart:
            state.last_resolved_product = None
            state.last_confirmed_qty = None
        if new_displayed:
            state.displayed_products = new_displayed
            state.pending_question_fields = []
            state.pending_spec_field = None
            state.last_asked_missing_sig = None
            if guarded_out.quantity and guarded_out.quantity > 0:
                state.last_confirmed_qty = int(guarded_out.quantity)
            if len(new_displayed) == 1 and not state.quotation_cart:
                state.last_resolved_product = new_displayed[0]

        oos_details: List[Dict[str, Any]] = []
        exact_spec_unavailable: List[Dict[str, Any]] = []
        shortfalls: List[Dict[str, Any]] = []
        for g in groups:
            if g.exact_out_of_stock or g.out_of_stock:
                oos_item = g.out_of_stock_requested_item
                oos_details.append(
                    {
                        "requested": g.requested.model_dump(exclude_none=True),
                        "out_of_stock_item_name": oos_item.item_name if oos_item else None,
                        "out_of_stock_family": oos_item.family_code if oos_item else None,
                        "has_same_app_alternatives": bool(g.alternatives),
                    }
                )
            # Flag explicit requested ced_mm / shank_d_mm when ZERO returned candidates match it
            if (
                g.requested.ced_mm is not None
                and g.requested.field_sources.get("ced_mm", "explicit") == "explicit"
            ):
                req_ced = float(g.requested.ced_mm)
                has_exact_ced = any(
                    c.ced_mm is not None and abs(float(c.ced_mm) - req_ced) < 0.05
                    for c in g.candidates
                )
                if not has_exact_ced:
                    exact_spec_unavailable.append(
                        {
                            "field": "ced_mm",
                            "requested_value": req_ced,
                            "family_code": g.requested.family_code,
                            "message_ar": f"قطر {_fmt_num(req_ced)} مم غير متاح حالياً، وأقرب المقاسات المتاحة:",
                        }
                    )
            if (
                g.requested.shank_d_mm is not None
                and g.requested.field_sources.get("shank_d_mm", "explicit") == "explicit"
            ):
                req_sh = float(g.requested.shank_d_mm)
                # Strict metric vs inch separation: NEVER treat 3==3.175, 6==6.35, or 12==12.7 as equal!
                has_exact_sh = any(
                    c.shank_d_mm is not None and abs(float(c.shank_d_mm) - req_sh) < 0.05
                    for c in g.candidates
                )
                if not has_exact_sh:
                    metric_inch_pairs = {3.0: 3.175, 3.175: 3.0, 6.0: 6.35, 6.35: 6.0, 12.0: 12.7, 12.7: 12.0}
                    paired_sh = metric_inch_pairs.get(round(req_sh, 3))
                    has_paired = bool(
                        paired_sh is not None
                        and any(
                            c.shank_d_mm is not None and abs(float(c.shank_d_mm) - paired_sh) < 0.05
                            for c in g.candidates
                        )
                    )
                    if has_paired and paired_sh is not None:
                        msg_ar = (
                            f"كعب {_fmt_num(req_sh)} مم غير متاح حالياً، والمتاح كعب {_fmt_num(paired_sh)} مم فقط "
                            f"(تنبيه: المتري والبوصة غير متوافقين {_fmt_num(req_sh)} ≠ {_fmt_num(paired_sh)} ولازم كولت مطابق)."
                        )
                    else:
                        msg_ar = f"كعب {_fmt_num(req_sh)} مم غير متاح حالياً، وأقرب الكعوب المتاحة:"
                    exact_spec_unavailable.append(
                        {
                            "field": "shank_d_mm",
                            "requested_value": req_sh,
                            "family_code": g.requested.family_code,
                            "metric_inch_mismatch": has_paired,
                            "message_ar": msg_ar,
                        }
                    )
            if g.requested.er_series:
                req_er = str(g.requested.er_series).upper()
                has_exact_er = any(str(c.er_series or "").upper() == req_er for c in g.candidates)
                if not has_exact_er:
                    exact_spec_unavailable.append(
                        {
                            "field": "er_series",
                            "requested_value": req_er,
                            "family_code": g.requested.family_code,
                            "message_ar": f"مقاس {req_er} غير متاح حالياً في المخزن، والمقاسات المتاحة:",
                        }
                    )
            if g.stock_shortfall:
                shortfalls.append(
                    {
                        "requested_qty": g.requested_qty,
                        "available_qty": g.available_qty,
                    }
                )

        if not grouped_lines and oos_details:
            return (
                DialogDecision(
                    action="out_of_stock_notice",
                    dialog_rule_fired="exact_out_of_stock_no_misleading_substitute",
                    out_of_stock_details=oos_details,
                    exact_spec_unavailable=exact_spec_unavailable,
                    requested_qty=guarded_out.quantity,
                ),
                groups,
                None,
                erp_ms,
            )

        images_to_attach: List[ImageAttachment] = []
        if guarded_out.wants_images:
            for p in new_displayed[:3]:
                if p.image_url:
                    images_to_attach.append(
                        ImageAttachment(sku=p.sku, label_ar=p.family_name_ar, url=p.image_url)
                    )

        # Attach collets_and_nuts skill ONLY on tool-holding turns (cutting-bit turns stay None -> 0 extra tokens!)
        shown_fams = {gl.family_code.upper() for gl in grouped_lines if gl.family_code}
        if selected_skill is None and (shown_fams & TOOL_HOLDING_FAMILIES):
            selected_skill = "collets_and_nuts"

        # Precedence #4c: Roughing-only (REM) limitation note when customer asked for cutting + finishing (persisted in state.wants_finishing)
        if state.wants_finishing and "REM" in shown_fams and not (shown_fams & {"EM", "FEM", "SEM"}):
            secondary_answers = list(secondary_answers) + [
                "ملحوظة: بنطة التكسير المشرشرة (REM) مخصصة للتخشين والتكسير السريع وبتترك حافة خشنة، فبتحتاج تشطيب خفيف بعدها عشان التنعيم."
            ]

        return (
            DialogDecision(
                action="show_products",
                dialog_rule_fired="smart_grouped_products",
                grouped_variants=grouped_lines,
                out_of_stock_details=oos_details,
                exact_spec_unavailable=exact_spec_unavailable,
                stock_shortfalls=shortfalls,
                verified_prices=v_prices,
                verified_skus=v_skus,
                recommended_stocks=r_stocks,
                images_to_attach=images_to_attach,
                short_fact_ar=_select_once_per_session_fact(message, guarded_out, state),
                active_skill=selected_skill,
                secondary_answers_ar=secondary_answers,
                requested_qty=guarded_out.quantity,
            ),
            groups,
            None,
            erp_ms,
        )

    def _try_pre_reader_fast_path(
        self,
        message: str,
        state: SessionState,
    ) -> Optional[ReaderOutput]:
        """
        Pure-Python Pre-Reader Fast-Path ($0.00, <5 ms) strictly for unambiguous exact/normalized turns:
        (0) emergency safety triggers (with preventive-phrasing false-positive protection)
        (a) bare greetings when no active pending question
        (b) bare affirmatives ONLY when confirming quotation / post-quotation reuse / resolved product+qty / active troubleshooting Turn 2+
        (c) bare explicit SKU requests when an active/ordered product exists
        """
        if _is_pre_reader_safety_emergency(message):
            return ReaderOutput(intent="troubleshooting", troubleshooting_symptom="safety_emergency")

        if (
            _is_bare_greeting(message)
            and not state.pending_question_fields
            and state.commercial_stage == "inquiry"
        ):
            return ReaderOutput(intent="chitchat")

        if _is_bare_affirmative(message):
            if state.active_intent == "troubleshooting" and state.troubleshooting_turns >= 1:
                return ReaderOutput(intent="troubleshooting", affirms_previous=True)
            if (
                state.pending_quotation_confirmation
                or (state.commercial_stage == "post_quotation" and state.created_quotation_id is not None)
                or (state.last_resolved_product is not None and state.last_confirmed_qty is not None)
            ):
                return ReaderOutput(intent="quotation_request", affirms_previous=True)

        if _is_bare_sku_request(message) and (
            (state.last_created_quotation and state.last_created_quotation.get("items"))
            or state.last_resolved_product is not None
            or bool(state.quotation_cart)
            or bool(state.displayed_products)
        ):
            return ReaderOutput(intent="product_followup")

        return None

    def run_turn(
        self,
        message: str,
        *,
        session_id: str = "default",
        state: Optional[SessionState] = None,
        persist_session: bool = True,
        log_telemetry: bool = True,
        dry_run_erp_writes: Optional[bool] = None,
    ) -> Tuple[TurnResponse, SessionState]:
        """Full 3-Stage Phase 2 Turn Pipeline: (Pre-Reader Fast-Path or Reader) -> Guard/Engine -> Writer/Scoped Guard -> SQLite Telemetry."""
        t_total = time.perf_counter()
        cur_state = (
            state.model_copy(deep=True)
            if state is not None
            else self.telemetry.get_session(session_id)
        )
        cur_state.session_id = session_id
        before_state = cur_state.model_copy(deep=True)

        # Stage 1: Deterministic Pre-Reader Fast-Path ($0.00, <5 ms) OR AI Reader
        pre_reader_out = self._try_pre_reader_fast_path(message, cur_state)
        if pre_reader_out is not None:
            reader_out, reader_ms, total_usage = pre_reader_out, 0.0, LLMUsage()
        else:
            reader_out, reader_ms, total_usage = self.reader.read_with_usage(
                message, state=cur_state, recent_turns=cur_state.recent_turns
            )

        # Stage 2: Number & Unit Guard
        cust_msgs = [t.get("content", "") for t in cur_state.recent_turns if t.get("role") == "user"]
        cust_msgs.append(message)
        if not reader_out.llm_error:
            guarded_out, stripped, normalized = apply_number_and_unit_guard(
                reader_out, cust_msgs, state=cur_state
            )
            # Deterministically bind bare-number reply to pending_spec_field (e.g., "35" -> board_thickness_mm)
            _bind_pending_spec_number(message, guarded_out, cur_state)
            # Ground tool_material from catalog_clean.json when exact_sku is known; preserve confirmed workpiece
            # ONLY when the current turn has NOT switched to an incompatible family/operation.
            for it in guarded_out.items:
                prior_for_ground = (
                    None
                    if (cur_state.confirmed_specs and _is_incompatible_family_or_op_switch(it, cur_state.confirmed_specs))
                    else cur_state.confirmed_specs
                )
                _ground_spec_from_catalog(it, prior_for_ground)
        else:
            guarded_out, stripped, normalized = reader_out, [], []

        # Update recent turns & non-destructive topic_switch state handling
        cur_state.recent_turns.append({"role": "user", "content": message})
        prev_er = cur_state.confirmed_specs.er_series if cur_state.confirmed_specs else None
        cur_det_er = _extract_er_series(message)
        if not cur_det_er:
            for _it in guarded_out.items:
                if _it.er_series:
                    cur_det_er = _it.er_series
                    break
        if not guarded_out.llm_error and not guarded_out.topic_switch:
            cur_state.active_intent = guarded_out.intent
            if guarded_out.items and guarded_out.intent in ("direct_product", "recommendation_incomplete", "troubleshooting"):
                cur_state.confirmed_specs = guarded_out.items[0].model_copy(deep=True)
            eff_er = cur_det_er or prev_er
            if eff_er:
                if cur_state.confirmed_specs is None:
                    cur_state.confirmed_specs = RequestedItemSpec(
                        er_series=eff_er,
                        field_sources={"er_series": "explicit" if cur_det_er else "context"},
                    )
                elif not cur_state.confirmed_specs.er_series:
                    cur_state.confirmed_specs.set_with_provenance(
                        "er_series", eff_er, "explicit" if cur_det_er else "context"
                    )
        elif not guarded_out.llm_error and guarded_out.topic_switch and not cur_state.quotation_cart:
            cur_state.last_resolved_product = None
            cur_state.last_confirmed_qty = None

        # Stage 2: Dialog Decision (Resolver + Matcher + Live ERPNext + Smart Grouping + Fast-Path)
        decision, groups, erp_error, erp_ms = self.build_dialog_decision(
            message, guarded_out, cur_state, dry_run_erp_writes=dry_run_erp_writes
        )

        # Stage 3: Writer + Scoped Guard (skipped when deterministic Fast-Path handles it!)
        writer_ms = 0.0
        raw_writer_dict: Optional[Dict[str, Any]] = None
        guard_status = "fast_path"
        guard_rejections: List[str] = []

        if decision.fast_path and decision.fast_path_bubbles:
            bubbles = list(decision.fast_path_bubbles)[:2]
            images = list(decision.fast_path_images)
        else:
            w_out, raw_writer_dict, guard_status, guard_rejections, writer_ms, w_usage = (
                self.writer.write_checked(
                    user_message=message,
                    decision=decision,
                    commercial_stage=cur_state.commercial_stage,
                )
            )
            total_usage = total_usage.add(w_usage)
            bubbles = w_out.bubbles
            images = w_out.images or decision.images_to_attach

        cur_state.recent_turns.append({"role": "assistant", "content": "\n".join(bubbles)})
        if len(cur_state.recent_turns) > 12:
            cur_state.recent_turns = cur_state.recent_turns[-12:]

        total_ms = (time.perf_counter() - t_total) * 1000.0
        error_state = guarded_out.llm_error or erp_error
        state_diff = _compute_state_diff(before_state, cur_state)
        state_diff["session_state"] = {
            "active_intent": cur_state.active_intent,
            "confirmed_specs": (
                cur_state.confirmed_specs.model_dump(exclude_none=True)
                if cur_state.confirmed_specs
                else None
            ),
            "pending_question_fields": cur_state.pending_question_fields,
            "displayed_products": [p.model_dump(exclude_none=True) for p in cur_state.displayed_products],
            "quotation_cart": [c.model_dump() for c in cur_state.quotation_cart],
            "customer_info": cur_state.customer_info.model_dump(exclude_none=True),
            "pending_quotation_confirmation": cur_state.pending_quotation_confirmation,
            "created_quotation_id": cur_state.created_quotation_id,
            "commercial_stage": cur_state.commercial_stage,
        }

        trace_id: Optional[int] = None
        if log_telemetry:
            trace_id = self.telemetry.log_trace(
                session_id=session_id,
                user_message=message,
                reader_data={
                    "output": guarded_out.model_dump(),
                    "stripped_hallucinated_numbers": stripped,
                    "normalized_units": normalized,
                },
                state_diff=state_diff,
                matcher_erp={
                    "groups": [g.model_dump() for g in groups],
                    "erp_error": erp_error,
                },
                dialog_rule_fired=decision.dialog_rule_fired,
                fast_path=decision.fast_path,
                dialog_decision=decision.model_dump(),
                raw_writer=raw_writer_dict,
                checked_reply={
                    "bubbles": bubbles,
                    "images": [img.model_dump() for img in images],
                },
                guard_status=guard_status,
                guard_rejections=guard_rejections,
                reader_latency_ms=reader_ms,
                erp_latency_ms=erp_ms,
                writer_latency_ms=writer_ms,
                total_latency_ms=total_ms,
                usage=total_usage,
                error_state=error_state,
            )

        if persist_session:
            self.telemetry.save_session(cur_state)

        resp = TurnResponse(
            session_id=session_id,
            bubbles=bubbles,
            images=images,
            fast_path=decision.fast_path,
            dialog_rule_fired=decision.dialog_rule_fired,
            verified_prices=decision.verified_prices,
            verified_skus=decision.verified_skus,
            recommended_stocks=decision.recommended_stocks,
            guard_status=guard_status,
            guard_rejections=guard_rejections,
            reader_latency_ms=round(reader_ms, 1),
            erp_latency_ms=round(erp_ms, 1),
            writer_latency_ms=round(writer_ms, 1),
            total_latency_ms=round(total_ms, 1),
            usage=total_usage,
            trace_id=trace_id,
            error=error_state,
        )
        return resp, cur_state


_DEFAULT_ENGINE: Optional[CoreEngine] = None


def get_engine() -> CoreEngine:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        _DEFAULT_ENGINE = CoreEngine()
    return _DEFAULT_ENGINE


def run_turn(
    message: str,
    *,
    session_id: str = "eval",
    state: Optional[SessionState] = None,
) -> Tuple[Dict[str, Any], SessionState]:
    """Eval-friendly wrapper returning (TurnResponse dict, updated SessionState)."""
    eng = get_engine()
    resp, new_state = eng.run_turn(
        message,
        session_id=session_id,
        state=state,
        persist_session=False,
        log_telemetry=True,
    )
    return resp.model_dump(), new_state


def match_and_price(spec_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic Layer-2 entrypoint for evals/run_eval.py."""
    eng = get_engine()
    specs = legacy_exp_to_specs(spec_dict)
    groups, erp_error, erp_ms = eng.match_specs_with_live_erp(specs)
    candidates: List[Dict[str, Any]] = []
    for g in groups:
        for c in g.candidates:
            candidates.append(
                {
                    "item_code": c.item_code,
                    "item_name": c.item_name,
                    "family_code": c.family_code,
                    "material_code": c.material_code,
                    "ced_mm": c.ced_mm,
                    "shank_d_mm": c.shank_d_mm,
                    "cel_mm": c.cel_mm,
                    "oal_mm": c.oal_mm,
                    "is_double_ended": c.is_double_ended,
                    "score": c.score,
                    "price_egp": c.live.price_egp if c.live else None,
                    "stock": c.live.unreserved_stock if c.live else 0.0,
                    "image_url": c.live.image_url if c.live else None,
                }
            )
    return {
        "candidates": candidates,
        "groups": [g.model_dump() for g in groups],
        "erp_error": erp_error,
        "erp_latency_ms": erp_ms,
    }


def legacy_exp_to_specs(exp: Dict[str, Any]) -> List[RequestedItemSpec]:
    """Translate a legacy exam `exp` dict (or native RequestedItemSpec dict) into RequestedItemSpec list."""
    if not exp:
        return []
    if any(k in exp for k in ("family_code", "ced_mm", "shank_d_mm", "tool_material", "workpiece")):
        return [RequestedItemSpec.model_validate(exp)]

    grp_map = {
        "PLY": {"workpiece": "plywood"},
        "MDF": {"workpiece": "mdf"},
        "ALU": {"workpiece": "aluminum", "family_code": "ALEM", "flutes": 1},
        "ACR": {"workpiece": "acrylic", "family_code": "ALEM", "flutes": 1},
        "WOOD": {"workpiece": "natural_wood", "tool_material": "HSS"},
        "HSS": {"tool_material": "HSS"},
        "CUT": {"family_code": "EM"},
        "ARDIN": {"brand_or_alloy": "AD"},
        "AD": {"brand_or_alloy": "AD"},
        "FINE": {"family_code": "RE"},
        "ROUGH": {"family_code": "REM"},
        "SURF": {"family_code": "SURFACING"},
        "COLL": {"family_code": "COLLET"},
        "COLLET": {"family_code": "COLLET"},
        "V": {"family_code": "V"},
        "SBN": {"family_code": "SBN"},
        "BB": {"family_code": "BB"},
        "BN": {"family_code": "BN"},
        "TBN": {"family_code": "TBN"},
        "TEM": {"family_code": "TEM"},
        "EM": {"family_code": "EM"},
        "FEM": {"family_code": "FEM"},
        "SEM": {"family_code": "SEM"},
        "REM": {"family_code": "REM"},
        "ALEM": {"family_code": "ALEM"},
        "PROFILE": {"family_code": "PROFILE"},
    }
    base: Dict[str, Any] = {}
    raw_grp = str(exp.get("grp") or "").upper()
    if raw_grp:
        first_token = raw_grp.split("|")[0].strip()
        if first_token in grp_map:
            base.update(grp_map[first_token])
        elif first_token:
            base["family_code"] = first_token

    fams = exp.get("fams")
    if isinstance(fams, list) and fams and "family_code" not in base:
        base["family_code"] = str(fams[0])

    if exp.get("mat") or exp.get("only_mat"):
        m = str(exp.get("mat") or exp.get("only_mat")).upper()
        if m in ("C", "HSS", "CW", "TCT", "CM"):
            base["tool_material"] = m
    if exp.get("shank") is not None:
        val = exp["shank"]
        base["shank_d_mm"] = float(val[0] if isinstance(val, list) else val)
    if exp.get("cel") is not None:
        val = exp["cel"]
        base["cel_mm"] = float(val[0] if isinstance(val, list) else val)
    elif exp.get("cel_min") is not None:
        base["cel_mm"] = float(exp["cel_min"])
        base["sort_preference"] = "longest_cel"
    if exp.get("oal") is not None:
        val = exp["oal"]
        base["oal_mm"] = float(val[0] if isinstance(val, list) else val)
    if exp.get("flutes") is not None:
        base["flutes"] = int(exp["flutes"])
    if exp.get("ang") is not None:
        base["angle_deg"] = float(exp["ang"])
    if exp.get("cut"):
        base["milling_direction"] = str(exp["cut"]).upper()

    ced = exp.get("ced")
    if isinstance(ced, list) and ced:
        return [RequestedItemSpec(**{**base, "ced_mm": float(c)}) for c in ced]
    if ced is not None:
        base["ced_mm"] = float(ced)
    return [RequestedItemSpec(**base)] if base else []
