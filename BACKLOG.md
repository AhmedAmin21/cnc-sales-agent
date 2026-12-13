# CNC Leaders Sales Agent — V1.1 Backlog

Tracked post-V1 polish items discovered during live browser testing (`wa_k25bivk` & `wa_h4ee13v`).
**Status:** Deferred intentionally until after the `v1.0-rc1` held-out graduation exam so V1 stays locked and clean.

1. **Diameter Listing Before Asking `ced_mm`:**
   - When the customer asks `"عندك أقطار إيه"` (available diameters for a known workpiece/shank), list the in-stock diameters briefly before asking which diameter (`ced_mm`) they want.
2. **Arabic Typo Tolerance on Explicit SKU Fast-Path:**
   - Tolerate common workshop typos like `"كود النطة"` (missing `ب`) alongside `"كود البنطة"` / `"كود الصنف"` / `"الكود"` / `"sku"` on `explicit_sku_request_fast_path`.
3. **`technical_question` Intent & Clean Arabic Terminology in Writer:**
   - Add a dedicated `technical_question` intent for educational/comparison questions (e.g., `"ليه مرشحتش بنطة TBN؟"`, `"إيه الفرق بين التكسير والتنعيم؟"`) so they don't route through `product_followup` or `recommendation_incomplete`.
   - Remove internal acronyms like `(الـ CED)` from Writer replies in favor of plain Egyptian Arabic (`القطر`).
