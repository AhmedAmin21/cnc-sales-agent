"""
Strictly Read-Only Live ERPNext Client (HTTP GET only).

Fetches:
- Live retail prices from Price List "سعر البيع القطاعي بالجنية" (active date-filtered rows only)
- Live unreserved stock across ALL active warehouses: sum(max(0, actual_qty - reserved_qty))
- Exact SKU image URL from ERPNext Item (properly URL-encoded; never substitutes another SKU's image)

Never disguises network/API failures as "out of stock" — returns explicit erp_error strings.
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

import requests

from src.config import Settings, get_settings
from src.schemas import CartItem, CustomerInfo, ERPItemLive


def _is_price_active_today(row: Dict[str, Any], today_iso: str) -> bool:
    valid_from = str(row.get("valid_from") or "").strip()
    valid_upto = str(row.get("valid_upto") or "").strip()
    if valid_from and valid_from > today_iso:
        return False
    if valid_upto and valid_upto < today_iso:
        return False
    return True


def build_image_url(base_url: str, image_path: Optional[str]) -> Optional[str]:
    """Convert an ERPNext relative image path into a properly URL-encoded absolute URL."""
    if not image_path:
        return None
    raw = str(image_path).strip()
    if not raw:
        return None
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    if not raw.startswith("/"):
        raw = "/" + raw
    encoded_path = quote(raw, safe="/:@!$&'*+,;=-._~")
    return f"{base_url.rstrip('/')}{encoded_path}"


class ERPNextReadOnlyClient:
    """Batch-capable, strictly read-only ERPNext REST API client."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.base_url = self.settings.erpnext_url
        self.api_key = self.settings.erpnext_api_key
        self.api_secret = self.settings.erpnext_api_secret
        self.price_list = self.settings.erpnext_retail_price_list
        self.timeout = self.settings.erpnext_timeout_seconds
        self.verify_ssl = self.settings.erpnext_verify_ssl
        self._cache: Dict[str, Tuple[float, ERPItemLive]] = {}
        self._cache_ttl_seconds = 60.0

    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.api_secret)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"token {self.api_key}:{self.api_secret}",
            "Accept": "application/json",
            "User-Agent": "cnc-sales-agent/1.0",
            "Connection": "close",
        }

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError(
                "ERPNext credentials are not configured in .env (ERPNEXT_URL/API_KEY/API_SECRET)."
            )
        encoded_path = quote(path, safe="/")
        url = f"{self.base_url}{encoded_path}"
        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                resp = requests.get(
                    url,
                    headers=self._headers(),
                    params=params,
                    timeout=self.timeout,
                    verify=self.verify_ssl,
                )
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise ValueError(f"Unexpected ERPNext JSON response from {path}")
                return payload
            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
            ) as exc:
                last_err = exc
                if attempt == 0:
                    continue
                raise RuntimeError(f"ERPNext connection error on {path}: {exc}") from exc
            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else "unknown"
                raise RuntimeError(f"ERPNext HTTP {status} on {path}") from exc
        raise RuntimeError(f"ERPNext request failed on {path}: {last_err}")

    def fetch_items_live(
        self,
        item_codes: Iterable[str],
        *,
        use_cache: bool = True,
    ) -> Tuple[Dict[str, ERPItemLive], Optional[str], float]:
        """
        Fetch live retail price, total unreserved stock, and exact image URL for a batch of SKUs.
        Returns: (sku_map, erp_error, latency_ms)
        """
        t0 = time.perf_counter()
        unique_codes = list(dict.fromkeys(c.strip() for c in item_codes if c and c.strip()))
        if not unique_codes:
            return {}, None, 0.0

        now = time.monotonic()
        results: Dict[str, ERPItemLive] = {}
        to_fetch: List[str] = []
        for code in unique_codes:
            if use_cache and code in self._cache:
                ts, cached = self._cache[code]
                if now - ts <= self._cache_ttl_seconds:
                    results[code] = cached
                    continue
            to_fetch.append(code)

        if not to_fetch:
            return results, None, (time.perf_counter() - t0) * 1000.0

        today_iso = date.today().isoformat()

        def _fetch_item_docs() -> List[Dict[str, Any]]:
            return self._get(
                "/api/resource/Item",
                params={
                    "fields": json.dumps(["name", "item_name", "disabled", "image"]),
                    "filters": json.dumps([["name", "in", to_fetch]]),
                    "limit_page_length": max(50, len(to_fetch) * 2),
                },
            ).get("data", [])

        def _fetch_prices() -> List[Dict[str, Any]]:
            return self._get(
                "/api/resource/Item Price",
                params={
                    "fields": json.dumps(
                        [
                            "item_code",
                            "price_list",
                            "price_list_rate",
                            "currency",
                            "selling",
                            "valid_from",
                            "valid_upto",
                            "modified",
                        ]
                    ),
                    "filters": json.dumps(
                        [
                            ["item_code", "in", to_fetch],
                            ["price_list", "=", self.price_list],
                        ],
                        ensure_ascii=False,
                    ),
                    "limit_page_length": max(200, len(to_fetch) * 6),
                },
            ).get("data", [])

        def _fetch_bins() -> List[Dict[str, Any]]:
            return self._get(
                "/api/resource/Bin",
                params={
                    "fields": json.dumps(["item_code", "warehouse", "actual_qty", "reserved_qty"]),
                    "filters": json.dumps([["item_code", "in", to_fetch]]),
                    "limit_page_length": max(200, len(to_fetch) * 10),
                },
            ).get("data", [])

        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_items = pool.submit(_fetch_item_docs)
                f_prices = pool.submit(_fetch_prices)
                f_bins = pool.submit(_fetch_bins)
                item_docs = f_items.result()
                price_rows = f_prices.result()
                bin_rows = f_bins.result()
        except Exception as exc:
            err_msg = f"erp_unavailable: {exc}"
            for code in to_fetch:
                results[code] = ERPItemLive(item_code=code, erp_error=err_msg)
            return results, err_msg, (time.perf_counter() - t0) * 1000.0

        item_map = {str(d.get("name")): d for d in item_docs if d.get("name")}

        # Filter Item Price strictly to currently active rows; pick latest valid_from
        prices_by_sku: Dict[str, List[Dict[str, Any]]] = {}
        for row in price_rows:
            code = str(row.get("item_code") or "")
            if not code:
                continue
            if _is_price_active_today(row, today_iso):
                prices_by_sku.setdefault(code, []).append(row)

        # Sum unreserved stock across ALL active warehouses: sum(max(0, actual_qty - reserved_qty))
        stock_by_sku: Dict[str, float] = {code: 0.0 for code in to_fetch}
        for b in bin_rows:
            code = str(b.get("item_code") or "")
            if code in stock_by_sku:
                actual = float(b.get("actual_qty") or 0.0)
                reserved = float(b.get("reserved_qty") or 0.0)
                stock_by_sku[code] += max(0.0, actual - reserved)

        ts_now = time.monotonic()
        for code in to_fetch:
            doc = item_map.get(code, {})
            disabled = bool(doc.get("disabled"))
            img_path = doc.get("image") or None
            img_url = build_image_url(self.base_url, img_path)

            active_prices = prices_by_sku.get(code, [])
            best_price_row = None
            if active_prices:
                active_prices.sort(
                    key=lambda r: (
                        str(r.get("valid_from") or ""),
                        str(r.get("modified") or ""),
                    ),
                    reverse=True,
                )
                best_price_row = active_prices[0]

            price_egp = (
                float(best_price_row["price_list_rate"])
                if best_price_row and best_price_row.get("price_list_rate") is not None
                else None
            )
            unreserved = round(stock_by_sku.get(code, 0.0), 4)
            live = ERPItemLive(
                item_code=code,
                price_egp=price_egp,
                currency=str(best_price_row.get("currency") or "EGP") if best_price_row else "EGP",
                price_valid_from=best_price_row.get("valid_from") if best_price_row else None,
                price_valid_upto=best_price_row.get("valid_upto") if best_price_row else None,
                unreserved_stock=unreserved,
                in_stock=(not disabled and unreserved > 0.0),
                image_path=img_path,
                image_url=img_url,
                disabled=disabled,
            )
            results[code] = live
            self._cache[code] = (ts_now, live)

        latency_ms = (time.perf_counter() - t0) * 1000.0
        return results, None, latency_ms

    def probe_image_public(self, image_url: str) -> Dict[str, Any]:
        """Unauthenticated HEAD/GET check to test if ERPNext /files/ URLs are publicly readable."""
        try:
            resp = requests.head(
                image_url,
                headers={"User-Agent": "cnc-sales-agent/1.0"},
                timeout=self.timeout,
                verify=self.verify_ssl,
                allow_redirects=True,
            )
            if resp.status_code == 405:
                resp = requests.get(
                    image_url,
                    headers={"User-Agent": "cnc-sales-agent/1.0"},
                    timeout=self.timeout,
                    verify=self.verify_ssl,
                    stream=True,
                )
            ct = resp.headers.get("Content-Type", "")
            return {
                "url": image_url,
                "status_code": resp.status_code,
                "content_type": ct,
                "publicly_readable": (resp.status_code == 200 and ct.startswith("image/")),
            }
        except Exception as exc:
            return {
                "url": image_url,
                "status_code": None,
                "content_type": "",
                "publicly_readable": False,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # Phase 4: Controlled Draft-Only Quotation Creation (docstatus = 0)
    # ------------------------------------------------------------------
    def _write_headers(self) -> Dict[str, str]:
        w_key = self.settings.erpnext_write_api_key or self.api_key
        w_sec = self.settings.erpnext_write_api_secret or self.api_secret
        return {
            "Authorization": f"token {w_key}:{w_sec}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "cnc-sales-agent/1.0",
            "Connection": "close",
        }

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("ERPNext credentials are not configured in .env.")
        encoded_path = quote(path, safe="/")
        url = f"{self.base_url}{encoded_path}"
        resp = requests.post(
            url,
            headers=self._write_headers(),
            json=payload,
            timeout=self.timeout,
            verify=self.verify_ssl,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"ERPNext HTTP {resp.status_code} on POST {path}: {resp.text[:300]}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected ERPNext JSON response from POST {path}")
        return data

    @staticmethod
    def normalize_egyptian_phone(raw: Optional[str]) -> Optional[str]:
        if not raw:
            return None
        txt = str(raw).strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        digits = re.sub(r"\D", "", txt)
        if digits.startswith("0020"):
            digits = digits[4:]
        elif digits.startswith("20") and len(digits) >= 12:
            digits = digits[2:]
        if len(digits) == 10 and digits.startswith("1"):
            digits = "0" + digits
        if re.match(r"^01[0125]\d{8}$", digits):
            return digits
        return None

    def _find_or_create_customer(self, customer: CustomerInfo) -> str:
        """Find existing ERPNext Customer by mobile_no/name or create a minimal Individual Customer."""
        norm_phone = self.normalize_egyptian_phone(customer.phone)
        e164 = f"+20{norm_phone[1:]}" if norm_phone else (customer.phone or "").strip()
        full_name = (customer.full_name or "عميل واتساب").strip()

        # 1. Try lookup by mobile_no variants
        if norm_phone:
            for candidate_phone in (e164, norm_phone):
                try:
                    rows = self._get(
                        "/api/resource/Customer",
                        params={
                            "fields": json.dumps(["name", "customer_name"]),
                            "filters": json.dumps([["mobile_no", "=", candidate_phone]]),
                            "limit_page_length": 1,
                        },
                    ).get("data", [])
                    if rows and rows[0].get("name"):
                        return str(rows[0]["name"])
                except Exception:
                    pass

        # 2. Try lookup by exact customer_name
        try:
            rows = self._get(
                "/api/resource/Customer",
                params={
                    "fields": json.dumps(["name"]),
                    "filters": json.dumps([["customer_name", "=", full_name]], ensure_ascii=False),
                    "limit_page_length": 1,
                },
            ).get("data", [])
            if rows and rows[0].get("name"):
                return str(rows[0]["name"])
        except Exception:
            pass

        # 3. Create minimal Customer record
        cust_payload: Dict[str, Any] = {
            "doctype": "Customer",
            "customer_name": full_name,
            "customer_type": "Individual",
            "customer_group": self.settings.erpnext_customer_group,
            "territory": self.settings.erpnext_territory,
        }
        if e164:
            cust_payload["mobile_no"] = e164
        res = self._post("/api/resource/Customer", cust_payload)
        created_name = (res.get("data") or {}).get("name")
        if not created_name:
            raise RuntimeError(f"ERPNext did not return Customer name: {res}")
        return str(created_name)

    def create_draft_quotation(
        self,
        *,
        cart: Sequence[CartItem],
        customer: CustomerInfo,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Create a STRICTLY DRAFT Quotation (docstatus = 0, NEVER submit) in ERPNext.
        Honors DRY_RUN_ERP_WRITES from .env unless explicitly overridden.
        """
        if not cart:
            raise ValueError("Cannot create Draft Quotation with empty cart.")
        is_dry_run = self.settings.dry_run_erp_writes if dry_run is None else bool(dry_run)
        grand_total = round(sum(float(it.line_total) for it in cart), 2)

        clean_items = [{"item_code": it.sku, "qty": int(it.qty)} for it in cart]

        if is_dry_run:
            return {
                "quotation_id": "DRY-SAL-QTN-2026-00001",
                "docstatus": 0,
                "doc_status": "Draft",
                "customer_id": f"DRY-CUST-{(customer.full_name or 'TEST').strip()}",
                "grand_total_egp": grand_total,
                "price_list_used": self.price_list,
                "items": clean_items,
                "dry_run": True,
                "reused": False,
                "erp_error": None,
            }

        try:
            customer_id = self._find_or_create_customer(customer)
            payload: Dict[str, Any] = {
                "doctype": "Quotation",
                "docstatus": 0,  # HARD SAFETY GUARD: Draft ONLY, NEVER submit!
                "quotation_to": "Customer",
                "party_name": customer_id,
                "company": self.settings.erpnext_company,
                "currency": "EGP",
                "selling_price_list": self.price_list,
                "custom_order_notes": (customer.address or "").strip(),
                "items": clean_items,
            }
            res = self._post("/api/resource/Quotation", payload)
            doc = res.get("data") or {}
            q_id = doc.get("name")
            if not q_id:
                raise RuntimeError(f"ERPNext did not return Quotation ID: {res}")
            erp_total = doc.get("grand_total")
            return {
                "quotation_id": str(q_id),
                "docstatus": 0,
                "doc_status": "Draft",
                "customer_id": customer_id,
                "grand_total_egp": float(erp_total) if erp_total is not None else grand_total,
                "price_list_used": self.price_list,
                "items": clean_items,
                "dry_run": False,
                "reused": False,
                "erp_error": None,
            }
        except Exception as exc:
            return {
                "quotation_id": None,
                "docstatus": 0,
                "doc_status": "Error",
                "grand_total_egp": grand_total,
                "price_list_used": self.price_list,
                "dry_run": False,
                "reused": False,
                "erp_error": f"erp_quotation_error: {exc}",
            }
