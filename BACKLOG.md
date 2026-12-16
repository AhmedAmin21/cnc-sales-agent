# CNC Leaders Sales Agent — Backlog (Post-`v1.4.8` / `v1.4` Milestone Closed)

## Release Discipline
- Current stable baseline: `v1.4.8` on `main` (`v1.4` milestone closed; `v1.2.2`, `v1.3`, `v1.4.1`–`v1.4.8` tagged).
- No micro-patch chains. Batch root-cause fixes cleanly into the next minor release.
- Rule of subtraction: if a change degrades latency, formatting, or consistency, drop it instead of patching on top.

## P2 — Open Polish Items (Deferred Post-Pilot)
- **Multi-size profile bits (`WA_R17`):** Multi-size profile bit ask (`مقاس 20 ومقاس 16`) currently routes to `smart_grouped_products` instead of `profile_bits` skill + dual drawing/ERP image attachments.
- **Direct `رشحلي` / single-option `browse_escape` polish:** Further unify direct recommendation edge cases when depth is stated without diameter.
- **Multi-diameter closing question:** When multiple sizes are requested in one turn (`3, 4, 6 mm`), ask for quantity per requested diameter instead of `"محتاج أنهي واحدة فيهم؟"`.

## P3 — Future Features (Post-Pilot)
- **Diameter-free length price comparison (`WA_R05`):** Answer unanchored flute-length price comparisons (`22 vs 17`) without triggering a generic catalog search.
- **PDF catalog delivery:** Direct catalog PDF sharing workflow (`company_facts.yaml` `catalog_pdf`).
- **Stock-aware cross-sell:** Stock-checked cross-sell for `ALV` with `ALEM` and `TCT 12.7` comparison.
- **Arabic typo tolerance on explicit SKU Fast-Path:** Tolerate typos like `"كود النطة"` alongside `"كود البنطة"` / `"الكود"` / `"sku"`.
- **Dedicated `technical_question` intent & acronym cleanup:** Consider dedicated intent if needed later; keep plain Egyptian Arabic (`القطر` instead of `CED`).

## Resolved in `v1.4.8`
- [x] **Cumulative SKU-keyed `session.quotation_cart` ledger (`wa_r5sxfhy`, `wa_5cptq3o`, `wa_xvsg1wv`):** Preserves confirmed items across turns, merges additive items cleanly (`4×660 + 180 = 2820`, `4×135 + 275 = 815`, `3×145 + 140 + 150 = 725`), deduplicates addon SKUs, allows descriptor narrowing on multi-position refs, and enforces Strict Quantity Isolation so one item's quantity never overwrites another SKU.
- [x] **Cheaper-tier (`CW`/`TCT`) & tool-holding `er_series` persistence (`wa_ccqgcmn`):** Registers live cheaper-tier alternatives into `session.displayed_products` so follow-ups stay on `CW`/`TCT` (`245 EGP`) instead of reverting to solid carbide, and scopes `er_series` persistence strictly to `TOOL_HOLDING_FAMILIES`.
- [x] **Purchase & item-quantity blocker in `_is_pure_collet_technical_qa` (`wa_xvsg1wv` T2):** Blocks technical collet Q&A hijack whenever any item carries `quantity` or the message contains purchase/add-on cues (`هاخد`, `زودلي`, `ضيف`, `هات`).
- [x] **Compound confirm + technical-question & multi-service guards (`wa_2363icv` T4, `wa_r5sxfhy` T4):** Routes compound confirmation + technical capability questions to `displayed_reference_qa_writer`, and routes multi-service workshop asks (resharpening + shortening) to `workshop_services_writer`.
- [x] **Wet marble `M&G_TOOL` routing, `TBN` 3D carving protection & `out_of_catalog` polish (`wa_d60bvbn`, `wa_ccqgcmn` T1):** Remaps wet marble/granite asks to `M&G_TOOL` with mandatory water-cooling notice, protects `TBN` / `carving_3d` (`أويمة` / `بارز وغائر` / `3D`) from `profile_bits` hijack, and broadens `out_of_catalog_fast_path` to cover CNC router machines and spare parts.

## Resolved in `v1.2`–`v1.4.5`
- [x] **Diameter & shank listing on browse/repeat (`"عندك أقطار إيه"`):** Handled deterministically via depth-aware `browse_escape_or_anti_repeat_fast_path`.
- [x] **Explicit recommendation requests (`رشحلي` / `شوفلي`) & single-option `browse_escape` (`v1.4.1`):** Direct product display/recommendation without unnecessary diameter re-ask.
- [x] **Sales-engineer quality on price objections (`v1.4.1`):** On-demand `sales_and_objections` skill with confident value framing.
- [x] **Collets & `0.008` precision guidance + deterministic `er_series` routing (`v1.4.2`):** On-demand `collets_and_nuts` skill.
- [x] **Workshop services — custom manufacturing & bit shortening (`v1.4.3`):** On-demand `workshop_services` skill & compound service routing.
- [x] **Deep troubleshooting & `220V` TCT braze-failure warning (`v1.4.4`):** On-demand `troubleshooting_deep` skill.
- [x] **Basic `PROFILE` / door & window carving intake + visual index (`v1.4.5`):** On-demand `profile_bits` skill and dual drawing + ERP photo attachments.

## Resolved in `v1.4.6`–`v1.4.7`
- [x] **Multi-item add-on hijack (`wa_op57h8m` T4, `wa_v6m3bg5` T4, `v1.4.6`):** Unified Fast-Path Precedence Guard + `_handle_mixed_confirmed_and_addon_turn` preserves confirmed bit AND resolves added collet/nut items.
- [x] **Collet+Nut mixed override & quotation hijack (`wa_op57h8m` T4–T5, `v1.4.6`):** Mixed `COLLET` + `NUT` integrity guard and quotation hijack block.
- [x] **Comparison repeat loop (`wa_v6m3bg5` T5, `v1.4.6`):** `displayed_reference_qa_writer` explains real catalog differences (`alloy_brand`, `price_tier`, `source_type`) without repeating the list.
- [x] **Broad profile browse hijack (`wa_o1mrkf0` T1, `v1.4.6`):** Multi-item `PROFILE`+`BB` browse routes to `profile_broad_clarify_writer` instead of cutting-bit `browse_escape`.
- [x] **Resharpening `chitchat` hijack (`WA_R15`, `v1.4.6`):** `"في سن بنط حضرتك"` routes to `company_resharpening_fast_path`.
- [x] **Multi-bore collet missing `ER` (`WA_R01`, `v1.4.6`):** Asks `ER` series first with `collets_and_nuts` skill instead of dumping all ER series.
- [x] **Collet shorthand `12 /32` (`WA_R13` T2, `v1.4.7`):** Deterministic `12 /32` -> `ER32` bore `12 mm` resolution with `V45/15` negative guard.
- [x] **Mixed `SPANNER` extraction (`wa_qq1zi90` T1, `v1.4.7`):** Guarantees live `SPANNER` lookup alongside cutting bits without spurious `NUT` leakage.
- [x] **Marble/granite dry-cutting guard (`wa_zvt7qya` T1, `v1.4.7`):** Blocks drill dump on dry stone asks and states 100% continuous water cooling requirement while keeping wet `M&G_TOOL` search intact.
- [x] **Cladding `90°` `T2` flat-tip confirmation (`wa_y56tliz` T1, `v1.4.7`):** Prioritizes `ALV` over sharp wood `V` bits and confirms the `2 mm` flat tip (`T2`).
- [x] **Confirmed `workpiece` in `product_followup` Q&A (`v1.4.7`):** Passes `confirmed_workpiece` explicitly to Q&A Writer context so material is never re-asked.
- [x] **Acrylic `4 mm` `FEM-1F` search & board-thickness separation (`wa_e1ggwjy` T1, `v1.4.7`):** Separates `board_thickness_mm` from `cel_mm` and includes 1-flute solid carbide `FEM` for acrylic while keeping aluminum `ALEM` untouched.
- [x] **Compact variant differentiators (`wa_qq1zi90` T1, `v1.4.7`):** Populates concise `differentiator_ar` (`<= 25` chars) only when same `(ced_mm, cel_mm)` variants differ in price.
- [x] **Price-objection cheaper-tier ERP check (`wa_op57h8m` T2–T3, `v1.4.7`):** Runs one live ERP check for lower-tier alternatives (`cheaper_alternatives` / `cheaper_tier_available=False`) with zero hedging.
- [x] **Acrylic melting Q&A route (`wa_e1ggwjy` T2/T4, `v1.4.7`):** Routes non-emergency `بيسيح`/`سيحان` questions (strictly after `safety_stop_immediate_fast_path`) to `troubleshooting_deep` without re-running ERP display.
