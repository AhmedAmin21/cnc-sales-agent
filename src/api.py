"""
FastAPI Backend for CNC Leaders Sales Agent (Phase 2 + Phase 3 Test UI).

Endpoints:
- GET  /                         (serves ui/index.html — WhatsApp-style split test UI)
- GET  /health
- POST /chat
- POST /session/{session_id}/reset
- GET  /traces/{session_id}
- POST /feedback/eval-failure    (appends to evals/pending_failures.jsonl — NEVER touches frozen dev/held_out)
- POST /feedback/lesson          (writes to data/lessons/pending/ — NEVER auto-activated)
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from src.config import DATA_DIR, ROOT_DIR
from src.engine import get_engine
from src.schemas import TurnResponse

UI_INDEX_PATH = ROOT_DIR / "ui" / "index.html"
PENDING_FAILURES_PATH = ROOT_DIR / "evals" / "pending_failures.jsonl"
PENDING_LESSONS_DIR = DATA_DIR / "lessons" / "pending"

app = FastAPI(
    title="CNC Leaders Sales Agent API",
    version="3.0.0",
    description="Clean 3-Stage Sales Agent Backend + WhatsApp-Style Split Test UI",
)


class ChatRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=128)
    message: str = Field(..., min_length=1, max_length=4000)
    dry_run_erp_writes: Optional[bool] = None


class EvalFailureRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    trace_id: Optional[int] = None
    user_message: str = Field(..., min_length=1)
    assistant_bubbles: List[str] = Field(default_factory=list)
    note: str = Field(..., min_length=1, max_length=2000)
    expected_behavior: str = Field(default="", max_length=2000)
    trace_snapshot: Optional[Dict[str, Any]] = None


class ProposeLessonRequest(BaseModel):
    kind: Literal["vocabulary", "rule", "company_fact"] = "vocabulary"
    term_or_topic: str = Field(..., min_length=1, max_length=300)
    meaning_or_value: str = Field(..., min_length=1, max_length=2000)
    note: str = Field(default="", max_length=1000)
    source_message: str = Field(default="", max_length=1000)
    session_id: str = Field(default="")
    trace_id: Optional[int] = None


@app.get("/", include_in_schema=False)
def serve_ui() -> FileResponse:
    if not UI_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="ui/index.html not found")
    return FileResponse(str(UI_INDEX_PATH), media_type="text/html; charset=utf-8")


@app.get("/health")
def health() -> Dict[str, Any]:
    eng = get_engine()
    return {
        "status": "ok",
        "erp_configured": eng.erp.is_configured(),
        "dry_run_erp_writes": eng.erp.settings.dry_run_erp_writes,
        "llm_provider": eng.reader.settings.llm_provider,
        "llm_model": eng.reader.settings.active_model,
    }


@app.post("/chat", response_model=TurnResponse)
def chat(req: ChatRequest) -> TurnResponse:
    eng = get_engine()
    resp, _ = eng.run_turn(
        req.message.strip(),
        session_id=req.session_id.strip(),
        persist_session=True,
        log_telemetry=True,
        dry_run_erp_writes=req.dry_run_erp_writes,
    )
    return resp


@app.post("/session/{session_id}/reset")
def reset_session(session_id: str) -> Dict[str, Any]:
    sid = session_id.strip()
    if not sid:
        raise HTTPException(status_code=400, detail="session_id is required")
    eng = get_engine()
    eng.telemetry.reset_session(sid)
    return {"status": "reset", "session_id": sid}


@app.get("/traces/{session_id}")
def get_traces(
    session_id: str,
    limit: int = Query(default=50, ge=1, le=200),
) -> Dict[str, Any]:
    eng = get_engine()
    traces: List[Dict[str, Any]] = eng.telemetry.get_traces(session_id.strip(), limit=limit)
    return {"session_id": session_id.strip(), "count": len(traces), "traces": traces}


def build_session_export(session_id: str) -> Dict[str, Any]:
    """Build chronological chat transcript + full trace metrics for a session."""
    eng = get_engine()
    traces = list(reversed(eng.telemetry.get_traces(session_id, limit=500)))
    if not traces:
        raise HTTPException(status_code=404, detail=f"No traces found for session '{session_id}'")

    total_cost = round(sum(float(t.get("cost_usd") or 0.0) for t in traces), 6)
    total_tokens = sum(int(t.get("total_tokens") or 0) for t in traces)
    prompt_tokens = sum(int(t.get("prompt_tokens") or 0) for t in traces)
    cached_tokens = sum(int(t.get("cached_tokens") or 0) for t in traces)
    completion_tokens = sum(int(t.get("completion_tokens") or 0) for t in traces)
    reasoning_tokens = sum(int(t.get("reasoning_tokens") or 0) for t in traces)
    fast_path_turns = sum(1 for t in traces if t.get("fast_path"))
    lat_total = [float(t.get("total_latency_ms") or 0.0) for t in traces]
    lat_reader = [float(t.get("reader_latency_ms") or 0.0) for t in traces]
    lat_erp = [float(t.get("erp_latency_ms") or 0.0) for t in traces if (t.get("erp_latency_ms") or 0) > 0]
    lat_writer = [float(t.get("writer_latency_ms") or 0.0) for t in traces if (t.get("writer_latency_ms") or 0) > 0]

    def _avg(vals: List[float]) -> float:
        return round(sum(vals) / len(vals), 1) if vals else 0.0

    summary = {
        "session_id": session_id,
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "turn_count": len(traces),
        "fast_path_turns": fast_path_turns,
        "total_cost_usd": total_cost,
        "tokens": {
            "prompt": prompt_tokens,
            "cached": cached_tokens,
            "completion": completion_tokens,
            "reasoning": reasoning_tokens,
            "total": total_tokens,
        },
        "latency_ms": {
            "avg_total": _avg(lat_total),
            "avg_reader": _avg(lat_reader),
            "avg_erp": _avg(lat_erp),
            "avg_writer": _avg(lat_writer),
        },
        "guard_counts": {
            st: sum(1 for t in traces if t.get("guard_status") == st)
            for st in sorted({str(t.get("guard_status") or "") for t in traces})
        },
        "errors": [
            {"turn": idx + 1, "trace_id": t.get("id"), "error": t.get("error_state")}
            for idx, t in enumerate(traces)
            if t.get("error_state")
        ],
    }

    turns_out = []
    for idx, t in enumerate(traces, 1):
        checked = t.get("checked_reply_json") or {}
        turns_out.append(
            {
                "turn": idx,
                "trace_id": t.get("id"),
                "timestamp_utc": t.get("timestamp_utc"),
                "user_message": t.get("user_message"),
                "assistant_bubbles": checked.get("bubbles") or [],
                "images": checked.get("images") or [],
                "metrics": {
                    "dialog_rule_fired": t.get("dialog_rule_fired"),
                    "fast_path": bool(t.get("fast_path")),
                    "guard_status": t.get("guard_status"),
                    "guard_rejections": t.get("guard_rejections_json") or [],
                    "reader_latency_ms": t.get("reader_latency_ms"),
                    "erp_latency_ms": t.get("erp_latency_ms"),
                    "writer_latency_ms": t.get("writer_latency_ms"),
                    "total_latency_ms": t.get("total_latency_ms"),
                    "prompt_tokens": t.get("prompt_tokens"),
                    "cached_tokens": t.get("cached_tokens") or 0,
                    "completion_tokens": t.get("completion_tokens"),
                    "reasoning_tokens": t.get("reasoning_tokens"),
                    "total_tokens": t.get("total_tokens"),
                    "cost_usd": t.get("cost_usd"),
                    "error_state": t.get("error_state"),
                },
                "reader": t.get("reader_json"),
                "state_diff": t.get("state_diff_json"),
                "matcher_erp": t.get("matcher_erp_json"),
                "dialog_decision": t.get("dialog_decision_json"),
                "raw_writer": t.get("raw_writer_json"),
            }
        )

    return {"summary": summary, "turns": turns_out}


def render_export_markdown(export_data: Dict[str, Any]) -> str:
    s = export_data["summary"]
    lines = [
        f"# CNC Leaders Chat Export — `{s['session_id']}`",
        "",
        "## Session Metrics Summary",
        f"- **Turns:** {s['turn_count']} (Fast-Path: {s['fast_path_turns']})",
        f"- **Total Cost:** ${s['total_cost_usd']:.5f} USD",
        f"- **Tokens:** {s['tokens']['total']} total ({s['tokens']['prompt']} prompt / {s['tokens']['cached']} cached / {s['tokens']['completion']} completion / {s['tokens']['reasoning']} reasoning)",
        f"- **Avg Latency:** {s['latency_ms']['avg_total']} ms total (Reader: {s['latency_ms']['avg_reader']} ms | ERP: {s['latency_ms']['avg_erp']} ms | Writer: {s['latency_ms']['avg_writer']} ms)",
        f"- **Guard Statuses:** {json.dumps(s['guard_counts'], ensure_ascii=False)}",
        f"- **Errors:** {len(s['errors'])}",
        "",
        "---",
        "",
        "## Conversation & Turn Traces",
        "",
    ]
    for t in export_data["turns"]:
        m = t["metrics"]
        lines.append(f"### Turn {t['turn']} (Trace #{t['trace_id']}) — `{t['timestamp_utc']}`")
        lines.append(f"**Customer:** {t['user_message']}")
        lines.append("")
        for bi, b in enumerate(t["assistant_bubbles"], 1):
            quoted = "\n".join(f"> {ln}" for ln in str(b).splitlines())
            lines.append(f"**Agent (Bubble {bi}):**\n{quoted}")
            lines.append("")
        if t["images"]:
            lines.append("**Images:** " + ", ".join(f"`{im.get('sku')}` ({im.get('url')})" for im in t["images"]))
            lines.append("")
        lines.append(
            f"- **Rule:** `{m['dialog_rule_fired']}` | **Fast-Path:** `{m['fast_path']}` | **Guard:** `{m['guard_status']}` | "
            f"**Latency:** `{m['total_latency_ms']} ms` (R:{m['reader_latency_ms']} / E:{m['erp_latency_ms']} / W:{m['writer_latency_ms']}) | "
            f"**Tokens:** `{m['total_tokens']}` | **Cost:** `${(m['cost_usd'] or 0.0):.5f}`"
        )
        reader_out = (t.get("reader") or {}).get("output") or {}
        lines.append(f"- **Reader Intent:** `{reader_out.get('intent')}` | **Items:** `{json.dumps(reader_out.get('items', []), ensure_ascii=False)}`")
        lines.append("")
    return "\n".join(lines)


@app.get("/export/{session_id}")
def export_session(
    session_id: str,
    format: Literal["json", "md"] = Query(default="json"),
):
    sid = session_id.strip()
    data = build_session_export(sid)
    if format == "md":
        md_text = render_export_markdown(data)
        return PlainTextResponse(
            content=md_text,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{sid}_export.md"'},
        )
    return JSONResponse(
        content=data,
        headers={"Content-Disposition": f'attachment; filename="{sid}_export.json"'},
    )


@app.post("/feedback/eval-failure")
def save_eval_failure(req: EvalFailureRequest) -> Dict[str, Any]:
    """Append a turn failure to evals/pending_failures.jsonl (never modifies frozen dev/held_out)."""
    PENDING_FAILURES_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "id": f"fail_{uuid.uuid4().hex[:10]}",
        "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "pending_review",
        "session_id": req.session_id,
        "trace_id": req.trace_id,
        "user_message": req.user_message,
        "assistant_bubbles": req.assistant_bubbles,
        "note": req.note.strip(),
        "expected_behavior": req.expected_behavior.strip(),
        "trace_snapshot": req.trace_snapshot,
    }
    with PENDING_FAILURES_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {
        "status": "saved",
        "id": record["id"],
        "file": str(PENDING_FAILURES_PATH.relative_to(ROOT_DIR)),
    }


@app.post("/feedback/lesson")
def propose_lesson(req: ProposeLessonRequest) -> Dict[str, Any]:
    """Write a proposed vocabulary/rule/fact lesson to data/lessons/pending/ (NEVER auto-activated)."""
    PENDING_LESSONS_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    lesson_id = f"lesson_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    payload = {
        "id": lesson_id,
        "created_at_utc": now.isoformat(),
        "status": "pending_owner_approval",
        "active_in_runtime": False,
        "kind": req.kind,
        "term_or_topic": req.term_or_topic.strip(),
        "meaning_or_value": req.meaning_or_value.strip(),
        "note": req.note.strip(),
        "source_message": req.source_message.strip(),
        "session_id": req.session_id,
        "trace_id": req.trace_id,
    }
    file_path = PENDING_LESSONS_DIR / f"{lesson_id}.yaml"
    file_path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return {
        "status": "proposed_pending_approval",
        "id": lesson_id,
        "active_in_runtime": False,
        "file": str(file_path.relative_to(ROOT_DIR)),
    }
