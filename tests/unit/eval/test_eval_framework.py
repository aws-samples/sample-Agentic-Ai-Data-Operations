"""Tests for the eval harness itself: it must pass on good input AND fail on bad input."""
import json
from pathlib import Path

import pytest

from eval import deploy, kpis, run_eval, stages


def _prepared(tmp_path, name="subscription_billing", through="codegen"):
    case = stages.load_case(name, tmp_path)
    res = kpis.run_stage("contracts", lambda r: stages.stage_contracts(case, r))
    assert res.status == "pass", res.findings
    if through == "codegen":
        res = kpis.run_stage("codegen", lambda r: stages.stage_codegen(case, r))
        assert res.status == "pass", res.findings
    return case


@pytest.mark.parametrize("name", stages.available_cases())
def test_offline_suite_is_ready(name):
    args = run_eval.argparse.Namespace(deploy="none", keep=False)
    v, summary, out = run_eval.run_case(name, args, "t")
    assert v == "READY", [(s.name, s.findings) for s in out if s.findings]
    assert summary["stage_pass_rate"] == 1.0


def test_unrendered_masking_method_fails_static(tmp_path):
    case = _prepared(tmp_path)
    case.loaded["silver"][0]["pii_masking"]["columns"][0]["method"] = "encrypt"
    res = kpis.run_stage("static", lambda r: stages.stage_static(case, r))
    assert res.status == "fail"
    assert any(f.code == "masking_not_rendered" for f in res.findings)
    assert res.kpis["pii_masking_coverage"] < 1.0


def test_unmasked_pii_column_fails_sample_data(tmp_path):
    case = _prepared(tmp_path)
    cols = case.loaded["silver"][0]["pii_masking"]["columns"]
    case.loaded["silver"][0]["pii_masking"]["columns"] = [c for c in cols if c["name"] != "card_last4"]
    res = kpis.run_stage("sample_data", lambda r: stages.stage_sample_data(case, r))
    assert res.status == "fail" and any(f.code == "pii_not_masked" for f in res.findings)


def test_wrong_expectation_fails_sample_data(tmp_path):
    case = _prepared(tmp_path)
    case.sample["expect"]["rows_after_dedup"] = 10
    res = kpis.run_stage("sample_data", lambda r: stages.stage_sample_data(case, r))
    assert any(f.code == "expectation_mismatch" for f in res.findings)


def test_drift_stage_detects_tampering_and_restores(tmp_path):
    case = _prepared(tmp_path)
    res = kpis.run_stage("drift", lambda r: stages.stage_drift(case, r))
    assert res.status == "pass" and res.kpis["tamper_detected"] is True
    assert "tampered" not in (case.workload_dir / "scripts/transform/bronze_to_silver.py").read_text()


def test_deploy_plan_flags_unresolved_script(tmp_path):
    case = _prepared(tmp_path)
    (case.workload_dir / "scripts/transform/silver_to_gold.py").unlink()
    res = kpis.run_stage("deploy_plan", lambda r: stages.stage_deploy_plan(case, r))
    assert any(f.code == "script_not_rendered" for f in res.findings)


def test_verdict_and_baseline_regression():
    ok = kpis.StageResult("codegen")
    bad = kpis.StageResult("drift"); bad.fail("drift", "x")
    assert kpis.verdict([ok]) == "READY" and kpis.verdict([ok, bad]) == "NOT_READY"
    assert kpis.verdict([kpis.skipped("deploy_live", "off"), ok]) == "READY"
    s = {"stage_pass_rate": 0.8, "stage_runtime_ms": {"codegen": 2000.0, "drift": 10.0}}
    regs = kpis.compare_to_baseline(s, {"stage_pass_rate": 1.0, "stage_runtime_ms": {"codegen": 500.0, "drift": 1.0}})
    assert len(regs) == 2  # pass-rate drop + codegen slowdown; drift delta is under the noise floor


# ------------------------------------------------------------ live deploy (fake AWS)
class FakeS3:
    def __init__(self): self.objects, self.deleted = {}, []
    def put_object(self, Bucket, Key, Body, **kw): self.objects[Key] = kw.get("ServerSideEncryption")
    def head_object(self, Bucket, Key): return {"ServerSideEncryption": self.objects[Key]}
    def delete_object(self, Bucket, Key): self.deleted.append(Key); self.objects.pop(Key, None)


class FakeGlue:
    def __init__(self, fail_create=False): self.jobs, self.fail_create = {}, fail_create
    def create_job(self, Name, **kw):
        if self.fail_create: raise RuntimeError("AccessDenied")
        self.jobs[Name] = kw
    def get_job(self, JobName): return {"Job": {"Command": self.jobs[JobName]["Command"]}}
    def delete_job(self, JobName): self.jobs.pop(JobName)


CFG = {"EVAL_S3_BUCKET": "sandbox-bucket", "EVAL_GLUE_ROLE_ARN": "arn:aws:iam::111122223333:role/sandbox",
       "EVAL_AWS_REGION": "us-east-1", "EVAL_KMS_KEY_ID": ""}


def test_live_deploy_creates_verifies_and_cleans_up_only_its_own(tmp_path):
    case = _prepared(tmp_path)
    s3, glue = FakeS3(), FakeGlue()
    s3.objects["someone/elses/key"] = "AES256"
    res = kpis.StageResult("deploy_live")
    deploy.deploy_live(case.workload_dir, "subscription_billing", "r1", res, cfg=CFG,
                       client_factory=lambda svc: s3 if svc == "s3" else glue)
    assert res.status == "pass", res.findings
    assert res.kpis["job_verified"] and res.kpis["script_encrypted"]
    assert not glue.jobs and "someone/elses/key" in s3.objects
    assert all(k.startswith("adop-eval/r1/") for k in s3.deleted)


def test_live_deploy_cleans_up_after_failure(tmp_path):
    case = _prepared(tmp_path)
    s3, glue = FakeS3(), FakeGlue(fail_create=True)
    res = kpis.StageResult("deploy_live")
    deploy.deploy_live(case.workload_dir, "subscription_billing", "r2", res, cfg=CFG,
                       client_factory=lambda svc: s3 if svc == "s3" else glue)
    assert res.status == "fail" and any(f.code == "deploy_failed" for f in res.findings)
    assert not s3.objects  # uploaded scripts were removed


@pytest.mark.parametrize("env", [
    {"EVAL_S3_BUCKET": "my-prod-bucket", "EVAL_GLUE_ROLE_ARN": "r", "EVAL_AWS_REGION": "us-east-1"},
    {"EVAL_S3_BUCKET": "b", "EVAL_GLUE_ROLE_ARN": "arn:aws:iam::1:role/prod-glue", "EVAL_AWS_REGION": "us-east-1"},
    {"EVAL_S3_BUCKET": "b"},
])
def test_live_config_rejects_prod_and_missing(env):
    with pytest.raises(RuntimeError):
        deploy.read_config(env)


def test_cli_refuses_live_without_yes(capsys):
    assert run_eval.main(["--deploy", "live"]) == 2


def test_agent_flow_scoring(tmp_path, monkeypatch):
    monkeypatch.setattr(run_eval, "RESULTS", tmp_path)
    ev = tmp_path / "ev.jsonl"
    ev.write_text("\n".join(json.dumps(e) for e in [
        {"ts": "2026-01-01T00:00:00+00:00", "agent": "metadata-agent", "event": "start"},
        {"ts": "2026-01-01T00:00:42+00:00", "agent": "metadata-agent", "event": "end", "status": "success"},
        {"ts": "2026-01-01T00:00:50+00:00", "agent": "dag-agent", "event": "start"}]))
    assert stages._agent_timings(ev)["metadata-agent"] == {"duration_s": 42.0, "status": "success"}
    rc = run_eval.main(["--score-workload", str(tmp_path / "nope"), "--run-id", "x"])
    assert rc == 1
    res = kpis.run_stage("agent_flow", lambda r: stages.stage_agent_flow(tmp_path / "empty", ev, r))
    assert res.status == "fail"
    (tmp_path / "empty").mkdir()
    res = kpis.run_stage("agent_flow", lambda r: stages.stage_agent_flow(tmp_path / "empty", ev, r))
    codes = {f.code for f in res.findings}
    assert {"artifact_missing", "no_generated_artifacts", "agent_unfinished"} <= codes


# ------------------------------------------------------------ scenario runner (fake claude)
from eval import scenarios  # noqa: E402


def _stream(tool_error_text=None, result_subtype="success", result_text="EVAL_DONE: ok", spawn=("metadata-agent",)):
    ev = [{"type": "system", "subtype": "init", "_t": 0.1}]
    for i, a in enumerate(spawn):
        ev.append({"type": "assistant", "_t": 1.0 + i, "message": {"content": [
            {"type": "tool_use", "id": f"a{i}", "name": "Agent", "input": {"subagent_type": a}}]}})
        ev.append({"type": "user", "_t": 5.0 + i, "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"a{i}", "content": "done"}]}})
    if tool_error_text:
        ev.append({"type": "assistant", "_t": 9, "message": {"content": [
            {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "workloads/x/scripts/a.py"}}]}})
        ev.append({"type": "user", "_t": 9.5, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "w1", "is_error": True, "content": tool_error_text}]}})
    ev.append({"type": "result", "subtype": result_subtype, "_t": 20, "duration_ms": 19000, "num_turns": 7,
               "total_cost_usd": 1.23, "usage": {"input_tokens": 100, "output_tokens": 50},
               "result": result_text, "permission_denials": []})
    return ev


def test_scenario_failure_is_localised_with_recommendations(tmp_path):
    runner = lambda cmd, cwd, t: (_stream("BLOCKED by enforce_template_codegen: use the renderer",  # noqa: E731
                                           result_subtype="error_max_turns", result_text="stopped"), "", False)
    rep = scenarios.run_scenario("subscription_billing_e2e", tmp_path, runner=runner, run_id="abcdef12", clean=True)
    assert not rep["ok"] and rep["failed_step"] == "metadata"  # spawned but wrote nothing
    codes = {r["code"] for r in rep["recommendations"]}
    assert {"codegen_hook", "max_turns", "step_metadata"} <= codes
    a0 = rep["kpis"]["agents"][0]
    assert (a0["agent"], a0["duration_s"], a0["error"]) == ("metadata-agent", 4.0, False) and a0["end"] > a0["start"]
    assert (tmp_path / "scenario_subscription_billing_e2e" / "report.md").exists()
    assert not list((scenarios.ROOT / "workloads").glob("eval_*_abcdef12"))  # cleaned up


def test_scenario_no_output_reports_stderr(tmp_path):
    rep = scenarios.run_scenario("subscription_billing_e2e", tmp_path, runner=lambda c, w, t: ([], "Not logged in", True),
                                 run_id="deadbe01", clean=True)
    assert rep["recommendations"][0]["code"] == "no_output" and "Not logged in" in rep["recommendations"][0]["recommendation"]
    assert any(r["code"] == "timeout" for r in rep["recommendations"])


def test_seeded_context_validates_against_contract(tmp_path):
    from shared.codegen.spec_loader import load_spec
    sc = scenarios.load_scenario("subscription_billing_e2e")
    wl, base = scenarios.seed_workload(sc, "seedtest1")
    try:
        spec, _ = load_spec(base / "run" / "context.json", "run_context")
        assert spec["human_answers"]["schedule_timezone"] == "America/Los_Angeles"
    finally:
        import shutil
        shutil.rmtree(base, ignore_errors=True)


def test_command_keeps_hooks_on_and_blocks_aws():
    sc = scenarios.load_scenario("subscription_billing_e2e")
    cmd = scenarios.build_command(sc, "eval_x", "eval/cases/subscription_billing/sample.csv")
    assert "--bare" not in cmd and "bypassPermissions" not in cmd
    assert not any(t.startswith(("mcp__", "Bash(aws")) for t in cmd)


def test_extract_session_tolerates_odd_events():
    ev = [{"type": "system", "message": "retrying", "_t": 0}, {"type": "assistant", "message": {"content": "text"}, "_t": 1},
          {"type": "assistant", "message": {"content": ["str", {"type": "tool_use", "id": "x", "name": "Bash", "input": {}}]}, "_t": 2}]
    assert scenarios.extract_session(ev)["tool_calls"] == 1


# ---- conformance + agent-contract regressions (found by the mfg_supplier_inventory_e2e run) ----
from eval import conformance  # noqa: E402


@pytest.mark.parametrize("sentence,want", [
    ("Leave all nulls as-is. No rows dropped, no fill values, no quarantine.", "allow"),
    ("quarantine rows with null critical columns: order_id", "quarantine"),
    ("drop rows missing member_id", "drop_row"),
    ("fill nulls with defaults", "fill_default"),
    ("it depends", None),
])
def test_map_nulls_handles_negation(sentence, want):
    assert conformance.map_nulls(sentence) == want


def test_conformance_accepts_quality_rules_and_flags_wrong_schedule(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/quality_rules.yaml").write_text(
        "quality_gates: {bronze_to_silver: {overall_score: 0.8}, silver_to_gold: {overall_score: 0.95}}\n")
    (tmp_path / "config/dag_spec.yaml").write_text("schedule: {cron: '0 5 * * *', timezone: UTC}\n")
    ans = {"quality_thresholds": {"silver": 0.8, "gold": 0.95}, "schedule": "0 5 * * *", "schedule_timezone": "America/Detroit"}
    got = {n: ok for n, ok, _ in conformance.check_answers(tmp_path, ans)}
    assert got == {"threshold_silver": True, "threshold_gold": True, "schedule": True, "schedule_timezone": False}


def test_every_agent_names_the_file_downstream_consumers_read():
    root = Path(__file__).resolve().parents[3]
    for agent, rel in (("dag-agent", "config/schedule.yaml"), ("quality-agent", "config/quality_rules.yaml"),
                       ("metadata-agent", "config/source.yaml"), ("transformation-agent", "config/transformations.yaml")):
        assert rel in (root / ".claude/agents" / f"{agent}.md").read_text(), f"{agent} does not name {rel}"


def test_phase_tracker_is_ascii_width_70_and_marks_current():
    from shared.utils.ascii_display import PHASES, phase_tracker
    for n, _, _ in PHASES:
        out = phase_tracker(n, workload="demo")
        assert out.isascii() and all(len(line) == 70 for line in out.splitlines())
        assert out.count("[>]") == 1 and out.count("[x]") == n
    with pytest.raises(ValueError):
        phase_tracker(9)


def test_title_banner_is_ascii_width_70():
    from shared.utils.ascii_display import title_banner
    out = title_banner()
    assert out.isascii() and all(len(line) == 70 for line in out.splitlines())


def test_ddl_contract_accepts_lineage_columns_and_rejects_bad_names():
    from shared.codegen.spec_loader import validate_spec
    ok = {"dataset_name": "d", "iceberg_database": "staging_db", "tables": [
        {"name": "t", "zone": "silver", "columns": [{"name": "_adop_source_run_id", "type": "STRING"}]}]}
    assert validate_spec(ok, "ddl") == []
    bad = {"dataset_name": "d", "iceberg_database": "Bad-DB", "tables": []}
    assert validate_spec(bad, "ddl")


def test_offline_suite_renders_iceberg_ddl_without_warnings():
    args = run_eval.argparse.Namespace(deploy="none", keep=False)
    _, summary, out = run_eval.run_case("subscription_billing", args, "t")
    assert summary["warnings"] == 0 and summary["critical_findings"] == 0


def test_scenario_run_writes_trace_and_summary(tmp_path):
    from eval import tracing
    (tmp_path / "run").mkdir()
    (tmp_path / "run/decisions.jsonl").write_text(json.dumps({"agent": "metadata-agent", "decision": "d"}) + "\n")
    rep = {"scenario": "s", "ok": True, "failed_step": None,
           "steps": [{"step": "seeded", "ok": True, "evidence": "x"}],
           "conformance": [{"check": "primary_key", "ok": True, "evidence": "e"}],
           "kpis": {"cost_usd": 1.0, "turns": 3, "wall_s": 9.0, "tool_errors": 0}}
    sess = {"agents": [{"agent": "metadata-agent", "duration_s": 2.0, "start": 1.0, "end": 3.0, "error": False}]}
    out = tracing.write_trace(tmp_path, "wl", "run-wl", rep, sess)
    events = [json.loads(line) for line in out.read_text().splitlines()]
    kinds = [e["event_type"] for e in events]
    assert kinds[0] == "run_start" and kinds[-1] == "run_end" and "agent_end" in kinds and "decision_made" in kinds
    assert (tmp_path / "logs/run_summary.txt").read_text().isascii()


# ---- live run (fake AWS clients; no network) ----
from eval import live  # noqa: E402


class _Missing(Exception):
    pass


_Missing.__name__ = "EntityNotFoundException"


class _FakeAWS:
    """Records calls; behaves like a sandbox where every job succeeds and Athena counts come from `counts`."""
    def __init__(self, counts, fail_job=None, existing=()):
        self.calls, self.counts, self.fail_job, self.existing, self.tables = [], counts, fail_job, set(existing), set()
        self.queries = {}

    def put_object(self, **k): self.calls.append(("put", k["Key"]))
    def delete_object(self, **k): self.calls.append(("del", k["Key"]))
    def list_objects_v2(self, **k): return {"Contents": [{"Key": c[1]} for c in self.calls if c[0] == "put"]}
    def get_bucket_encryption(self, **k): return {"ServerSideEncryptionConfiguration": {"Rules": [{}]}}
    def get_table(self, DatabaseName, Name):
        if (DatabaseName, Name) in self.existing or (DatabaseName, Name) in self.tables:
            return {}
        raise _Missing()
    def delete_table(self, DatabaseName, Name): self.calls.append(("droptable", f"{DatabaseName}.{Name}"))
    def create_job(self, **k):
        self.calls.append(("create_job", k["Name"]))
        for t in ("landing_db.t_b", "staging_db.t_s", "publish_db.t_g"):
            self.tables.add(tuple(t.split(".")))
    def delete_job(self, JobName): self.calls.append(("delete_job", JobName))
    def start_job_run(self, JobName): return {"JobRunId": JobName}
    def get_job_run(self, JobName, RunId):
        bad = self.fail_job and self.fail_job in JobName
        return {"JobRun": {"JobRunState": "FAILED" if bad else "SUCCEEDED", "ErrorMessage": "boom" if bad else ""}}
    def start_query_execution(self, QueryString, **k):
        self.queries[len(self.queries)] = QueryString
        return {"QueryExecutionId": str(len(self.queries) - 1)}
    def get_query_execution(self, QueryExecutionId): return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    def get_query_results(self, QueryExecutionId):
        q = self.queries[int(QueryExecutionId)]
        n = next(v for t, v in self.counts.items() if t in q)
        return {"ResultSet": {"Rows": [{}, {"Data": [{"VarCharValue": str(n)}]}]}}
    def get_paginator(self, name):
        class P:
            def paginate(self, **k): return [{"EvaluationResults": []}]
        return P()


def _workload(tmp_path):
    for rel, body in {
        "scripts/extract/b.py": 'getResolvedOptions(sys.argv, ["JOB_NAME", "ADOP_RUN_ID", "DATA_LAKE_BUCKET", "SOURCE_S3_URI"])\ntable_name = "glue_catalog.landing_db.t_b"\n',
        "scripts/transform/bronze_to_silver.py": 'getResolvedOptions(sys.argv, ["JOB_NAME", "ADOP_RUN_ID"])\ntable_name = "glue_catalog.staging_db.t_s"\n',
        "scripts/transform/silver_to_gold.py": 'getResolvedOptions(sys.argv, ["JOB_NAME", "ADOP_RUN_ID"])\ntable_name = "glue_catalog.publish_db.t_g"\n',
        "scripts/quality/quality_check.py": 'getResolvedOptions(sys.argv, ["JOB_NAME", "ADOP_RUN_ID", "TABLE_NAME", "ZONE"])\n',
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(body)
    csv_ = tmp_path / "s.csv"
    csv_.write_text("id,v\n1,a\n1,b\n2,c\n")
    return csv_


CFG = {"EVAL_S3_BUCKET": "sbx-bucket", "EVAL_GLUE_ROLE_ARN": "arn:aws:iam::111111111111:role/sbx-glue",
       "EVAL_AWS_REGION": "us-east-1", "EVAL_KMS_KEY_ID": ""}


def test_live_run_runs_all_jobs_verifies_counts_and_cleans_up(tmp_path):
    csv_ = _workload(tmp_path)
    aws = _FakeAWS({"t_b": 3, "t_s": 2, "t_g": 1})
    res = kpis.StageResult(name="live")
    live.live_run(tmp_path, "r1", res, sample_csv=csv_, expect_silver_rows=live.expected_silver_rows(csv_, ["id"], "keep_latest"),
                  cfg=CFG, client_factory=lambda s: aws, poll_s=0)
    assert res.status == "pass", res.findings
    assert res.kpis["silver_rows_expected"] == 2 == res.kpis["silver_rows_actual"]
    assert set(res.kpis["job_states"]) == {"bronze", "silver", "quality_silver", "gold", "quality_gold"}
    kinds = [c[0] for c in aws.calls]
    assert kinds.count("delete_job") == 5 and kinds.count("droptable") == 3 and "del" in kinds


def test_live_run_reports_failed_job_and_still_cleans_up(tmp_path):
    csv_ = _workload(tmp_path)
    aws = _FakeAWS({"t_b": 3, "t_s": 2, "t_g": 1}, fail_job="silver")
    res = kpis.StageResult(name="live")
    live.live_run(tmp_path, "r2", res, sample_csv=csv_, cfg=CFG, client_factory=lambda s: aws, poll_s=0)
    assert res.status == "fail" and any(f.code == "job_failed" for f in res.findings)
    assert [c for c in aws.calls if c[0] == "delete_job"], "jobs must be removed after a failure"


def test_live_run_refuses_to_touch_a_preexisting_table(tmp_path):
    csv_ = _workload(tmp_path)
    aws = _FakeAWS({"t_b": 1}, existing={("landing_db", "t_b")})
    res = kpis.StageResult(name="live")
    live.live_run(tmp_path, "r3", res, sample_csv=csv_, cfg=CFG, client_factory=lambda s: aws, poll_s=0)
    assert any(f.code == "table_preexists" for f in res.findings)
    assert not [c for c in aws.calls if c[0] in ("create_job", "droptable")]


def test_live_run_flags_silver_row_mismatch(tmp_path):
    csv_ = _workload(tmp_path)
    aws = _FakeAWS({"t_b": 3, "t_s": 3, "t_g": 1})
    res = kpis.StageResult(name="live")
    live.live_run(tmp_path, "r4", res, sample_csv=csv_, expect_silver_rows=2, cfg=CFG, client_factory=lambda s: aws, poll_s=0)
    assert any(f.code == "silver_row_mismatch" for f in res.findings)


def test_sox_checks_flag_missing_controls_and_pass_complete_ones(tmp_path):
    (tmp_path / "scripts/extract").mkdir(parents=True); (tmp_path / "config").mkdir()
    (tmp_path / "scripts/extract/b.py").write_text("# spec_hash: x\nStructuredLogger\ndf.writeTo(t).overwritePartitions()\n")
    (tmp_path / "config/quality_rules.yaml").write_text("quality_gates: {a: {action_on_failure: block}}\n# SOX retention_days 2555\n")
    (tmp_path / "config/schedule.yaml").write_text("schedule: {cron: '0 2 * * *', timezone: UTC}\nfailure_handling: {on_failure_callback: x}\n")
    got = {n: ok for n, ok, _ in conformance.check_answers(tmp_path, {"compliance": ["SOX"], "retention": "7 years (2555 days)"})}
    assert got["sox_audit_logging"] and got["sox_change_control_headers"] and got["sox_gates_block"]
    assert got["sox_failure_alerting"] and got["sox_retention_7y"] and got["retention_recorded"]
    assert got["sox_bronze_immutable"] is False  # overwritePartitions in a Bronze script


def test_retention_parsing():
    assert conformance.retention_days("365 days") == 365
    assert conformance.retention_days("7 years (2555 days)") == 2555
    assert conformance.retention_days("7 years") == 2555
    assert conformance.retention_days("keep it") is None


def test_shared_closure_includes_parent_packages_and_runs_without_repo(tmp_path):
    import subprocess, sys, zipfile
    from shared.utils import glue_packaging as gp
    script = tmp_path / "s.py"
    script.write_text("from shared.utils.structured_logger import StructuredLogger\n")
    names = {str(f.relative_to(gp.ROOT)) for f in gp.closure([script])}
    assert {"shared/__init__.py", "shared/utils/__init__.py", "shared/utils/structured_logger.py"} <= names
    z = tmp_path / "shared.zip"
    z.write_bytes(gp.build_zip([script]))
    assert "shared/utils/structured_logger.py" in zipfile.ZipFile(z).namelist()
    # the regression: importing from the zip alone (no repo on sys.path) must work, like a Glue worker
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(z)!r}); "
                        "from shared.utils.structured_logger import StructuredLogger"], capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stderr


def test_live_run_ships_shared_zip(tmp_path):
    csv_ = _workload(tmp_path)
    (tmp_path / "scripts/extract/b.py").write_text(
        "from shared.utils.structured_logger import StructuredLogger\n" + (tmp_path / "scripts/extract/b.py").read_text())
    aws = _FakeAWS({"t_b": 3, "t_s": 2, "t_g": 1})
    captured = {}
    orig = aws.create_job
    aws.create_job = lambda **k: (captured.setdefault("args", k["DefaultArguments"]), orig(**k))[1]
    live.live_run(tmp_path, "r5", kpis.StageResult(name="live"), sample_csv=csv_, cfg=CFG, client_factory=lambda s: aws, poll_s=0)
    assert captured["args"]["--extra-py-files"].endswith("/shared.zip")


def test_script_args_keeps_names_with_digits(tmp_path):
    f = tmp_path / "s.py"
    f.write_text('args = getResolvedOptions(sys.argv, ["JOB_NAME", "ADOP_RUN_ID", "SOURCE_S3_URI", "TABLE_NAME"])\n')
    assert live.script_args(f) == ["JOB_NAME", "ADOP_RUN_ID", "SOURCE_S3_URI", "TABLE_NAME"]


def test_every_scenario_file_loads():
    from eval import scenarios
    for name in scenarios.list_scenarios():
        sc = scenarios.load_scenario(name)
        assert sc.name == name and sc.human_answers["zones"]


def test_cleanup_continues_after_a_denied_table_drop(tmp_path):
    csv_ = _workload(tmp_path)
    aws = _FakeAWS({"t_b": 3, "t_s": 2, "t_g": 1})

    def denied(DatabaseName, Name):
        raise PermissionError("Insufficient Lake Formation permission(s): Required Drop")
    aws.delete_table = denied
    res = kpis.StageResult(name="live")
    live.live_run(tmp_path, "r6", res, sample_csv=csv_, cfg=CFG, client_factory=lambda s: aws, poll_s=0)
    kinds = [c[0] for c in aws.calls]
    assert kinds.count("delete_job") == 5 and "del" in kinds, "jobs and S3 must still be removed"
    assert any(f.code == "cleanup_failed" for f in res.findings) and res.kpis["cleanup_failures"]
