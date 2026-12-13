# AGENTS.md — CNC Leaders Sales Agent

This file codifies the non-negotiable architectural boundaries, business policies, evaluation gates, and operating rules for the **CNC Leaders Sales Agent** (Python + FastAPI backend, WhatsApp-style test web UI). Every contributor and coding session MUST follow these rules without exception.

---

## 1. Mission & Non-Negotiable Acceptance Criteria
The agent serves CNC cutting-tool customers in Egypt (local WhatsApp-style web simulator first, WhatsApp production later). It MUST satisfy all 6 criteria:

1. **Egyptian Arabic + Workshop Slang:** Understands and replies in natural Egyptian Arabic (`هندسة`, `فندم`, `كعب` = shank, `سلاح` = flute/cutting length, `صلب` = HSS, `حليه`/`ضهر حية` = BB, `كنتر` = plywood, `طول 7.5/8/10` = overall length in cm while `17/22` on small end mills = flute length in mm, number before type = quantity like `"3 اند ميل 6 مل"`, Arabic & Latin digits, typos like `اليمنتال`/`المونتال` = aluminum).
2. **Rock-Solid Context Continuity (3–4+ turns):** Never forgets confirmed specs, never mixes two topics, handles topic switches + return (e.g., `"طب كعب ٨"` after asking about shipping), and resolves references to previously displayed products (`"بكام البنطة ال 6 ملي سلاح 25 وصورها"`, `"التانية"`, `"هات 2"`).
3. **Troubleshooting / Broken-Bit Support:** Handles workshop problems (e.g., `"البنطة اتكسرت مني"`, `"البنطة بتسخن وبتطلع دخان"`) using approved troubleshooting knowledge — empathetic, concise, asks only missing diagnostic facts in one message, never guesses causes or unsafe speeds/feeds, escalates safety risks immediately.
4. **Intent-Adaptive Recommendations (Commitment Levels):**
   - **Knows exact specs:** Return matching in-stock items + live prices immediately. No unnecessary interrogation.
   - **Missing critical specs:** Ask ALL missing size/spec questions in **one short message** (never one-by-one).
   - **Confused / broad ask (`"مش عارف أشتري إيه"`):** Ask 1 concise clarifying message (material + operation), then give focused guidance.
   - **Existence check (`"عندكم بنط ألومنيوم؟"`):** Confirm available families/diameters briefly without a rigid intake gate.
   - **Multi-product asks (`"عايز بنطة للألومنيوم 1 ريشة 3 مم 4 مم 6 مم"`):** Preserve EVERY requested item independently as an array; never collapse to one diameter.
5. **Commercial & Company Ops:** Live retail prices, live unreserved stock, exact SKU images from ERPNext, company location/hours, shipping & resharpening (using placeholder fallback until owner fills them), and Draft-only quotations (never autonomous ERP submit).
6. **WhatsApp-Short Format:** Short human messages, **max 2 chat bubbles**, **max 1 closing question**, NO long paragraphs, NO internal SKU/item codes shown to customers unless asked, NO lectures comparing carbide vs HSS. **Group variants smartly in code before display** (e.g., summarize 4 flute lengths cleanly instead of repeating long descriptions 4 times).

---

## 2. Hard Architectural Boundaries (DO NOT VIOLATE)
**Core principle:** Give the LLM **language** (reading & short natural writing). Give deterministic Python **facts, catalog matching, state, prices, stock, and business rules**.

### Explicitly Forbidden Patterns
- NO 5-agent or multi-agent orchestrator.
- NO response-rewriting composer LLM layer.
- NO hand-written regex soup to parse customer language.
- NO vector DB or knowledge graph in v1.
- NO mocking ERPNext or the LLM for final phase verification.
- NO silently activating proposed vocabulary/fact lessons without explicit owner approval.

### Required 3-Stage Pipeline

#### Stage 1: AI Reader (`src/reader.py`) — Structured Output (Pydantic)
- Reads: latest customer message + recent turns + explicit `SessionState` + approved Egyptian glossary (`data/glossary.csv`).
- Outputs strict typed JSON:
  - `intent`: `direct_product | recommendation_incomplete | recommendation_confused | product_followup | troubleshooting | company_info | quotation_request | out_of_catalog | chitchat`
  - `topic_switch`: `bool`
  - `items`: `list[RequestedItemSpec]` (array so multi-diameter asks never collapse)
  - `ambiguous_numbers`: `list[AmbiguousNumber]` (record ambiguity instead of guessing)
  - `referenced_displayed_positions`: `list[int]` or matched attributes from `displayed_products`
  - `quantity`: `int | None`
  - `wants_price`, `wants_images`, `wants_list`: `bool`
- Model: configurable via `.env` (`LLM_MODEL`).

#### Stage 2: Deterministic Python Engine (`src/engine.py` + `src/erp_client.py`) — Zero LLM
1. **Number & Unit Guard:** Strip any number hallucinated by the LLM that does NOT appear in the customer's messages or `SessionState`. Normalize units via owner-approved rules (e.g., `7.5 cm -> 75 mm`). Track provenance (`source: explicit | context | inferred`) on every field; never let an inference silently overwrite an explicit customer requirement.
2. **Explicit `SessionState` (`src/schemas.py`):**
   - `active_intent`
   - `confirmed_specs` (with field provenance)
   - `pending_question` (explicit fields being asked so short answers bind directly)
   - `displayed_products` (ordered list with `position`, `sku`, `specs`, `price`, `image_url`)
   - `commercial_stage` (`inquiry | quotation_draft | payment`)
3. **Reference Resolver:** Before running a new catalog search, resolve follow-ups (`"بكام الـ 6 ملي سلاح 25 وصورها"`, `"التانية"`, `"هات 2"`) against `displayed_products`. If `"هات 2"` is ambiguous across 2+ displayed items, force a `"أنهي واحد؟"` clarification in code.
4. **Catalog Matcher (`data/catalog_clean.json`):**
   - Exact/structured matching with **soft scoring** (NEVER hard filters that hide valid families like carving/TBN when no job is named).
   - **Double-ended bits (`is_double_ended: true`, 12 SKUs):** Excluded from standard single-end results unless explicitly requested or exact SKU match.
5. **Live ERPNext Read-Only Client (`src/erp_client.py`):**
   - Prices: Retail Price List `"سعر البيع القطاعي بالجنية"` (EGP).
   - Stock: Total unreserved stock across ALL active warehouses = `sum(max(0, actual_qty - reserved_qty))`.
   - Zero-stock policy (`data/business_policies.yaml`): **Hide zero-stock items in recommendations.** If a customer asks directly for an exact zero-stock item, state clearly it is currently out of stock and offer an in-stock alternative if available.
   - Images: Exact SKU image from ERPNext `Item` (never substitute another family's image).
   - Explicit error states: Never disguise ERPNext or LLM failures as `"I didn't understand"`.
6. **Smart Grouping & Dialog Rules (Code-Enforced):**
   - Group matching variants sharing type/diameter/shank before passing to Writer.
   - Enforce business gates in code: ask all missing sizes in 1 message; refuse unauthorized discounts, delivery-date promises, and early payment-number disclosure (`commercial_stage != "payment"`); route safety symptoms immediately.
   - **Fast-Path:** Simple direct lookups (exact SKU price/image from `displayed_products`, or verified company fact) skip heavy reasoning to hit 2–4s latency (overall target: <4s simple, <15s complex).

#### Stage 3: Writer + Scoped Guard (`src/writer.py`) + SQLite Telemetry (`src/telemetry.py`)
- **Writer LLM:** Receives pre-verified structured payload only. Outputs strict JSON (`bubbles: list[str]`, max 2 bubbles, `images: list[ImageAttachment]`). Never invents items, prices, stock, or codes.
- **Scoped Guard (NOT a dumb regex validator):**
  - Strictly block: raw/internal JSON leakage, fabricated prices/SKUs not in Stage-2 payload, unauthorized discounts/delivery promises, payment details outside `payment` stage.
  - NEVER reject valid customer-facing questions containing numbers (e.g., `"الكولت عندك 6 ملي؟"`).
  - Never replace a rejected answer with a raw catalog dump; record raw output + rejection reason in SQLite `traces`.
- **Telemetry (`src/telemetry.py`):** Log every turn in SQLite: reader output, state diff, matcher candidates, ERPNext calls/latency, dialog decision, raw vs checked reply, token counts, cost, and error states.

---

## 3. Data & Knowledge Files
- `data/catalog_clean.json` — Audited 733-SKU catalog (`item_name` is source of truth; 12 double-ended SKUs).
- `data/catalog_cleaning_log.csv` — Audit log of catalog fixes.
- `data/business_policies.yaml` — Confirmed ERPNext, stock, pricing, double-ended bit, and placeholder shipping/resharpening policies.
- `data/glossary.csv` — Approved Egyptian workshop vocabulary & unit rules.
- `data/company_facts.yaml` — Verified company location, working hours, shipping/resharpening policies.
- `data/selection_rules.yaml` — Concise tool-selection & intake rules distilled from approved guides.
- `data/troubleshooting.yaml` — Concise broken-bit / burn / chatter / safety diagnostic rules distilled from approved technical guide.
- `data/golden_replies.md` — Approved tone and WhatsApp reply examples.
- `data/lessons/pending/` — Proposed lessons from the test UI (NEVER loaded into runtime until explicitly approved by the owner).

---

## 4. Evaluation & Release Gates (`evals/`)
- `evals/dev_asks.jsonl` (~75% of real WhatsApp chats) and `evals/held_out_asks.jsonl` (~25%, split **by conversation**).
  - **STRICT RULE:** NEVER inspect `evals/held_out_asks.jsonl` when diagnosing or fixing bugs.
- `evals/acceptance_20.jsonl` — 20 end-to-end cases covering all 6 acceptance criteria.
- `evals/run_eval.py` — Scores 3 layers separately on the **LIVE model**:
  1. Reader form accuracy
  2. Matcher + ERP accuracy on perfect reads
  3. Full reply quality + automated format checks (≤2 bubbles, ≤1 question, 0 internal codes, 0 ungrounded prices)
- **Critical-Failure Override:** Any single fabricated price/SKU, wrong-product pricing, internal JSON leak, early payment number, unsafe machining advice, or unauthorized ERP write = **IMMEDIATE FAIL** regardless of average score.
- **Zero-Regression Gate:** No change ships if any existing exam score drops.

### Phase Gates (Work STRICTLY One Phase at a Time)
- **Phase 0:** Assets audited, `AGENTS.md` created, clean `data/` files organized, `evals/` + `evals/run_eval.py` built.
- **Phase 1:** Offline core (`reader.py` + `engine.py` + live `erp_client.py`). Gate: Reader ≥92% on new phrasings, Matcher+ERP ~100% on perfect reads, 0 hallucinated numbers, 0 zero-stock recommendations.
- **Phase 2:** `SessionState`, Reference Resolver, Smart Grouping, Fast-Path, Writer, Scoped Guard, SQLite Telemetry, FastAPI. Gate: all `acceptance_20` pass, 0 critical failures, no regression vs Phase 1, median latency <4s simple / <15s complex.
- **Phase 3:** WhatsApp-style split test UI (`ui/index.html`) with live trace panel + "Save Turn as Eval Failure" + "Propose Vocabulary / Fact Lesson".
- **Phase 4:** Controlled Draft-only ERPNext Quotation workflow (only after Phase 3 live testing approval).

---

## 5. Operating Rules
- **LLM Cost & Budget Approval Gate (MANDATORY):** NEVER run any bulk live LLM evaluation or multi-case live test without FIRST reporting the exact number of LLM calls + estimated USD cost and receiving explicit owner budget approval. Default to small targeted tests unless a larger sweep is explicitly approved. Always log and report actual token usage and USD cost per run.
- **"Why did this fail?" means DIAGNOSE ONLY.** Inspect the SQLite trace and explain the root cause; DO NOT edit any file until explicitly told to fix it.
- **Stop Condition:** If 2 consecutive fixes fail to improve the same capability on the live eval, STOP patching and propose a design/data reassessment.
- **No Fake Progress:** Never claim a task is done based only on unit tests or mocked LLMs. Always report live-model `evals/run_eval.py` before-vs-after numbers.
- **Secrets Hygiene:** Never print or commit `.env` secret values or API keys.
