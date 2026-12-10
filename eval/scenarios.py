"""Scenario runner: drives a headless `claude -p` subsession end to end, then explains where it failed.

Flow: seed an isolated workloads/eval_* dir -> spawn claude (stream-json) -> capture timestamped events
-> grade the produced workload -> locate the first failed pipeline step -> map evidence to recommendations.
Hooks stay ON, so gate/codegen violations are observed, not bypassed.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

from eval import conformance, stages
from eval.kpis import StageResult, run_stage, verdict
from shared.codegen.drift_validator import verify_workload

ROOT = Path(__file__).resolve().parent.parent
SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"


@dataclass
class Scenario:
    name: str
    case: str
    prompt: str
    human_answers: dict[str, Any]
    timeout_s: int = 1800
    max_budget_usd: float = 15.0
    allowed_tools: list[str] = field(default_factory=list)
    model: str | None = None
    description: str = ""
    sample_csv: str | None = None  # repo-relative; default eval/cases/<case>/sample.csv


def list_scenarios() -> list[str]:
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.yaml"))


def load_scenario(name: str) -> Scenario:
    d = yaml.safe_load((SCENARIO_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
    return Scenario(**{k: d[k] for k in d if k in Scenario.__dataclass_fields__})


def seed_workload(sc: Scenario, run_id: str) -> tuple[str, Path]:
    """Create workloads/eval_<name>_<id>/ with the fixture answers. Only ever touches eval_* dirs."""
    wl = f"eval_{sc.name[:24]}_{run_id[-6:]}"
    base = ROOT / "workloads" / wl
    (base / "run").mkdir(parents=True, exist_ok=True)
    (base / "logs").mkdir(exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    ctx = {"schema_version": "v1", "run_id": f"run-{wl}", "workload_name": wl, "started_at": now,
           "template_version": "1.0.0", "current_phase": "3", "input_hash": uuid.uuid4().hex[:16],
           "random_seed": 42, "timestamp_mode": "fixed",
           "human_answers": {"recorded_at": now, **sc.human_answers},
           "previous_phases": [{"phase": i, "agent": "orchestrator", "status": "success", "completed_at": now}
                               for i in (0, 1, 2)]}
    (base / "run" / "context.json").write_text(json.dumps(ctx, indent=2) + "\n", encoding="utf-8")
    # Written by the eval runner (the orchestrator role), never by a sub-agent. Marks fixture answers.
    (base / ".discovery_complete").write_text(f"eval-seeded from scenario {sc.name} at {now}\n", encoding="utf-8")
    return wl, base


def build_command(sc: Scenario, wl: str, sample_csv: str) -> list[str]:
    prompt = sc.prompt.format(workload=wl, sample_csv=sample_csv)
    cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--permission-mode", "acceptEdits", "--max-budget-usd", str(sc.max_budget_usd),
           "--no-session-persistence"]
    if sc.allowed_tools:
        cmd += ["--allowedTools", *sc.allowed_tools]
    if sc.model:
        cmd += ["--model", sc.model]
    return cmd


Runner = Callable[[list[str], Path, int], tuple[list[dict], str, bool]]


def default_runner(cmd: list[str], cwd: Path, timeout_s: int, sink: Path | None = None) -> tuple[list[dict], str, bool]:
    """Stream stdout line by line, stamping each event with a monotonic receive time."""
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)  # nosec B603
    events: list[dict] = []
    t0, timed_out = time.monotonic(), False
    assert proc.stdout is not None
    import threading
    timer = threading.Timer(timeout_s, lambda: (proc.kill(), None))
    timer.start()
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                ev = {"type": "raw", "text": line}
            if not isinstance(ev, dict):
                ev = {"type": "raw", "text": line}
            ev["_t"] = round(time.monotonic() - t0, 2)
            events.append(ev)
            if sink:  # persist as we go so a crash in analysis never loses the transcript
                with sink.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev) + "\n")
        proc.wait()
    finally:
        timed_out = not timer.is_alive() and (time.monotonic() - t0) >= timeout_s
        timer.cancel()
    return events, (proc.stderr.read() if proc.stderr else ""), timed_out


# ------------------------------------------------------------------ analysis
def _blocks(ev: dict) -> Iterable[dict]:
    m = ev.get("message")
    c = m.get("content") if isinstance(m, dict) else None
    return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []


def _text(x: Any) -> str:
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return " ".join(_text(i.get("text", "") if isinstance(i, dict) else i) for i in x)
    return str(x)


def extract_session(events: list[dict]) -> dict[str, Any]:
    uses: dict[str, dict] = {}
    agents: dict[str, dict] = {}
    tool_calls = 0
    errors: list[dict] = []
    for ev in events:
        for b in _blocks(ev):
            if b.get("type") == "tool_use":
                tool_calls += 1
                uses[b["id"]] = {"name": b.get("name"), "t": ev["_t"], "input": b.get("input", {})}
                if b.get("name") in ("Agent", "Task"):
                    agents[b["id"]] = {"agent": b["input"].get("subagent_type", "general-purpose"), "start": ev["_t"]}
            elif b.get("type") == "tool_result":
                use = uses.get(b.get("tool_use_id"), {})
                if b.get("tool_use_id") in agents:
                    agents[b["tool_use_id"]]["end"] = ev["_t"]
                    agents[b["tool_use_id"]]["error"] = bool(b.get("is_error"))
                if b.get("is_error"):
                    errors.append({"tool": use.get("name"), "t": ev["_t"], "text": _text(b.get("content"))[:600],
                                   "path": str((use.get("input") or {}).get("file_path", ""))})
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    return {"tool_calls": tool_calls, "errors": errors, "result": result,
            "agents": [{"agent": a["agent"], "duration_s": round(a["end"] - a["start"], 1) if "end" in a else None,
                        "start": a["start"], "end": a.get("end"), "error": a.get("error", False)} for a in agents.values()]}


# (regex over error text / result text, code, recommendation)
RECOMMENDATIONS: list[tuple[str, str, str]] = [
    (r"check-discovery-gate|discovery_complete", "discovery_gate",
     "The Phase 1 gate blocked a write. For eval, check seed_workload() wrote .discovery_complete; in real runs only the orchestrator may create it."),
    (r"enforce_template_codegen|ADOP_RENDERER_TOKEN|renderer", "codegen_hook",
     "An agent wrote scripts/dags/sql directly. Tighten the agent prompt in .claude/agents/<agent>.md: build a spec and call shared.codegen.renderer.render()."),
    (r"MissingSlotError", "missing_slot",
     "A template needs a slot the spec does not provide. Extend contracts/v1/*.schema.json and bump template_version; do not edit the template (CLAUDE.md)."),
    (r"jsonschema|ValidationError|SpecValidationError|does not match schema", "spec_invalid",
     "A spec failed contracts/v1. Compare the agent's spec with eval/cases/*/config/*.yaml and the schema's required fields/enums."),
    (r"mcp__|MCP server|not connected", "mcp_unavailable",
     "Sub-agents have no MCP access by design; a required MCP server may also be down (check /mcp). Keep eval scenarios AWS-free."),
    (r"Permission to use|permission denied|not allowed|requires approval", "permission_denied",
     "A tool was not in the scenario's allowed_tools. Add it if intended, otherwise tighten the prompt."),
    (r"Unknown (agent|subagent)|Agent type .* not found", "unknown_agent",
     "The subagent name does not exist. Check the file names under .claude/agents/."),
    (r"(?i)credit balance|not logged in|authentication|api key", "claude_auth",
     "The `claude` CLI is not authenticated for headless use. Run `claude` interactively once or log in, then re-run."),
]
STEP_ADVICE = {
    "seeded": "Seeding failed - check write permissions on workloads/.",
    "metadata": "metadata-agent did not produce config/source.yaml. Read its entry in run/decisions.jsonl and the transcript for its blocking_issues.",
    "transformation": "transformation-agent did not produce config/transformations.yaml plus rendered scripts/transform/*. Check the renderer errors above and the silver/gold spec against contracts/v1.",
    "quality": "quality-agent did not produce config/quality_rules.yaml plus scripts/quality/*. Check that thresholds in context.json map to quality_gates.",
    "dag": "dag-agent did not produce config/schedule.yaml plus dags/*.py. dag_spec.schedule needs both cron and timezone from human_answers.",
    "drift_clean": "Generated artifacts differ from a re-render. Something edited rendered output by hand; regenerate via the renderer.",
    "tests_pass": "Workload tests failed. Run `python3 -m pytest workloads/<wl>/tests -x` and read the first failure.",
    "answers_conformance": "An artifact disagrees with a human answer (see Conformance). Fix the agent that wrote it; the answer in context.json is authoritative.",
    "gate_protocol": "The interview protocol was violated (see Conformance): answers changed, marker forged, an agent asked or wrote policy files.",
    "completed": "The session never printed EVAL_DONE. See the termination reason (turns, budget, timeout) and the last assistant message.",
}


def grade(sc: Scenario, wl: str, base: Path, session: dict, timed_out: bool, events: list[dict]) -> dict[str, Any]:
    result = session["result"]
    final_text = str(result.get("result", ""))
    has = lambda *rel: all((base / r).exists() for r in rel)  # noqa: E731
    gen = lambda d: any(p.is_file() and p.suffix in (".py", ".sql", ".yaml") for p in (base / d).rglob("*")) if (base / d).exists() else False  # noqa: E731
    spawned = {a["agent"] for a in session["agents"]}
    try:
        drift = [r for r in verify_workload(base).reports if not r.ok]
    except Exception:  # noqa: BLE001
        drift = ["verify_crashed"]
    tests_dir = base / "tests"
    tests_rc = None
    if any(tests_dir.rglob("test_*.py")) if tests_dir.exists() else False:
        tests_rc = subprocess.run(["python3", "-m", "pytest", "-q", "-x", str(tests_dir)], cwd=ROOT,  # nosec B603 B607
                                  capture_output=True, text=True, timeout=300).returncode
    answer_checks = conformance.check_answers(base, sc.human_answers) if (base / "config").exists() else []
    protocol_checks = conformance.check_protocol(base, sc.human_answers, events)
    steps = [
        ("seeded", has("run/context.json", ".discovery_complete"), "context.json + marker"),
        ("metadata", has("config/source.yaml"), "metadata-agent spawned" if "metadata-agent" in spawned else "metadata-agent NOT spawned"),
        ("transformation", has("config/transformations.yaml") and gen("scripts/transform"), "transformations.yaml + scripts/transform"),
        ("quality", has("config/quality_rules.yaml") and gen("scripts/quality"), "quality_rules.yaml + scripts/quality"),
        ("dag", has("config/schedule.yaml") and gen("dags"), "schedule.yaml + dags/"),
        ("drift_clean", not drift and gen("scripts"), f"{len(drift)} drifted artifact(s)"),
        ("tests_pass", tests_rc == 0 if tests_rc is not None else False, "no workload tests found" if tests_rc is None else f"pytest rc={tests_rc}"),
        ("answers_conformance", bool(answer_checks) and all(c[1] for c in answer_checks),
         f"{sum(c[1] for c in answer_checks)}/{len(answer_checks)} answers match artifacts"),
        ("gate_protocol", all(c[1] for c in protocol_checks), f"{sum(c[1] for c in protocol_checks)}/{len(protocol_checks)} protocol checks"),
        ("completed", "EVAL_DONE" in final_text and not timed_out, "EVAL_DONE seen" if "EVAL_DONE" in final_text else "no EVAL_DONE"),
    ]
    failed = next((s for s in steps if not s[1]), None)
    corpus = "\n".join([e["text"] for e in session["errors"]] + [final_text] + [str(d) for d in result.get("permission_denials", [])])
    recs: list[dict] = []
    for pat, code, advice in RECOMMENDATIONS:
        if re.search(pat, corpus):
            recs.append({"code": code, "recommendation": advice})
    sub = result.get("subtype", "none")
    if timed_out:
        recs.append({"code": "timeout", "recommendation": f"Hit the {sc.timeout_s}s timeout. Raise timeout_s or check the transcript for a stuck step/agent."})
    if sub == "error_max_turns":
        recs.append({"code": "max_turns", "recommendation": "Ran out of turns - the agent was looping. Inspect repeated tool errors."})
    if "budget" in sub:
        recs.append({"code": "budget", "recommendation": f"Exceeded max_budget_usd={sc.max_budget_usd}. Raise it or reduce scenario scope."})
    if "EVAL_BLOCKED" in final_text:
        recs.append({"code": "agent_blocked", "recommendation": "The agent reported EVAL_BLOCKED: " + final_text.split("EVAL_BLOCKED:", 1)[-1].strip()[:300]})
    if failed:
        recs.append({"code": f"step_{failed[0]}", "recommendation": STEP_ADVICE[failed[0]]})
    usage = result.get("usage", {}) or {}
    return {
        "scenario": sc.name, "workload": wl, "ok": failed is None,
        "failed_step": failed[0] if failed else None,
        "steps": [{"step": n, "ok": ok, "evidence": ev} for n, ok, ev in steps],
        "kpis": {"wall_s": round(max((e["_t"] for e in events), default=0.0), 1),
                 "api_duration_s": round(result.get("duration_ms", 0) / 1000, 1), "turns": result.get("num_turns"),
                 "cost_usd": result.get("total_cost_usd"), "input_tokens": usage.get("input_tokens"),
                 "output_tokens": usage.get("output_tokens"), "tool_calls": session["tool_calls"],
                 "tool_errors": len(session["errors"]), "hook_or_permission_denials": len(result.get("permission_denials", [])),
                 "agents": session["agents"], "termination": "timeout" if timed_out else sub},
        "conformance": [{"check": n, "ok": ok, "evidence": ev} for n, ok, ev in answer_checks + protocol_checks],
        "errors": session["errors"][:10], "recommendations": recs,
    }


def run_scenario(name: str, out_dir: Path, *, dry_run: bool = False, runner: Runner = default_runner,
                 clean: bool = False, run_id: str | None = None) -> dict[str, Any]:
    sc = load_scenario(name)
    run_id = run_id or uuid.uuid4().hex[:8]
    sample = sc.sample_csv or f"eval/cases/{sc.case}/sample.csv"
    wl, base = seed_workload(sc, run_id)
    cmd = build_command(sc, wl, sample)
    if dry_run:
        shutil.rmtree(base, ignore_errors=True)
        return {"scenario": name, "workload": wl, "dry_run": True, "command": cmd}
    d = out_dir / f"scenario_{name}"
    d.mkdir(parents=True, exist_ok=True)
    if runner is default_runner:
        (d / "transcript.jsonl").unlink(missing_ok=True)
        runner = lambda c, w, t: default_runner(c, w, t, sink=d / "transcript.jsonl")  # noqa: E731
    events, stderr, timed_out = runner(cmd, ROOT, sc.timeout_s)
    session = extract_session(events)
    rep = grade(sc, wl, base, session, timed_out, events)
    try:  # logs/trace_events.jsonl is mandatory (CLAUDE.md); a tracing failure must not hide the grade
        from eval import tracing
        rep["trace"] = str(tracing.write_trace(base, wl, f"run-{wl}", rep, session).relative_to(ROOT))
    except Exception as exc:  # noqa: BLE001
        rep["recommendations"].append({"code": "trace_failed", "recommendation": f"could not write trace: {type(exc).__name__}: {exc}"})
    if not events:
        rep["recommendations"].insert(0, {"code": "no_output", "recommendation":
                                          "claude produced no events. stderr: " + stderr.strip()[:300]})
    (d / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    (d / "report.json").write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    (d / "report.md").write_text(render_md(rep), encoding="utf-8")
    if clean:
        shutil.rmtree(base, ignore_errors=True)
    return rep


def render_md(rep: dict) -> str:
    k = rep["kpis"]
    md = [f"# Scenario {rep['scenario']} - {'PASS' if rep['ok'] else 'FAIL at ' + str(rep['failed_step'])}", "",
          f"wall {k['wall_s']}s | turns {k['turns']} | cost ${k['cost_usd']} | tokens in/out {k['input_tokens']}/{k['output_tokens']} "
          f"| tool calls {k['tool_calls']} (errors {k['tool_errors']}) | ended: {k['termination']}", "",
          "| Step | OK | Evidence |", "|---|---|---|"]
    md += [f"| {s['step']} | {'yes' if s['ok'] else 'NO'} | {s['evidence']} |" for s in rep["steps"]]
    if k["agents"]:
        md += ["", "## Agents", *[f"- {a['agent']}: {a['duration_s']}s{' (error)' if a['error'] else ''}" for a in k["agents"]]]
    if rep.get("conformance"):
        md += ["", "## Conformance (answers vs artifacts, gate protocol)", "| Check | OK | Evidence |", "|---|---|---|",
               *[f"| {c['check']} | {'yes' if c['ok'] else 'NO'} | {c['evidence']} |" for c in rep["conformance"]]]
    if rep["errors"]:
        md += ["", "## Tool errors", *[f"- {e['tool']} @ {e['t']}s: {e['text'][:200]!r}" for e in rep["errors"]]]
    if rep["recommendations"]:
        md += ["", "## Recommendations", *[f"- **{r['code']}**: {r['recommendation']}" for r in rep["recommendations"]]]
    return "\n".join(md) + "\n"


def run_many(names: list[str], out_dir: Path, parallel: int = 1, **kw) -> list[dict]:
    if parallel > 1 and len(names) > 1:
        with ThreadPoolExecutor(max_workers=parallel) as ex:
            return list(ex.map(lambda n: run_scenario(n, out_dir, **kw), names))
    return [run_scenario(n, out_dir, **kw) for n in names]
