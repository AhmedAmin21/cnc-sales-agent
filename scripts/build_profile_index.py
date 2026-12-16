"""
Build the visual profile-bit drawing assets & index (`data/profile_index.json` + `data/profile_drawings/*.png`)
from the 4 CNC Leaders PDF catalogs in `legacy_assets/profile_pdfs/`.

Usage:
    .venv/Scripts/python.exe scripts/build_profile_index.py
    .venv/Scripts/python.exe scripts/build_profile_index.py --vision-cap 0.03
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pymupdf
import requests
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.config import DATA_DIR, get_settings
from src.erp_client import ERPNextReadOnlyClient
from src.reader import _strip_json_fences, parse_nous_usage

PDF_SPECS: List[Tuple[str, str]] = [
    ("1-4Burin", "New Catalogue Design (1-4Burin) 2023.pdf"),
    ("Cutting Forms", "New Catalogue Design (Cutting Forms) 2023.pdf"),
    ("Sharp Knife", "New Catalogue Design (Sharp Knife) 2023.pdf"),
    ("V Engraving", "New Catalogue Design (V Engraving) 2023.pdf"),
]

DRAWINGS_DIR = DATA_DIR / "profile_drawings"
INDEX_PATH = DATA_DIR / "profile_index.json"


def _fmt_num(val: Optional[float]) -> Optional[str]:
    if val is None:
        return None
    return str(int(val)) if abs(val - round(val)) < 1e-6 else f"{val:g}"


def _load_catalog_by_6digit() -> Dict[str, List[Dict[str, Any]]]:
    cat_path = DATA_DIR / "catalog_clean.json"
    rows = json.loads(cat_path.read_text(encoding="utf-8"))
    by_num: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        code = str(row.get("item_code") or "")
        m = re.search(r"(\d{6})", code)
        if m:
            by_num[m.group(1)].append(row)
    return by_num


def _pick_primary_catalog_row(num6: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Prefer the canonical base SKU (e.g. CW-100774 over CW-100774-D10) when multiple variants share a 6-digit code."""
    for r in rows:
        code = str(r.get("item_code") or "")
        if re.fullmatch(rf"[A-Za-z&]+-{re.escape(num6)}", code):
            return r
    return rows[0]


def _extract_cards_from_pdf(pdf_path: Path, catalog_group: str) -> List[Dict[str, Any]]:
    """
    Deterministically slice 1–2 standardized bit cards per A4 page using PyMuPDF text block coordinates.
    Returns card metadata dicts with PIL-ready PNG bytes.
    """
    doc = pymupdf.open(str(pdf_path))
    raw_cards: List[Dict[str, Any]] = []

    for page_idx, page in enumerate(doc):
        pw, ph = page.rect.width, page.rect.height
        # Find all `N) <CODE>` label blocks sorted top-to-bottom
        labels: List[Tuple[float, float, str, str]] = []
        for blk in page.get_text("blocks"):
            x0, y0, x1, y1, txt = blk[0], blk[1], blk[2], blk[3], str(blk[4]).strip()
            if not txt or "الرواد" in txt or "CNCLEADERS" in txt:
                continue
            for line in txt.splitlines():
                m = re.match(r"^\s*(\d+)\)\s*([0-9A-Za-z\s\-]+?)\s*$", line.strip())
                if m:
                    raw_code = re.sub(r"\s+", " ", m.group(2).strip())
                    labels.append((y0, y1, m.group(1), raw_code))
        labels.sort(key=lambda t: t[0])

        for idx, (y0, y1, card_num, raw_code) in enumerate(labels):
            top_y = max(92.0, y0 - 22.0)
            if idx + 1 < len(labels):
                next_y0 = labels[idx + 1][0]
                bot_y = min(ph - 12.0, next_y0 - 16.0)
            else:
                bot_y = min(ph - 12.0, max(y0 + 315.0, ph - 18.0))
            clip = pymupdf.Rect(36.0, top_y, pw - 36.0, bot_y)
            pix = page.get_pixmap(clip=clip, dpi=150)
            png_bytes = pix.tobytes("png")
            m6 = re.search(r"(\d{6})", raw_code)
            num6 = m6.group(1) if m6 else raw_code
            raw_cards.append(
                {
                    "catalog_group": catalog_group,
                    "pdf_name": pdf_path.name,
                    "page": page_idx + 1,
                    "card_num": int(card_num),
                    "raw_code": raw_code,
                    "num6": num6,
                    "png_bytes": png_bytes,
                }
            )
    doc.close()
    return raw_cards


def _deterministic_tags_and_desc(
    catalog_group: str,
    cat_row: Optional[Dict[str, Any]],
) -> Tuple[List[str], str]:
    """Generate clean Egyptian Arabic workshop tags & short description at $0.00."""
    ced = cat_row.get("ced_mm") if cat_row else None
    shank = cat_row.get("shank_d_mm") if cat_row else None
    cel = cat_row.get("cel_mm") if cat_row else None
    angle = cat_row.get("angle_deg") if cat_row else None
    fam = str((cat_row or {}).get("family_code") or "")
    item_name = str((cat_row or {}).get("item_name") or "")

    dim_bits: List[str] = []
    if ced is not None:
        dim_bits.append(f"قطر {_fmt_num(ced)} مم")
    if shank is not None:
        dim_bits.append(f"كعب {_fmt_num(shank)} مم")
    if cel is not None:
        dim_bits.append(f"سلاح {_fmt_num(cel)} مم")
    dim_str = "، ".join(dim_bits)

    if catalog_group == "1-4Burin":
        tags = ["ربع دايرة", "حفر كيرف", "دوران حافة", "حلية دائرية", "1/4 Burin"]
        desc = f"بنطة ربع دايرة / حفر كيرف ({dim_str})" if dim_str else "بنطة ربع دايرة / حفر كيرف لتشكيل الحواف"
        return tags, desc

    if catalog_group == "Sharp Knife":
        tags = ["سكينة حادة", "كسر سوكة", "ضهر حية", "تشكيل حواف", "Sharp Knife"]
        if fam == "BB" or "BB" in item_name.upper():
            tags.append("بنطة BB")
        desc = f"بنطة سكينة حادة / كسر سوكة ({dim_str})" if dim_str else "بنطة سكينة حادة / كسر سوكة لتشكيل الحواف"
        return tags, desc

    if catalog_group == "V Engraving":
        tags = ["بنطة V", "حرف V", "حفر 3D", "كتابة ونقش", "V Engraving"]
        ang_val = angle
        if ang_val is None:
            m_ang = re.search(r"V(\d{2,3})", item_name, re.I)
            if m_ang:
                ang_val = float(m_ang.group(1))
        if ang_val is not None:
            tags.append(f"زاوية {_fmt_num(ang_val)}")
            desc = (
                f"بنطة حرف V زاوية {_fmt_num(ang_val)}° ({dim_str})"
                if dim_str
                else f"بنطة حرف V زاوية {_fmt_num(ang_val)}° للكتابة والنقش"
            )
        else:
            desc = f"بنطة حرف V للكتابة والنقش ({dim_str})" if dim_str else "بنطة حرف V للكتابة والنقش 3D"
        return tags, desc

    # Cutting Forms default fallback (overridden by Vision pass for matched items)
    tags = ["حلية تشكيل", "تشكيل أبواب", "حلية ضلفة", "Cutting Forms"]
    desc = f"بنطة حلية تشكيل ({dim_str})" if dim_str else "بنطة حلية تشكيل أبواب وضلف"
    return tags, desc


def _resize_png_to_jpeg_b64(png_path: Path, max_side: int = 440) -> str:
    img = Image.open(png_path).convert("RGB")
    img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _vision_tag_cutting_forms(
    entries: List[Dict[str, Any]],
    *,
    vision_cap_usd: float = 0.03,
    batch_size: int = 6,
) -> Tuple[int, float]:
    """
    One-time low-cost Vision tagging pass for matched `Cutting Forms` drawings only.
    Strictly enforces `vision_cap_usd`.
    """
    settings = get_settings()
    if not settings.nous_api_key:
        print("WARN: NOUS_API_KEY not set; skipping Vision tagging.")
        return 0, 0.0

    model = settings.reader_model_for("nous")  # google/gemini-3.1-flash-lite ($0.25/$1.50 per 1M)
    url = f"{settings.nous_base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.nous_api_key}",
        "Content-Type": "application/json",
        "User-Agent": "cnc-sales-agent/1.0",
    }

    system_prompt = (
        "You are an Egyptian CNC woodworking router-bit catalog expert. "
        "You will receive a batch of engineering dimension drawings of decorative router profile bits ('Cutting Forms'). "
        "For EACH item_code provided, inspect its drawing and return strict JSON:\n"
        '{"items": [{"item_code": "...", "arabic_shape_tags": ["...", "..."], '
        '"short_visual_desc_ar": "...", "cut_width_mm": number|null, "cut_height_mm": number|null, '
        '"shank_d_mm": number|null, "total_length_mm": number|null}]}\n'
        "Rules:\n"
        "- arabic_shape_tags: 3 to 5 concise Egyptian workshop shape tags describing the visual profile "
        "(e.g. 'حرف S', 'درجتين', 'حلية ضلفة مطبخ', 'نصف دايرة', 'كسر سوكة', 'مقوس مزدوج', 'كورنيشة', 'مجري نص دايرة', 'تشكيل أبواب').\n"
        "- short_visual_desc_ar: ONE concise Egyptian Arabic sentence (max 14 words) describing the profile shape.\n"
        "- Read dimensions ONLY if clearly printed on the drawing; otherwise return null.\n"
        "- Return ONLY valid JSON."
    )

    tagged = 0
    total_cost = 0.0

    for start in range(0, len(entries), batch_size):
        if total_cost >= vision_cap_usd * 0.92:
            print(f"STOP Vision pass: reached cap guard (${total_cost:.5f} / ${vision_cap_usd:.2f})")
            break

        batch = entries[start : start + batch_size]
        content: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "Return valid JSON for these profile bit drawings in order: "
                    + ", ".join(e["item_code"] for e in batch)
                ),
            }
        ]
        for e in batch:
            b64 = _resize_png_to_jpeg_b64(ROOT_DIR / e["drawing_path"])
            content.append({"type": "text", "text": f"item_code: {e['item_code']} (catalog: {e.get('item_name') or ''})"})
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

        body = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": 1200,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content},
            ],
        }
        resp = requests.post(url, headers=headers, json=body, timeout=45)
        resp.raise_for_status()
        data = resp.json()
        usage = parse_nous_usage(data)
        total_cost += float(usage.cost_usd or 0.0)

        raw_txt = data["choices"][0]["message"]["content"]
        parsed = json.loads(_strip_json_fences(raw_txt))
        by_code = {str(it.get("item_code", "")).strip(): it for it in (parsed.get("items") or [])}

        for e in batch:
            it = by_code.get(e["item_code"])
            if not it:
                continue
            tags = [str(t).strip() for t in (it.get("arabic_shape_tags") or []) if str(t).strip()]
            if tags:
                e["arabic_shape_tags"] = tags[:6]
            desc = str(it.get("short_visual_desc_ar") or "").strip()
            if desc:
                e["short_visual_desc_ar"] = desc
            for fld in ("cut_width_mm", "cut_height_mm", "shank_d_mm", "total_length_mm"):
                v = it.get(fld)
                if isinstance(v, (int, float)) and v > 0 and e.get(fld) is None:
                    e[fld] = round(float(v), 2)
            tagged += 1

    return tagged, round(total_cost, 6)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build profile bit drawings & visual index.")
    parser.add_argument("--pdf-dir", default="legacy_assets/profile_pdfs", help="Directory containing the 4 PDFs")
    parser.add_argument("--skip-vision", action="store_true", help="Skip Vision tagging ($0.00 mode)")
    parser.add_argument("--vision-cap", type=float, default=0.03, help="Hard USD cap for Vision tagging")
    args = parser.parse_args()

    pdf_dir = ROOT_DIR / args.pdf_dir
    for _, fname in PDF_SPECS:
        if not (pdf_dir / fname).is_file():
            raise FileNotFoundError(f"Missing required PDF: {pdf_dir / fname}")

    DRAWINGS_DIR.mkdir(parents=True, exist_ok=True)
    cat_by_num = _load_catalog_by_6digit()

    # 1. Slice all cards from all 4 PDFs
    all_entries: List[Dict[str, Any]] = []
    stats_per_pdf: Dict[str, Dict[str, Any]] = {}
    all_matched_skus: List[str] = []

    for group_name, fname in PDF_SPECS:
        pdf_path = pdf_dir / fname
        cards = _extract_cards_from_pdf(pdf_path, group_name)

        # Group by num6 within this PDF to handle duplicate variants (e.g. O vs N -> keep last as primary)
        counts_by_num: Dict[str, int] = defaultdict(int)
        for c in cards:
            counts_by_num[c["num6"]] += 1
        seen_by_num: Dict[str, int] = defaultdict(int)

        matched_cnt = 0
        unmatched_codes: List[str] = []

        for c in cards:
            num6 = c["num6"]
            seen_by_num[num6] += 1
            is_older_dup = counts_by_num[num6] > 1 and seen_by_num[num6] < counts_by_num[num6]

            cat_rows = cat_by_num.get(num6) or []
            cat_row = _pick_primary_catalog_row(num6, cat_rows) if cat_rows else None
            in_catalog = cat_row is not None
            base_code = str(cat_row["item_code"]) if cat_row else num6

            # Keep newer/second card as primary `<item_code>`, preserve earlier duplicate with `_O` suffix
            entry_code = f"{base_code}_O" if is_older_dup else base_code
            safe_fname = re.sub(r"[^A-Za-z0-9_\-\.]", "_", entry_code) + ".png"
            out_png = DRAWINGS_DIR / safe_fname
            out_png.write_bytes(c["png_bytes"])

            if in_catalog and not is_older_dup:
                matched_cnt += 1
                all_matched_skus.append(base_code)
            elif not in_catalog and not is_older_dup:
                unmatched_codes.append(num6)

            tags, desc = _deterministic_tags_and_desc(group_name, cat_row)
            all_entries.append(
                {
                    "item_code": entry_code,
                    "base_sku": base_code if in_catalog else None,
                    "pdf_code": num6,
                    "is_variant_old": is_older_dup,
                    "catalog_group": group_name,
                    "in_catalog": in_catalog,
                    "item_name": str(cat_row.get("item_name")) if cat_row else None,
                    "family_code": str(cat_row.get("family_code")) if cat_row else None,
                    "shank_d_mm": cat_row.get("shank_d_mm") if cat_row else None,
                    "cut_width_mm": cat_row.get("ced_mm") if cat_row else None,
                    "cut_height_mm": cat_row.get("cel_mm") if cat_row else None,
                    "total_length_mm": cat_row.get("oal_mm") if cat_row else None,
                    "arabic_shape_tags": tags,
                    "short_visual_desc_ar": desc,
                    "drawing_path": f"data/profile_drawings/{safe_fname}",
                    "erp_image_url": None,
                }
            )

        stats_per_pdf[fname] = {
            "group": group_name,
            "cards_sliced": len(cards),
            "matched_in_catalog": matched_cnt,
            "erp_images_found": 0,
            "unmatched_codes": unmatched_codes,
        }

    # 2. Fetch live ERPNext `image` URLs (read-only GET via existing client)
    erp_client = ERPNextReadOnlyClient()
    unique_skus = sorted(set(all_matched_skus))
    erp_map: Dict[str, Any] = {}
    if erp_client.is_configured() and unique_skus:
        for i in range(0, len(unique_skus), 40):
            chunk = unique_skus[i : i + 40]
            live_chunk, err, _ms = erp_client.fetch_items_live(chunk, use_cache=False)
            if err:
                print(f"WARN ERPNext chunk {i}: {err}")
            erp_map.update(live_chunk)

    for e in all_entries:
        bsku = e.get("base_sku")
        if bsku and bsku in erp_map and erp_map[bsku].image_url:
            e["erp_image_url"] = erp_map[bsku].image_url

    # Count ERP images per PDF (primary matched items)
    for _, fname in PDF_SPECS:
        grp = stats_per_pdf[fname]["group"]
        stats_per_pdf[fname]["erp_images_found"] = sum(
            1
            for e in all_entries
            if e["catalog_group"] == grp
            and e["in_catalog"]
            and not e["is_variant_old"]
            and bool(e.get("erp_image_url"))
        )

    # 3. Low-cost Vision tagging for matched Cutting Forms primary entries only
    vision_tagged = 0
    vision_cost = 0.0
    if not args.skip_vision:
        cf_targets = [
            e
            for e in all_entries
            if e["catalog_group"] == "Cutting Forms" and e["in_catalog"] and not e["is_variant_old"]
        ]
        vision_tagged, vision_cost = _vision_tag_cutting_forms(
            cf_targets, vision_cap_usd=args.vision_cap, batch_size=6
        )

    # 4. Write clean index JSON (strip internal helper flags, keep clean schema)
    clean_records: List[Dict[str, Any]] = []
    for e in all_entries:
        clean_records.append(
            {
                "item_code": e["item_code"],
                "catalog_group": e["catalog_group"],
                "in_catalog": e["in_catalog"],
                "item_name": e["item_name"],
                "family_code": e["family_code"],
                "shank_d_mm": e["shank_d_mm"],
                "cut_width_mm": e["cut_width_mm"],
                "cut_height_mm": e["cut_height_mm"],
                "total_length_mm": e["total_length_mm"],
                "arabic_shape_tags": e["arabic_shape_tags"],
                "short_visual_desc_ar": e["short_visual_desc_ar"],
                "drawing_path": e["drawing_path"],
                "erp_image_url": e["erp_image_url"],
            }
        )

    INDEX_PATH.write_text(json.dumps(clean_records, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "total_cards": len(clean_records),
        "vision_tagged_cutting_forms": vision_tagged,
        "vision_cost_usd": vision_cost,
        "per_pdf": stats_per_pdf,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
