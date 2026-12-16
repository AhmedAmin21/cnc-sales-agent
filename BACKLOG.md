# CNC Leaders Sales Agent — Backlog (Post-`v1.3`)

## Release Discipline
- Current stable baseline: `v1.3` on `main` (`v1.2.2` frozen as reference tag only).
- No micro-patch chains (`v1.3.1` / `v1.3.2`). Batch P1 items into one clean `candidate/v1.4`.
- Rule of subtraction: if a change degrades latency, formatting, or consistency, drop it instead of patching on top.

## P1 — High Priority (Direct Sales & Conversational Quality)
1. **Explicit recommendation requests (`رشحلي` / `شوفلي`) & single-option `browse_escape`:**
   - *Evidence:* `wa_sisyv34` T4, `wa_etc94fs` T3, `wa_i6n1zy6` T3.
   - *Fix:* When the customer explicitly asks for a recommendation or only ONE diameter/option covers the known depth, display/recommend the matching in-stock products directly instead of asking `"محتاج أنهي قطر فيهم؟"`.
2. **Sales-engineer quality on price objections (`"ليه أول واحدة غالية كدا"`):**
   - *Evidence:* `wa_i6n1zy6` T5–T6 (dodged to smaller sizes on T5, hedged with `"غالبًا عشان استهلاك خامة أكتر"` on T6).
   - *Fix:* Answer price objections confidently without hedging (`"غالبًا"`) or dodging — tie the price directly to machining value (rigidity at deep cut, lower vibration/breakage risk, longer tool life, solid carbide size).

## P2 — Medium Priority (Context & Flow Polish)
1. **Stop re-asking confirmed `workpiece` in `product_followup` Q&A:**
   - *Evidence:* `wa_uksclge` T3–T4 asked `"هتستخدمها على خشب طبيعي؟"` after Turn 1 already confirmed natural wood.
   - *Fix:* Pass confirmed `workpiece` explicitly in the Q&A Writer context so already-known material is never re-asked.
2. **`PROFILE` / door & window carving intake:**
   - *Evidence:* `wa_2aokmim` T5 routed to generic size confirmation.
   - *Fix:* Briefly distinguish edge profiling / V-grooving / 3D carving and ask for a shape photo + shank/thickness before pricing.
3. **Multi-diameter closing question:**
   - *Evidence:* `wa_2aokmim` T6 requested `3, 4, 6 mm` together; closing asked `"محتاج أنهي واحدة فيهم؟"`.
   - *Fix:* Ask for quantity per requested diameter when multiple sizes are requested in one turn.

## P3 — Future Features
- **Remaining `company_facts.yaml` services:** Custom manufacturing, bit shortening, and PDF catalog delivery.
- **Stock-aware cross-sell:** Recommend `0.008` collets with carbide bits, `ALV` with `ALEM`, plus `TCT 12.7` comparison and `220V` warning.
- **Arabic typo tolerance on explicit SKU Fast-Path:** Tolerate typos like `"كود النطة"` alongside `"كود البنطة"` / `"الكود"` / `"sku"`.
- **Dedicated `technical_question` intent & acronym cleanup:** Consider dedicated intent if needed later; keep plain Egyptian Arabic (`القطر` instead of `CED`).

## Resolved in `v1.2`–`v1.3`
- [x] **Diameter & shank listing on browse/repeat (`"عندك أقطار إيه"`):** Handled deterministically via depth-aware `browse_escape_or_anti_repeat_fast_path`.


## v1.4.5 Real-WA Replay Findings
- **[P1] `WA_R15`:** `"في سن بنط حضرتك"` hijacked by `chitchat_greeting_fast_path` instead of routing to `company_resharpening_fast_path`.
- **[P1] `WA_R13` T2:** Collet shorthand `"12 /32"` misparsed as ambiguous (`ER12 vs ER32`) instead of bore `12 mm` + `ER32`.
- **[P2] `WA_R01`:** Multi-bore collet request missing `ER` dumps all ER series instead of asking `ER` first.
- **[P2] `WA_R17`:** Multi-size profile bit ask (`مقاس 20 ومقاس 16`) skips `profile_bits` skill and dual image attachments.
- **[P3] `WA_R05`:** Diameter-free length price comparison (`22 vs 17`) triggers generic catalog search.

## v1.4.5 Manual Testing Findings (Ahmed)
- **[P0] Multi-item add-on hijack (`wa_op57h8m` T4, `wa_v6m3bg5` T4):** `displayed_reference_resolved_fast_path` drops newly added collet/nut when customer confirms a bit + adds tool-holding in the same turn.
- **[P0] Collet+Nut mixed override & quotation hijack (`wa_op57h8m` T4–T5):** Deterministic `NUT` override overwrote collet items in mixed collet+nut turn, and follow-up `"عندك كولت 6 ملي وصامولة er20"` was misclassified as `quotation_request`.
- **[P0] Comparison repeat loop (`wa_v6m3bg5` T5):** `"ايه الفرق بينهم"` between two displayed prices (`850` vs `990`) hijacked by `displayed_reference_resolved_fast_path` repeating the same 2 lines instead of explaining the difference.
- **[P1] Out-of-scope stone/marble/granite dry cutting (`wa_zvt7qya` T1):** `existence_check_brief_confirmation` returned wood/metal drill diameters (`1.5–4 mm`) instead of stating stone/marble dry-drilling bits aren't supported.
- **[P1] Broad profile browse hijack (`wa_o1mrkf0` T1):** Multi-item `PROFILE`+`BB` browse hit `browse_escape_or_anti_repeat_fast_path` and dumped cutting-bit diameters (`1.5 mm` etc.) instead of `profile_broad_clarify_writer`.
- **[P1] Missing `SPANNER` in mixed turn + vague multi-price output (`wa_qq1zi90` T1):** Reader dropped `"مفتاح ربط للصامولة"`, and 4 prices (`370/575/500/420`) were listed as `"حسب النسخة"` without specifying shank/brand/length differences.
- **[P1] Acrylic `4 mm` search & board-thickness misparse (`wa_e1ggwjy` T1):** Reader restricted to `ALEM` only (missing available `FEM` 1-flute `4 mm` at `345 EGP`) and parsed board thickness `8 mm` as `cel_mm=8.0`.
- **[P2] Price-objection cheaper-alternative check (`wa_op57h8m` T3):** Replied empathetically on carbide value but didn't check/state whether a cheaper tier (e.g., TCT/economy) exists.
- **[P2] Acrylic melting Q&A routing (`wa_e1ggwjy` T4):** `"لو الأكريليك بيسيح أظبط السرعة إزاي"` classified as `company_info` and re-ran ERP product display instead of pure troubleshooting Q&A.
- **[P2] Cladding `90°` non-sharp tip confirmation (`wa_y56tliz` T1):** Listed cladding V-bits without explicitly confirming the flat/non-sharp bottom tip requirement so aluminum doesn't crack.
