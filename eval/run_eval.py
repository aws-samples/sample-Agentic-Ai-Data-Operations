#!/usr/bin/env python3
"""ADOP eval runner.

  python3 -m eval.run_eval                          # all cases, offline stages
  python3 -m eval.run_eval --case subscription_billing --deploy live --yes
  python3 -m eval.run_eval --score-workload workloads/eval_x --events eval/results/<run>/agent_events.jsonl
  python3 -m eval.run_eval scenario [--name N ...] [--parallel 2] [--dry-run] [--list]   # headless claude subsessions
  python3 -m eval.run_eval mark --run-id R --agent metadata-agent --event start|end [--status success]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from eval import deploy, stages
from eval.kpis import (compare_to_baseline, run_stage, skipped, summary_kpis, verdict, write_reports)
from shared.utils.ascii_display import checklist_block, stage_block

RESULTS = Path(__file__).resolve().parent / "results"
BASELINE = Path(__file__).resolve().parent / "baseline.json"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def cmd_mark(a: argparse.Namespace) -> int:
    d = RESULTS / a.run_id
    d.mkdir(parents=True, exist_ok=True)
    with (d / "agent_events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now(), "agent": a.agent, "event": a.event, "status": a.status}) + "\n")
    print(f"marked {a.event} {a.agent}")
    return 0


def _live(workload: Path, sample: Path, run_id: str, answers: dict, keep: bool, out_dir: Path) -> int:
    from eval import live
    exp = live.expected_silver_rows(sample, answers.get("primary_key", []), str(answers.get("dedup_strategy", "none"))) \
        if sample.exists() else None
    res = run_stage("live_run", lambda r: live.live_run(workload, run_id, r, sample_csv=sample, expect_silver_rows=exp, keep=keep))
    v = verdict([res])
    summary = summary_kpis(workload.name, [res])
    write_reports(out_dir / "live", f"{run_id}/live", summary, [res], v, [])
    render_terminal(f"{workload.name} (LIVE AWS)", v, summary, [res], [])
    print(json.dumps({k: res.kpis[k] for k in res.kpis if k in ("job_states", "row_counts", "silver_rows_expected",
                      "silver_rows_actual", "resources_cleaned", "verify_skipped")}, indent=1, default=str))
    return 0 if v == "READY" else 1


def cmd_live(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="eval live", description="Run an already-built workload on AWS (sandbox only).")
    p.add_argument("--workload", type=Path, required=True); p.add_argument("--sample", type=Path, required=True)
    p.add_argument("--primary-key", action="append", default=[]); p.add_argument("--dedup", default="none")
    p.add_argument("--yes", action="store_true", required=True, help="confirms the account is a sandbox")
    p.add_argument("--keep", action="store_true"); p.add_argument("--run-id")
    a = p.parse_args(argv)
    run_id = a.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:4]
    return _live(a.workload, a.sample, run_id.lower(), {"primary_key": a.primary_key, "dedup_strategy": a.dedup}, a.keep, RESULTS / run_id)


def cmd_scenario(argv: list[str]) -> int:
    from eval import scenarios
    p = argparse.ArgumentParser(prog="eval scenario")
    p.add_argument("--name", action="append", help="scenario (repeatable); default all")
    p.add_argument("--list", action="store_true"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--parallel", type=int, default=1); p.add_argument("--clean", action="store_true")
    p.add_argument("--run-id")
    p.add_argument("--deploy", choices=["none", "live"], default="none")
    p.add_argument("--yes", action="store_true", help="required with --deploy live: confirms a sandbox account")
    p.add_argument("--keep", action="store_true")
    a = p.parse_args(argv)
    if a.deploy == "live" and not a.yes:
        print("refusing: --deploy live runs Glue jobs in AWS; re-run with --yes against a sandbox account", file=sys.stderr)
        return 2
    if a.list:
        print("\n".join(scenarios.list_scenarios()))
        return 0
    run_id = a.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:4]
    reps = scenarios.run_many(a.name or scenarios.list_scenarios(), RESULTS / run_id, a.parallel,
                              dry_run=a.dry_run, clean=a.clean)
    rc = 0
    for idx, r in enumerate(reps):
        if r.get("dry_run"):
            print(f"[dry-run] {r['scenario']} -> workload {r['workload']}\n  " + " ".join(map(str, r["command"][:3])) + " ...")
            continue
        print(scenarios.render_md(r))
        rc = rc or (0 if r["ok"] else 1)
        if a.deploy == "live":
            sc = scenarios.load_scenario(r["scenario"])
            sample = scenarios.ROOT / (sc.sample_csv or f"eval/cases/{sc.case}/sample.csv")
            if r["ok"]:
                rc = rc or _live(scenarios.ROOT / "workloads" / r["workload"], sample, f"{run_id.lower()}-{idx}",
                                 sc.human_answers, a.keep, RESULTS / run_id)
            else:
                print(f"live deploy skipped: scenario failed at {r['failed_step']}")
                rc = 1
    if not a.dry_run:
        print(f"reports: {RESULTS / run_id}")
    return rc


def run_case(name: str, a: argparse.Namespace, run_id: str) -> tuple[str, dict, list]:
    with tempfile.TemporaryDirectory(prefix=f"adop_eval_{name}_") as tmp:
        case = stages.load_case(name, Path(tmp))
        out = []
        out.append(run_stage("contracts", lambda r: stages.stage_contracts(case, r)))
        out.append(run_stage("codegen", lambda r: stages.stage_codegen(case, r)))
        gen_ok = out[-1].status == "pass"
        for nm, fn in (("determinism", stages.stage_determinism), ("drift", stages.stage_drift),
                       ("static", stages.stage_static), ("sample_data", stages.stage_sample_data),
                       ("deploy_plan", stages.stage_deploy_plan),
                       ("skills_resolution", stages.stage_skills_resolution)):
            out.append(run_stage(nm, lambda r, fn=fn: fn(case, r)) if gen_ok
                       else skipped(nm, "codegen failed; stage not run"))
        if a.deploy == "live":
            if not gen_ok:
                out.append(skipped("deploy_live", "codegen failed"))
            else:
                out.append(run_stage("deploy_live", lambda r: deploy.deploy_live(
                    case.workload_dir, name, run_id, r, keep=a.keep)))
        else:
            out.append(skipped("deploy_live", "offline run (use --deploy live --yes)"))
        v = verdict(out)
        summary = summary_kpis(name, out)
    return v, summary, out


def render_terminal(name: str, v: str, summary: dict, out: list, regressions: list[str]) -> None:
    print(stage_block(f"EVAL {name.upper()} - {v}", [
        f"pass rate {summary['stage_pass_rate']:.0%}  runtime {summary['total_runtime_ms']} ms",
        f"critical {summary['critical_findings']}  warnings {summary['warnings']}"]))
    print(checklist_block("STAGES", [(s.status == "pass", f"{s.name} [{s.status}] {s.duration_ms} ms") for s in out]))
    for s in out:
        for f in s.findings:
            print(f"  [{f.severity}] {s.name}/{f.code}: {f.message} {f.artifact}")
    for r in regressions:
        print(f"  [regression] {r}")


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if argv and argv[0] == "mark":
        p = argparse.ArgumentParser(prog="eval mark")
        p.add_argument("--run-id", required=True); p.add_argument("--agent", required=True)
        p.add_argument("--event", choices=["start", "end"], required=True); p.add_argument("--status", default="success")
        return cmd_mark(p.parse_args(argv[1:]))

    if argv and argv[0] == "scenario":
        return cmd_scenario(argv[1:])
    if argv and argv[0] == "live":
        return cmd_live(argv[1:])

    p = argparse.ArgumentParser(prog="eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--case", action="append", help="case name (repeatable); default all")
    p.add_argument("--deploy", choices=["none", "live"], default="none")
    p.add_argument("--yes", action="store_true", help="required with --deploy live: confirms a sandbox account")
    p.add_argument("--keep", action="store_true", help="skip cleanup of deployed sandbox resources")
    p.add_argument("--run-id"); p.add_argument("--score-workload", type=Path)
    p.add_argument("--events", type=Path, help="agent_events.jsonl from `eval mark`")
    p.add_argument("--update-baseline", action="store_true")
    p.add_argument("--list", action="store_true")
    a = p.parse_args(argv)

    if a.list:
        print("\n".join(stages.available_cases()))
        return 0
    if a.deploy == "live" and not a.yes:
        print("refusing: --deploy live creates AWS resources; re-run with --yes against a sandbox account", file=sys.stderr)
        return 2
    run_id = a.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:4]

    if a.score_workload:
        res = run_stage("agent_flow", lambda r: stages.stage_agent_flow(a.score_workload, a.events, r))
        v = verdict([res])
        summary = summary_kpis(a.score_workload.name, [res])
        write_reports(RESULTS / run_id, run_id, summary, [res], v, [])
        render_terminal(a.score_workload.name, v, summary, [res], [])
        return 0 if v == "READY" else 1

    baseline_all = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    rc, new_baseline = 0, dict(baseline_all)
    for name in a.case or stages.available_cases():
        v, summary, out = run_case(name, a, run_id)
        regs = compare_to_baseline(summary, baseline_all.get(name))
        write_reports(RESULTS / run_id / name, f"{run_id}/{name}", summary, out, v, regs)
        render_terminal(name, v, summary, out, regs)
        new_baseline[name] = {k: summary[k] for k in ("stage_pass_rate", "stage_runtime_ms")}
        rc = rc or (1 if v != "READY" or regs else 0)
    if a.update_baseline:
        BASELINE.write_text(json.dumps(new_baseline, indent=2, sort_keys=True) + "\n")
        print(f"baseline updated: {BASELINE}")
    print(f"reports: {RESULTS / run_id}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
