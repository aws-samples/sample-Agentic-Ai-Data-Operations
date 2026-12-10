"""Result model, KPI thresholds, readiness verdict and report writers."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

PASS, FAIL, SKIP = "pass", "fail", "skip"

# Stages whose failure makes the verdict NOT_READY. Others (deploy_live,
# agent_flow) are required only when they were requested and ran.
CORE_STAGES = ("contracts", "codegen", "determinism", "drift", "static", "sample_data", "deploy_plan")

# Regression budget versus eval/baseline.json.
RUNTIME_REGRESSION_FACTOR = 1.5
RUNTIME_REGRESSION_FLOOR_MS = 250  # ignore noise below this absolute delta


@dataclass
class Finding:
    severity: str  # critical | warning | info
    code: str
    message: str
    artifact: str = ""


@dataclass
class StageResult:
    name: str
    status: str = PASS
    duration_ms: float = 0.0
    kpis: dict[str, Any] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    detail: str = ""

    def fail(self, code: str, message: str, artifact: str = "", severity: str = "critical") -> None:
        self.findings.append(Finding(severity, code, message, artifact))
        if severity == "critical":
            self.status = FAIL


def run_stage(name: str, fn: Callable[[StageResult], None]) -> StageResult:
    """Run fn(result) with timing. An unhandled exception becomes a failed stage."""
    res = StageResult(name=name)
    t0 = time.perf_counter()
    try:
        fn(res)
    except Exception as exc:  # noqa: BLE001 - a crashing stage is itself a finding
        res.fail("stage_crashed", f"{type(exc).__name__}: {exc}")
    res.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
    return res


def skipped(name: str, why: str) -> StageResult:
    return StageResult(name=name, status=SKIP, detail=why)


def verdict(stages: list[StageResult]) -> str:
    for s in stages:
        required = s.name in CORE_STAGES or s.status != SKIP
        if required and s.status == FAIL:
            return "NOT_READY"
    ran = [s for s in stages if s.status != SKIP]
    return "READY" if ran and all(s.status == PASS for s in ran) else "NOT_READY"


def summary_kpis(case: str, stages: list[StageResult]) -> dict[str, Any]:
    ran = [s for s in stages if s.status != SKIP]
    findings = [f for s in stages for f in s.findings]
    return {
        "case": case,
        "stages_run": len(ran),
        "stages_passed": sum(s.status == PASS for s in ran),
        "stage_pass_rate": round(sum(s.status == PASS for s in ran) / len(ran), 3) if ran else 0.0,
        "total_runtime_ms": round(sum(s.duration_ms for s in stages), 1),
        "critical_findings": sum(f.severity == "critical" for f in findings),
        "warnings": sum(f.severity == "warning" for f in findings),
        "stage_runtime_ms": {s.name: s.duration_ms for s in stages},
    }


def compare_to_baseline(summary: dict[str, Any], baseline: dict[str, Any] | None) -> list[str]:
    """Return human-readable regression messages (empty list = no regression)."""
    if not baseline:
        return []
    out: list[str] = []
    if summary["stage_pass_rate"] < baseline.get("stage_pass_rate", 0):
        out.append(f"stage_pass_rate {baseline['stage_pass_rate']} -> {summary['stage_pass_rate']}")
    for stage, ms in summary["stage_runtime_ms"].items():
        base = baseline.get("stage_runtime_ms", {}).get(stage)
        if base and ms > base * RUNTIME_REGRESSION_FACTOR and ms - base > RUNTIME_REGRESSION_FLOOR_MS:
            out.append(f"runtime[{stage}] {base}ms -> {ms}ms (>{RUNTIME_REGRESSION_FACTOR}x)")
    return out


def write_reports(out_dir: Path, run_id: str, summary: dict[str, Any], stages: list[StageResult],
                  verdict_: str, regressions: list[str]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = {"run_id": run_id, "verdict": verdict_, "summary": summary,
           "regressions": regressions, "stages": [asdict(s) for s in stages]}
    (out_dir / "report.json").write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8")

    md = [f"# Eval {run_id} - {summary['case']} - **{verdict_}**", "",
          f"Pass rate {summary['stage_pass_rate']:.0%} | runtime {summary['total_runtime_ms']} ms | "
          f"critical {summary['critical_findings']} | warnings {summary['warnings']}", "",
          "| Stage | Status | ms | Key KPIs |", "|---|---|---|---|"]
    for s in stages:
        kp = ", ".join(f"{k}={v}" for k, v in list(s.kpis.items())[:6])
        md.append(f"| {s.name} | {s.status} | {s.duration_ms} | {kp or s.detail} |")
    if regressions:
        md += ["", "## Regressions vs baseline", *[f"- {r}" for r in regressions]]
    fs = [(s.name, f) for s in stages for f in s.findings]
    if fs:
        md += ["", "## Findings"]
        md += [f"- [{f.severity}] {n}/{f.code}: {f.message}" + (f" ({f.artifact})" if f.artifact else "")
               for n, f in fs]
    (out_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    with (out_dir.parent / "history.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"run_id": run_id, "verdict": verdict_, **summary}) + "\n")
