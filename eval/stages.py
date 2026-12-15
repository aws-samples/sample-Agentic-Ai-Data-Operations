"""Eval stages. Each stage takes a Case plus a StageResult and records KPIs/findings.

Offline stages (no AWS, no LLM): contracts, codegen, determinism, drift, static,
sample_data, deploy_plan. The agent_flow stage grades artifacts that the
sub-agents produced inside a real workload directory.
"""
from __future__ import annotations

import ast
import copy
import csv
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from eval.kpis import StageResult
from shared.codegen.drift_validator import parse_artifact_header, verify_workload
from shared.codegen.renderer import render
from shared.codegen.spec_loader import compute_spec_hash, load_spec

ROOT = Path(__file__).resolve().parent.parent
RUN_STARTED_AT = "2026-01-01T00:00:00Z"  # fixed so renders are reproducible
TEMPLATE_VERSION = "1.0.0"

# (spec type, template_id, output path). Output names match the script_path values
# the DAG specs reference, so deploy_plan can resolve them.
ARTIFACTS = [
    ("bronze", "bronze_ingestion", "scripts/extract/ingest.py"),
    ("silver", "silver_transform", "scripts/transform/bronze_to_silver.py"),
    ("gold", "gold_aggregate", "scripts/transform/silver_to_gold.py"),
    ("quality", "quality_check", "scripts/quality/quality_check.py"),
    ("dag", "airflow_dag", "dags/{dag_id}_dag.py"),
    ("dag", "glue_job_config", "scripts/glue_job_config.yaml"),
    ("ddl", "iceberg_ddl", "sql/silver/silver_ddl.sql"),
]
OPTIONAL_ARTIFACTS: list[tuple[str, str, str]] = []  # nothing optional now: iceberg_ddl has a ddl contract
# drift_validator looks for these file names inside <workload>/config/
CONFIG_NAMES = {"bronze": "bronze.yaml", "silver": "silver.yaml", "gold": "gold.yaml",
                "quality": "quality_rules.yaml", "dag": "schedule.yaml", "ddl": "silver_ddl.yaml"}
SUPPORTED_MASKING = {"hash", "redact", "mask_partial"}  # tokenize/encrypt are accepted by the schema but rendered as nothing
STRUCTURED_LOGGER_REQUIRED = ("scripts/extract/ingest.py", "scripts/transform/bronze_to_silver.py",
                              "scripts/transform/silver_to_gold.py", "scripts/quality/quality_check.py")
SECRET_PATTERNS = {
    "aws_access_key": re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"),
    "aws_secret_assign": re.compile(r"(?i)aws_secret_access_key\s*[=:]\s*['\"][^'\"]{20,}"),
    "account_id_in_arn": re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:\d{12}:"),
    "private_key": re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----"),
}


@dataclass
class Case:
    name: str
    case_dir: Path
    config_dir: Path
    specs: dict[str, str]
    sample_csv: Path | None
    sample: dict[str, Any]
    work_dir: Path
    loaded: dict[str, tuple[dict, str]] = field(default_factory=dict)  # spec type -> (spec, hash)

    @property
    def workload_dir(self) -> Path:
        return self.work_dir / "workload"


def load_case(name: str, work_dir: Path) -> Case:
    case_dir = ROOT / "eval" / "cases" / name
    meta = yaml.safe_load((case_dir / "case.yaml").read_text(encoding="utf-8"))
    sample = meta.get("sample_data")
    return Case(name=meta["name"], case_dir=case_dir,
                config_dir=(case_dir / meta["config_dir"]).resolve(),
                specs=meta["specs"], sample_csv=(case_dir / sample) if sample else None,
                sample=meta.get("sample", {}), work_dir=work_dir)


def available_cases() -> list[str]:
    return sorted(p.parent.name for p in (ROOT / "eval" / "cases").glob("*/case.yaml"))


def _out_path(base: Path, tpl: str, case: Case) -> Path:
    spec = case.loaded["dag"][0]
    return base / tpl.format(dag_id=spec.get("dag_id", case.name))


def _render_all(case: Case, base: Path, res: StageResult | None = None) -> dict[str, str]:
    """Render every artifact into base. Returns {relative path: artifact_hash}."""
    hashes: dict[str, str] = {}
    for spec_type, template_id, tpl in ARTIFACTS:
        spec, spec_hash = case.loaded[spec_type]
        out = _out_path(base, tpl, case)
        _, ahash = render(spec, spec_hash, template_id, TEMPLATE_VERSION, out, RUN_STARTED_AT)
        hashes[str(out.relative_to(base))] = ahash
    return hashes


# ---------------------------------------------------------------- stages
def stage_contracts(case: Case, res: StageResult) -> None:
    valid = 0
    for spec_type, fname in case.specs.items():
        try:
            case.loaded[spec_type] = load_spec(case.config_dir / fname, spec_type)
            valid += 1
        except Exception as exc:  # noqa: BLE001
            res.fail("spec_invalid", f"{type(exc).__name__}: {exc}", fname)
    res.kpis.update(specs_total=len(case.specs), specs_valid=valid,
                    spec_validity_rate=round(valid / len(case.specs), 3))


def stage_codegen(case: Case, res: StageResult) -> None:
    import time
    if len(case.loaded) != len(case.specs):
        res.fail("no_specs", "contracts stage did not load every spec; cannot render")
        return
    base = case.workload_dir
    shutil.rmtree(base, ignore_errors=True)
    ok, per_ms, loc = 0, {}, 0
    for spec_type, template_id, tpl in ARTIFACTS:
        spec, spec_hash = case.loaded[spec_type]
        out = _out_path(base, tpl, case)
        t0 = time.perf_counter()
        try:
            data, _ = render(spec, spec_hash, template_id, TEMPLATE_VERSION, out, RUN_STARTED_AT)
            ok += 1
            loc += data.decode("utf-8").count("\n")
        except Exception as exc:  # noqa: BLE001
            res.fail("render_failed", f"{template_id}: {type(exc).__name__}: {exc}", tpl)
        per_ms[template_id] = round((time.perf_counter() - t0) * 1000, 1)
    for spec_type, template_id, tpl in OPTIONAL_ARTIFACTS:
        spec, spec_hash = case.loaded[spec_type]
        try:
            render(spec, spec_hash, template_id, TEMPLATE_VERSION, _out_path(base, tpl, case), RUN_STARTED_AT)
        except Exception as exc:  # noqa: BLE001
            res.fail("template_unreachable", f"{template_id}: {type(exc).__name__}: {exc}", tpl, severity="warning")
    # drift_validator and the DAG expect specs in <workload>/config/
    (base / "config").mkdir(parents=True, exist_ok=True)
    for spec_type, fname in case.specs.items():
        shutil.copy(case.config_dir / fname, base / "config" / CONFIG_NAMES[spec_type])
    res.kpis.update(artifacts_expected=len(ARTIFACTS), artifacts_rendered=ok,
                    render_success_rate=round(ok / len(ARTIFACTS), 3),
                    generated_loc=loc, render_ms=per_ms)


def stage_determinism(case: Case, res: StageResult) -> None:
    a, b = case.work_dir / "replay_a", case.work_dir / "replay_b"
    h1, h2 = _render_all(case, a), _render_all(case, b)
    identical = sum(1 for k in h1 if h1[k] == h2.get(k))
    for k in h1:
        if h1[k] != h2.get(k):
            res.fail("non_deterministic", "same spec rendered to different bytes", k)
    # sensitivity control: changing the spec must change the artifact hash
    silver, _ = case.loaded["silver"]
    mutated = copy.deepcopy(silver)
    mutated["quality_threshold"] = round(float(silver["quality_threshold"]) + 0.01, 2)
    _, h_orig = render(silver, compute_spec_hash(silver), "silver_transform", TEMPLATE_VERSION,
                       case.work_dir / "s0.py", RUN_STARTED_AT)
    _, h_mut = render(mutated, compute_spec_hash(mutated), "silver_transform", TEMPLATE_VERSION,
                      case.work_dir / "s1.py", RUN_STARTED_AT)
    if h_orig == h_mut:
        res.fail("spec_change_ignored", "mutating quality_threshold did not change the silver artifact")
    res.kpis.update(artifacts_compared=len(h1), byte_identical=identical,
                    determinism_rate=round(identical / len(h1), 3) if h1 else 0.0,
                    spec_sensitivity=h_orig != h_mut)


def stage_drift(case: Case, res: StageResult) -> None:
    report = verify_workload(case.workload_dir)
    checked = len(report.reports)
    drifted = [r for r in report.reports if not r.ok]
    for r in drifted:
        res.fail("drift", r.reason or "artifact differs from re-render", str(r.artifact_path))
    if checked == 0:
        res.fail("no_artifacts_checked", "drift validator found no generated artifacts")
    # negative control: a tampered artifact MUST be detected
    target = next((p for p in sorted((case.workload_dir / "scripts").rglob("*.py"))), None)
    detected = None
    if target:
        original = target.read_text(encoding="utf-8")
        target.write_text(original + "\n# tampered by eval\n", encoding="utf-8")
        try:
            detected = any(not r.ok for r in verify_workload(case.workload_dir).reports)
        finally:
            target.write_text(original, encoding="utf-8")
        if not detected:
            res.fail("drift_blind", "tampered artifact was NOT flagged by the drift validator", str(target.name))
    res.kpis.update(artifacts_checked=checked, drifted=len(drifted), tamper_detected=detected)


def stage_static(case: Case, res: StageResult) -> None:
    base = case.workload_dir
    files = [p for p in base.rglob("*") if p.is_file() and "config" not in p.relative_to(base).parts[:1]]
    syntax_ok = headers_ok = secrets = 0
    for p in files:
        rel = str(p.relative_to(base))
        text = p.read_text(encoding="utf-8")
        try:
            if p.suffix == ".py":
                ast.parse(text)
            elif p.suffix in (".yaml", ".yml"):
                yaml.safe_load(text)
            elif p.suffix == ".sql" and not re.search(r"(?i)\b(create|select|insert|alter)\b", text):
                raise ValueError("SQL file has no statement")
            syntax_ok += 1
        except Exception as exc:  # noqa: BLE001
            res.fail("syntax_error", f"{type(exc).__name__}: {exc}", rel)
        if parse_artifact_header(text) is not None:
            headers_ok += 1
        else:
            res.fail("missing_header", "no 5-line codegen header", rel)
        for code, pat in SECRET_PATTERNS.items():
            if pat.search(text):
                secrets += 1
                res.fail("secret_in_artifact", code, rel)
    # StructuredLogger wiring (mandatory per CLAUDE.md)
    missing_logger = [f for f in STRUCTURED_LOGGER_REQUIRED
                      if (base / f).exists() and "StructuredLogger" not in (base / f).read_text(encoding="utf-8")]
    for f in missing_logger:
        res.fail("no_structured_logger", "ETL script does not use StructuredLogger", f)
    # PII masking must actually render. The schema allows tokenize/encrypt, templates ignore them.
    silver_spec, _ = case.loaded["silver"]
    silver_src = (base / "scripts/transform/bronze_to_silver.py").read_text(encoding="utf-8")
    cols = (silver_spec.get("pii_masking") or {}).get("columns", [])
    masked = 0
    for c in cols:
        if c["method"] not in SUPPORTED_MASKING:
            res.fail("masking_not_rendered",
                     f"{c['name']}: method '{c['method']}' is accepted by the schema but the template emits nothing "
                     "- the column would ship in cleartext", "bronze_to_silver.py")
        elif re.search(rf'withColumn\(\s*"{re.escape(c["name"])}"', silver_src):
            masked += 1
        else:
            res.fail("masking_missing", f"{c['name']} has method '{c['method']}' but no withColumn in output",
                     "bronze_to_silver.py")
    if cols and not (silver_spec.get("pii_masking") or {}).get("enabled"):
        res.fail("masking_disabled", "pii_masking.columns set but enabled=false", "silver.yaml")
    res.kpis.update(files_checked=len(files), syntax_valid_rate=round(syntax_ok / len(files), 3) if files else 0.0,
                    header_rate=round(headers_ok / len(files), 3) if files else 0.0, secret_findings=secrets,
                    structured_logger_coverage=round(1 - len(missing_logger) / len(STRUCTURED_LOGGER_REQUIRED), 3),
                    pii_columns_declared=len(cols), pii_masking_effective=masked,
                    pii_masking_coverage=round(masked / len(cols), 3) if cols else None)


def stage_sample_data(case: Case, res: StageResult) -> None:
    """Pure-Python reference model of Silver/Gold semantics over the sample CSV.

    It does not execute the generated PySpark (pyspark is not required). It gives the
    expected row counts and KPIs a deployed run must reproduce, and checks the spec
    is consistent with the data (PK/order/PII columns exist).
    """
    if not case.sample_csv:
        res.status, res.detail = "skip", "case has no sample data"
        return
    with case.sample_csv.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    header = set(rows[0].keys()) if rows else set()
    pk, order = case.sample["primary_key"], case.sample["order_by"]
    silver, _ = case.loaded["silver"]
    if list(silver["primary_key"]) != list(pk):
        res.fail("pk_mismatch", f"spec PK {silver['primary_key']} != sample PK {pk}")
    if silver.get("dedup_order_by") != order:
        res.fail("order_mismatch", f"spec dedup_order_by {silver.get('dedup_order_by')} != {order}")
    for col in [*pk, order, *case.sample.get("pii_columns", [])]:
        if col not in header:
            res.fail("column_missing", f"{col} not in sample header")
    spec_pii = {c["name"] for c in (silver.get("pii_masking") or {}).get("columns", [])}
    unmasked = set(case.sample.get("pii_columns", [])) - spec_pii
    for col in sorted(unmasked):
        res.fail("pii_not_masked", f"confirmed PII column '{col}' has no masking rule in silver spec")
    latest: dict[tuple, dict] = {}
    for r in rows:
        k = tuple(r[c] for c in pk)
        if k not in latest or r[order] >= latest[k][order]:
            latest[k] = r
    dup_keys = len(rows) - len(latest)
    null_cells = sum(1 for r in rows for v in r.values() if v == "")
    active = [r for r in latest.values() if r.get("subscription_status") == "ACTIVE"]
    got = {"rows_in": len(rows), "rows_after_dedup": len(latest), "duplicate_keys": dup_keys,
           "active_subscriptions": len(active),
           "total_mrr_usd_active": round(sum(float(r["mrr_amount"]) for r in active
                                             if r.get("billing_currency") == "USD"), 2)}
    for key, want in case.sample.get("expect", {}).items():
        if got.get(key) != want:
            res.fail("expectation_mismatch", f"{key}: expected {want}, reference model computed {got.get(key)}")
    res.kpis.update(**got, null_cell_rate=round(null_cells / (len(rows) * len(header)), 3) if rows else 0.0,
                    pii_columns_unmasked=len(unmasked))


def stage_deploy_plan(case: Case, res: StageResult) -> None:
    """Offline deploy readiness: DAG parses, task graph is acyclic and resolvable, Glue config is complete."""
    base = case.workload_dir
    dag_spec, _ = case.loaded["dag"]
    dag_file = _out_path(base, "dags/{dag_id}_dag.py", case)
    ast.parse(dag_file.read_text(encoding="utf-8"))
    tasks = {t["task_id"]: t for t in dag_spec["tasks"]}
    for t in tasks.values():
        for dep in t.get("depends_on", []):
            if dep not in tasks:
                res.fail("unknown_dependency", f"{t['task_id']} depends on missing {dep}")
    state: dict[str, int] = {}

    def visit(n: str) -> bool:
        if state.get(n) == 1:
            return False
        if state.get(n) == 2:
            return True
        state[n] = 1
        ok = all(visit(d) for d in tasks[n].get("depends_on", []) if d in tasks)
        state[n] = 2
        return ok
    if not all(visit(n) for n in tasks):
        res.fail("dag_cycle", "task dependency graph has a cycle")
    scripts = [t["script_path"] for t in tasks.values() if t.get("script_path")]
    unresolved = [s for s in scripts if not (base / s).exists()]
    for s in unresolved:
        res.fail("script_not_rendered", "DAG references a script the codegen did not produce", s)
    sched = dag_spec.get("schedule", {})
    if not sched.get("timezone"):
        res.fail("no_timezone", "dag_spec.schedule.timezone is required and must come from the human")
    glue = yaml.safe_load((base / "scripts/glue_job_config.yaml").read_text(encoding="utf-8"))
    jobs = glue.get("glue_jobs", [])
    glue_tasks = [t for t in tasks.values() if t["type"] in ("glue_job", "quality_check")]
    if len(jobs) != len(glue_tasks):
        res.fail("glue_config_incomplete", f"{len(jobs)} glue jobs configured for {len(glue_tasks)} tasks")
    res.kpis.update(dag_tasks=len(tasks), script_refs=len(scripts), script_refs_resolved=len(scripts) - len(unresolved),
                    glue_jobs=len(jobs), cron=sched.get("cron"), timezone=sched.get("timezone"))


# ------------------------------------------------------------- agent flow
EXPECTED_WORKLOAD_FILES = [
    "config/source.yaml", "config/transformations.yaml", "config/quality_rules.yaml", "config/schedule.yaml",
    "run/context.json", "run/decisions.jsonl",
]


def stage_skills_resolution(case: Case, res: StageResult) -> None:
    """Skills-by-stack: registry limits hold, vendored files match the lock, every scenario fixture resolves
    deterministically to vendored skills and builds size-capped briefs. Offline; no AWS, no LLM."""
    import subprocess
    import sys
    from shared.skills.stack_resolver import briefs, resolve
    chk = subprocess.run([sys.executable, "scripts/sync_skills.py", "--check"], cwd=ROOT, capture_output=True, text=True)
    if chk.returncode:
        res.fail("skills_drift", chk.stdout.strip()[:300])
        return
    n = 0
    for f in sorted((ROOT / "eval/scenarios").glob("*.yaml")):
        ha = (yaml.safe_load(f.read_text(encoding="utf-8")) or {}).get("human_answers") or {}
        a, b = resolve(ha, "csv"), resolve(ha, "csv")
        if a != b:
            res.fail("skills_nondeterministic", f.name)
        missing = [s["id"] for s in a["selected"] if s["active"] and not (ROOT / "skills/aws" / s["id"] / "SKILL.md").exists()]
        if missing:
            res.fail("skill_not_vendored", f"{f.name}: {missing}")
        if any(len(x) > 6000 * 4 + 2000 for x in briefs(a, ROOT).values()):
            res.fail("brief_too_large", f.name)
        n += 1
    res.kpis.update({"skill_fixtures": n})


def stage_agent_flow(workload: Path, events_file: Path | None, res: StageResult) -> None:
    """Grade what the sub-agents left behind in a real workload directory."""
    if not workload.is_dir():
        res.fail("workload_missing", f"{workload} does not exist")
        return
    present = [f for f in EXPECTED_WORKLOAD_FILES if (workload / f).exists()]
    for f in sorted(set(EXPECTED_WORKLOAD_FILES) - set(present)):
        res.fail("artifact_missing", "expected sub-agent output not found", f)
    gen = [p for d in ("scripts", "dags", "sql") for p in (workload / d).rglob("*") if p.is_file()] \
        if any((workload / d).exists() for d in ("scripts", "dags", "sql")) else []
    if not gen:
        res.fail("no_generated_artifacts", "no scripts/dags/sql generated")
    drift = verify_workload(workload)
    bad = [r for r in drift.reports if not r.ok]
    for r in bad:
        res.fail("drift", r.reason or "differs from re-render", str(r.artifact_path))
    no_header = [p for p in gen if p.suffix in (".py", ".sql", ".yaml") and parse_artifact_header(p.read_text("utf-8")) is None]
    for p in no_header:
        res.fail("free_form_code", "generated file lacks the renderer header (hand-written?)", str(p.relative_to(workload)))
    decisions, agents = 0, set()
    dfile = workload / "run/decisions.jsonl"
    if dfile.exists():
        for line in dfile.read_text("utf-8").splitlines():
            if line.strip():
                try:
                    d = json.loads(line)
                    decisions += 1
                    agents.add(d.get("agent") or d.get("agent_name") or "?")
                except json.JSONDecodeError:
                    res.fail("bad_decision_line", "decisions.jsonl line is not JSON")
    if not (workload / "logs").is_dir():
        res.fail("no_logs_dir", "workload is missing the mandatory logs/ directory", severity="warning")
    timings = _agent_timings(events_file) if events_file and events_file.exists() else {}
    for agent, t in timings.items():
        if t["status"] not in ("success", "ok"):
            res.fail("agent_not_successful", f"{agent} finished with status {t['status']}")
        if t["duration_s"] is None:
            res.fail("agent_unfinished", f"{agent} started but never recorded an end event")
    res.kpis.update(expected_files=len(EXPECTED_WORKLOAD_FILES), expected_files_present=len(present),
                    generated_artifacts=len(gen), drifted=len(bad), without_header=len(no_header),
                    decisions_logged=decisions, agents_with_decisions=len(agents),
                    agent_runtime_s={a: t["duration_s"] for a, t in timings.items()},
                    agent_flow_total_s=round(sum(t["duration_s"] or 0 for t in timings.values()), 1) if timings else None)


def _agent_timings(events_file: Path) -> dict[str, dict]:
    from datetime import datetime
    starts: dict[str, str] = {}
    out: dict[str, dict] = {}
    for line in events_file.read_text("utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        if e["event"] == "start":
            starts[e["agent"]] = e["ts"]
            out[e["agent"]] = {"duration_s": None, "status": "running"}
        elif e["event"] == "end" and e["agent"] in starts:
            dur = (datetime.fromisoformat(e["ts"]) - datetime.fromisoformat(starts[e["agent"]])).total_seconds()
            out[e["agent"]] = {"duration_s": round(dur, 1), "status": e.get("status", "success")}
    return out
