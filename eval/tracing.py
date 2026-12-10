"""Write the mandatory per-workload trace + readable log for a scenario run.

A headless scenario session is the orchestrator but never instantiated AgentTracer, so workloads/<wl>/logs/ stayed empty
(CLAUDE.md: every run MUST produce logs/trace_events.jsonl). This rebuilds the trace from the session transcript, the
agents' run/decisions.jsonl and the conformance results, using the repo's own AgentTracer, and writes a human-readable
logs/run_summary.txt built from ascii_display.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from shared.logging.agent_tracer import AgentTracer
from shared.utils.ascii_display import phase_tracker, stage_block, title_banner

AGENT_PHASE = {"metadata-agent": 4, "transformation-agent": 4, "quality-agent": 4, "dag-agent": 4}  # Phase 4 = Build


def write_trace(base: Path, workload: str, run_id: str, rep: dict[str, Any], session: dict[str, Any]) -> Path:
    logs = base / "logs"
    logs.mkdir(exist_ok=True)
    out = logs / "trace_events.jsonl"
    tr = AgentTracer(run_id=run_id, workload_name=workload)
    tr.operational_event("run_start", agent_name="orchestrator", phase=0, status="success",
                         payload={"scenario": rep["scenario"], "mode": "headless eval; answers are fixtures"})
    tr.operational_event("phase_transition", agent_name="orchestrator", phase=1, status="success",
                         payload={"note": "human_answers seeded by the eval runner (orchestrator role), not asked"})
    for a in session["agents"]:
        ph = AGENT_PHASE.get(a["agent"])
        tr.operational_event("agent_start", agent_name=a["agent"], phase=ph, status="started",
                             payload={"start_s": a.get("start")})
        tr.operational_event("agent_end", agent_name=a["agent"], phase=ph, status="error" if a["error"] else "success",
                             duration_ms=(a["duration_s"] or 0) * 1000, payload={"end_s": a.get("end")})
    dec = base / "run/decisions.jsonl"
    if dec.exists():
        for line in dec.read_text(encoding="utf-8").splitlines():
            if line.strip():
                d = json.loads(line)
                tr.cognitive_event("decision_made", agent_name=d.get("agent", ""), phase=4, payload=d)
    for c in rep.get("conformance", []):
        tr.operational_event("conformance_check", agent_name="eval", phase=4, status="pass" if c["ok"] else "fail", payload=c)
    k = rep["kpis"]
    tr.operational_event("run_end", agent_name="orchestrator", phase=4, status="success" if rep["ok"] else "failed",
                         payload={"failed_step": rep["failed_step"], "cost_usd": k["cost_usd"], "turns": k["turns"],
                                  "wall_s": k["wall_s"], "tool_errors": k["tool_errors"]})
    tr.flush_to_file(str(out))
    tl = [f"{a['agent']:<22} {a['duration_s']}s" + ("  (error)" if a["error"] else "") for a in session["agents"]]
    steps = [f"[{'x' if s['ok'] else ' '}] {s['step']:<20} {s['evidence']}" for s in rep["steps"]]
    (logs / "run_summary.txt").write_text("\n\n".join([
        title_banner(), phase_tracker(4, workload, f"scenario {rep['scenario']}: {'PASS' if rep['ok'] else 'FAIL at ' + str(rep['failed_step'])}"),
        stage_block("AGENT TIMELINE", tl or ["no sub-agents spawned"]), stage_block("PIPELINE STEPS", steps),
        f"trace: logs/trace_events.jsonl ({len(tr.events)} events); view: python3 -m shared.logging.trace_viewer {out}"]) + "\n",
        encoding="utf-8")
    return out
