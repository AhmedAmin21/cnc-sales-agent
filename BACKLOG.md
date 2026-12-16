# CNC Leaders Sales Agent — Backlog (Post-`v1.4.5`)

## Release Discipline
- Current stable baseline: `v1.4.5` on `main` (`v1.2.2`, `v1.3`, `v1.4.1`–`v1.4.5` tagged).
- No micro-patch chains. Batch root-cause fixes cleanly into `candidate/v1.4.6` / `candidate/v1.4.7`.
- Rule of subtraction: if a change degrades latency, formatting, or consistency, drop it instead of patching on top.

## P2 — Open Polish Items (Carried from Earlier Releases)
- **Multi-diameter closing question:** When multiple sizes are requested in one turn (`3, 4, 6 mm`), ask for quantity per requested diameter instead of `"محتاج أنهي واحدة فيهم؟"`.

## P3 — Future Features
- **PDF catalog delivery:** Direct catalog PDF sharing workflow (`company_facts.yaml` `catalog_pdf`).
- **Stock-aware cross-sell:** Stock-checked cross-sell for `ALV` with `ALEM` and `TCT 12.7` comparison.
- **Arabic typo tolerance on explicit SKU Fast-Path:** Tolerate typos like `"كود النطة"` alongside `"كود البنطة"` / `"الكود"` / `"sku"`.
- **Dedicated `technical_question` intent & acronym cleanup:** Consider dedicated intent if needed later; keep plain Egyptian Arabic (`القطر` instead of `CED`).

## Resolved in `v1.2`–`v1.3`
- [x] **Diameter & shank listing on browse/repeat (`"عندك أقطار إيه"`):** Handled deterministically via depth-aware `browse_escape_or_anti_repeat_fast_path`.
- [x] **Stop re-asking confirmed `workpiece` in `product_followup` Q&A:** Confirmed `workpiece` passed explicitly to Q&A Writer context.

## Resolved in `v1.4.1`–`v1.4.5`
- [x] **Explicit recommendation requests (`رشحلي` / `شوفلي`) & single-option `browse_escape` (`v1.4.1`):** Direct product display/recommendation without unnecessary diameter re-ask.
- [x] **Sales-engineer quality on price objections (`v1.4.1`):** On-demand `sales_and_objections` skill with confident value framing.
- [x] **Collets & `0.008` precision guidance + deterministic `er_series` routing (`v1.4.2`):** On-demand `collets_and_nuts` skill.
- [x] **Workshop services — custom manufacturing & bit shortening (`v1.4.3`):** On-demand `workshop_services` skill & compound service routing.
- [x] **Deep troubleshooting & `220V` TCT braze-failure warning (`v1.4.4`):** On-demand `troubleshooting_deep` skill.
- [x] **Basic `PROFILE` / door & window carving intake + visual index (`v1.4.5`):** On-demand `profile_bits` skill and dual drawing + ERP photo attachments.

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
