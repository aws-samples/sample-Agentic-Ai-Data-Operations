"""Live run: execute a generated workload on AWS in a SANDBOX account, verify it read-only, then remove what it made.

Goes beyond eval.deploy (which only proves scripts upload and a job registers): this stages the sample CSV, creates one
Glue job per generated script, RUNS them in order (bronze -> silver -> quality -> gold -> quality), counts rows through
Athena, and runs the read-only subset of Step 5.9 (catalog, Athena, encryption, role simulation, MWAA env).

Safety contract (same as eval.deploy, plus):
  * only runs with --deploy live --yes; sandbox bucket/role/region come from env vars; prod-looking names are refused
  * tables are created only if absent beforehand; only tables this run created are dropped
  * jobs are `adop-eval-*`; S3 keys live under `adop-eval/<run_id>/` (prefix delete is scoped to that unique run prefix,
    unavoidable because Iceberg writes many data files)
  * it never writes IAM, Lake Formation, run/deploy_gate.json or MWAA DAGs; a denied call is reported as a finding
"""
from __future__ import annotations

import csv
import re
import time
from pathlib import Path
from typing import Any, Callable

from eval.deploy import read_config
from eval.kpis import StageResult
from shared.utils.glue_packaging import build_zip

TERMINAL = {"SUCCEEDED", "FAILED", "ERROR", "TIMEOUT", "STOPPED"}
TABLE_RE = re.compile(r"table_name\s*=\s*\"glue_catalog\.([a-z0-9_]+)\.([a-z0-9_]+)\"")
ARGS_RE = re.compile(r"getResolvedOptions\(sys\.argv,\s*\[([^\]]*)\]")
ICEBERG_CONF = (
    "spark.sql.catalog.glue_catalog=org.apache.iceberg.spark.SparkCatalog"
    " --conf spark.sql.catalog.glue_catalog.catalog-impl=org.apache.iceberg.aws.glue.GlueCatalog"
    " --conf spark.sql.catalog.glue_catalog.io-impl=org.apache.iceberg.aws.s3.S3FileIO"
    " --conf spark.sql.extensions=org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions"
    " --conf spark.sql.catalog.glue_catalog.warehouse={warehouse}")


def script_args(path: Path) -> list[str]:
    m = ARGS_RE.search(path.read_text(encoding="utf-8"))
    return re.findall(r"[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']", m.group(1)) if m else []


def written_table(path: Path) -> tuple[str, str] | None:
    m = TABLE_RE.search(path.read_text(encoding="utf-8"))
    return (m.group(1), m.group(2)) if m else None


def plan_jobs(workload_dir: Path) -> list[dict[str, Any]]:
    """Ordered job plan derived from the generated scripts. Table names are read from the scripts, never guessed."""
    s = workload_dir / "scripts"
    bronze = next(iter(sorted((s / "extract").glob("*.py"))), None)
    silver, gold, qual = s / "transform/bronze_to_silver.py", s / "transform/silver_to_gold.py", s / "quality/quality_check.py"
    tb = written_table(bronze) if bronze else None
    ts, tg = written_table(silver) if silver.exists() else None, written_table(gold) if gold.exists() else None
    plan = []
    if bronze:
        plan.append({"id": "bronze", "script": bronze, "table": tb, "zone": "bronze"})
    if silver.exists():
        plan.append({"id": "silver", "script": silver, "table": ts, "zone": "silver"})
    if qual.exists() and ts:
        plan.append({"id": "quality_silver", "script": qual, "table": ts, "zone": "silver"})
    if gold.exists():
        plan.append({"id": "gold", "script": gold, "table": tg, "zone": "gold"})
    if qual.exists() and tg:
        plan.append({"id": "quality_gold", "script": qual, "table": tg, "zone": "gold"})
    return plan


def expected_silver_rows(sample_csv: Path, primary_key: list[str], dedup: str) -> int:
    rows = list(csv.DictReader(sample_csv.open(encoding="utf-8")))
    if dedup.lower().startswith("none") or not primary_key:
        return len(rows)
    return len({tuple(r[k] for k in primary_key) for r in rows})


def live_run(workload_dir: Path, run_id: str, res: StageResult, *, sample_csv: Path, expect_silver_rows: int | None = None,
             keep: bool = False, cfg: dict[str, str] | None = None, client_factory: Callable[[str], Any] | None = None,
             poll_s: float = 15.0, job_timeout_s: int = 1200) -> None:
    cfg = cfg or read_config()
    if client_factory is None:
        import boto3
        client_factory = lambda svc: boto3.client(svc, region_name=cfg["EVAL_AWS_REGION"])  # noqa: E731
    s3, glue, athena, iam = (client_factory(x) for x in ("s3", "glue", "athena", "iam"))
    bucket, role = cfg["EVAL_S3_BUCKET"], cfg["EVAL_GLUE_ROLE_ARN"]
    prefix = f"adop-eval/{run_id}"
    plan = plan_jobs(workload_dir)
    k: dict[str, Any] = {"jobs_planned": len(plan)}
    created_jobs: list[str] = []
    created_tables: list[tuple[str, str]] = []
    try:
        if not plan:
            res.fail("no_scripts", "workload has no generated scripts to run")
            return
        tables = list(dict.fromkeys(j["table"] for j in plan if j["table"]))
        for db, tb in tables:  # never adopt or drop a table this run did not create
            try:
                glue.get_table(DatabaseName=db, Name=tb)
                res.fail("table_preexists", f"{db}.{tb} already exists; refusing to write to or drop it")
                return
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ != "EntityNotFoundException":
                    raise
        extra = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": cfg["EVAL_KMS_KEY_ID"]} if cfg["EVAL_KMS_KEY_ID"] \
            else {"ServerSideEncryption": "AES256"}
        for j in plan:
            key = f"{prefix}/{j['script'].relative_to(workload_dir)}"
            if not any(p["key"] == key for p in plan if "key" in p):
                s3.put_object(Bucket=bucket, Key=key, Body=j["script"].read_bytes(), **extra)
            j["key"] = key
        src_key = f"{prefix}/input/{sample_csv.name}"
        s3.put_object(Bucket=bucket, Key=src_key, Body=sample_csv.read_bytes(), **extra)
        zip_key = f"{prefix}/shared.zip"  # generated scripts import shared.*; Glue has no such package
        s3.put_object(Bucket=bucket, Key=zip_key, Body=build_zip([j["script"] for j in plan]), **extra)
        known = {"ADOP_RUN_ID": run_id, "DATA_LAKE_BUCKET": bucket, "SOURCE_S3_URI": f"s3://{bucket}/{src_key}"}
        run_states: dict[str, str] = {}
        for j in plan:
            want = [a for a in script_args(j["script"]) if a != "JOB_NAME"]
            args = {f"--{a}": known[a] for a in want if a in known}
            if "TABLE_NAME" in want:
                args["--TABLE_NAME"] = f"glue_catalog.{j['table'][0]}.{j['table'][1]}"
            if "ZONE" in want:
                args["--ZONE"] = j["zone"]
            unmapped = [a for a in want if f"--{a}" not in args]
            if unmapped:
                res.fail("unmapped_job_arg", f"{j['id']}: script needs {unmapped}; eval cannot supply them")
                return
            name = f"adop-eval-{j['id']}-{run_id}"[:255].replace("_", "-")
            glue.create_job(Name=name, Role=role, GlueVersion="4.0", WorkerType="G.1X", NumberOfWorkers=2, Timeout=30,
                            Command={"Name": "glueetl", "ScriptLocation": f"s3://{bucket}/{j['key']}", "PythonVersion": "3"},
                            DefaultArguments={"--datalake-formats": "iceberg", "--enable-glue-datacatalog": "true",
                                              "--extra-py-files": f"s3://{bucket}/{zip_key}",
                                              "--conf": ICEBERG_CONF.format(warehouse=f"s3://{bucket}/{prefix}/warehouse"),
                                              **args},
                            Tags={"adop-eval": "true", "adop-eval-run": run_id})
            created_jobs.append(name)
            if j["table"]:
                created_tables.append(j["table"])  # drop is tolerant of "not found"; pre-existing tables were refused above
            t0 = time.monotonic()
            rid = glue.start_job_run(JobName=name)["JobRunId"]
            while True:
                jr = glue.get_job_run(JobName=name, RunId=rid)["JobRun"]
                if jr["JobRunState"] in TERMINAL or time.monotonic() - t0 > job_timeout_s:
                    break
                time.sleep(poll_s)
            state = jr["JobRunState"] if jr["JobRunState"] in TERMINAL else "TIMEOUT_EVAL"
            run_states[j["id"]] = state
            k[f"job_{j['id']}_s"] = round(time.monotonic() - t0, 1)
            if state != "SUCCEEDED":
                res.fail("job_failed", f"{j['id']} ended {state}: {str(jr.get('ErrorMessage', ''))[:400]}")
                break
        k["job_states"] = run_states
        if all(s == "SUCCEEDED" for s in run_states.values()) and len(run_states) == len(plan):
            _verify(res, k, glue, athena, iam, s3, cfg, prefix, plan, bucket, role, expect_silver_rows)
    except Exception as exc:  # noqa: BLE001
        res.fail("live_failed", f"{type(exc).__name__}: {exc}")
    finally:
        if keep:
            k["cleanup"] = "skipped (--keep)"
        else:
            n, failed = 0, []

            def attempt(what: str, fn: Callable[[], None]) -> None:
                nonlocal n
                try:
                    fn()
                    n += 1
                except Exception as exc:  # noqa: BLE001  one failure must not strand the remaining resources
                    if type(exc).__name__ != "EntityNotFoundException":
                        failed.append(f"{what}: {type(exc).__name__}: {str(exc)[:160]}")

            for nm in created_jobs:
                attempt(f"job {nm}", lambda nm=nm: glue.delete_job(JobName=nm))
            for db, tb in dict.fromkeys(created_tables):
                attempt(f"table {db}.{tb}", lambda db=db, tb=tb: glue.delete_table(DatabaseName=db, Name=tb))
            try:
                token = None
                while True:  # unique per-run prefix only
                    page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix + "/", **({"ContinuationToken": token} if token else {}))
                    for o in page.get("Contents", []):
                        attempt(f"s3 {o['Key']}", lambda o=o: s3.delete_object(Bucket=bucket, Key=o["Key"]))
                    token = page.get("NextContinuationToken")
                    if not token:
                        break
            except Exception as exc:  # noqa: BLE001
                failed.append(f"s3 list: {type(exc).__name__}: {exc}")
            k["resources_cleaned"], k["cleanup_failures"] = n, failed
            if failed:
                res.fail("cleanup_failed", f"{len(failed)} resource(s) left behind, first: {failed[0]} - remove jobs "
                                           f"adop-eval-*-{run_id}, the tables above and s3://{bucket}/{prefix}/ manually")
        res.kpis.update(k)


def _count(athena: Any, s3_out: str, db: str, tb: str, timeout_s: int = 120) -> int:
    qid = athena.start_query_execution(QueryString=f'SELECT count(*) FROM "{db}"."{tb}"', WorkGroup="primary",
                                       ResultConfiguration={"OutputLocation": s3_out})["QueryExecutionId"]
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        st = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if st["State"] == "SUCCEEDED":
            return int(athena.get_query_results(QueryExecutionId=qid)["ResultSet"]["Rows"][1]["Data"][0]["VarCharValue"])
        if st["State"] in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"athena {st['State']}: {st.get('StateChangeReason', '')}")
        time.sleep(2)
    raise TimeoutError("athena count timed out")


def _verify(res: StageResult, k: dict, glue: Any, athena: Any, iam: Any, s3: Any, cfg: dict, prefix: str,
            plan: list[dict], bucket: str, role: str, expect_silver: int | None) -> None:
    """Read-only subset of Step 5.9. Checks not run here are listed in `verify_skipped`, never counted as passed."""
    from shared.utils.deployment_checks import glue_role_requirements, simulate_role
    tables = list(dict.fromkeys(j["table"] for j in plan if j["table"]))
    out = f"s3://{bucket}/{prefix}/athena/"
    counts = {}
    for db, tb in tables:
        glue.get_table(DatabaseName=db, Name=tb)  # 5.9a: registered in the catalog
        counts[f"{db}.{tb}"] = _count(athena, out, db, tb)  # 5.9b: queryable
    k["row_counts"] = counts
    empty = [t for t, n in counts.items() if n == 0]
    if empty:
        res.fail("table_empty", f"tables with 0 rows: {empty}")
    silver = next((j["table"] for j in plan if j["id"] == "silver"), None)
    if silver and expect_silver is not None:
        got = counts[f"{silver[0]}.{silver[1]}"]
        k["silver_rows_expected"], k["silver_rows_actual"] = expect_silver, got
        if got != expect_silver:
            res.fail("silver_row_mismatch", f"silver has {got} rows, reference model expects {expect_silver}")
    enc = s3.get_bucket_encryption(Bucket=bucket)["ServerSideEncryptionConfiguration"]["Rules"]  # 5.9e (bucket side)
    k["bucket_encrypted"] = bool(enc)
    denied = simulate_role(iam, role, glue_role_requirements(region=cfg["EVAL_AWS_REGION"], glue_role_arn=role,  # 5.9i
                                                             databases=sorted({d for d, _ in tables})))
    k["glue_role_denied_actions"] = len(denied)
    if denied:
        res.fail("glue_role_denied", f"role simulation denied: {denied[:3]}")
    skipped = ["lf_tags", "tbac_access", "kms_key_rotation", "mwaa_dag_loaded (eval never uploads DAGs or writes deploy_gate)",
               "cloudtrail_events", "mwaa_role_permissions"]
    mwaa_env = cfg.get("EVAL_MWAA_ENV")
    if mwaa_env:
        import boto3
        status = boto3.client("mwaa", region_name=cfg["EVAL_AWS_REGION"]).get_environment(Name=mwaa_env)["Environment"]["Status"]
        k["mwaa_env_status"] = status
        if status != "AVAILABLE":
            res.fail("mwaa_unavailable", f"MWAA environment {mwaa_env} is {status}")
    k["verify_skipped"] = skipped
