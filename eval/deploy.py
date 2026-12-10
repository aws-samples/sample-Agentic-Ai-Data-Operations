"""Opt-in live deploy stage: sandbox S3 upload + Glue job create/verify/cleanup.

Safety contract (see eval/README.md):
  * never runs unless --deploy live --yes is passed
  * credentials come from the default AWS chain / profile (no keys in code or env of this tool)
  * bucket, role and region come from env vars, never from source
  * refuses anything whose name looks like production
  * creates only `adop-eval-*` jobs and `adop-eval/<run_id>/` keys, tags them, and cleans up
    exactly what it created (tracked keys, never prefix-wide deletes)
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from eval.kpis import StageResult
from shared.utils.glue_packaging import build_zip

PROD_RE = re.compile(r"(?i)(^|[-_./])(prod|production|prd)([-_./]|$)")
REQUIRED_ENV = ("EVAL_S3_BUCKET", "EVAL_GLUE_ROLE_ARN", "EVAL_AWS_REGION")


def read_config(env: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ if env is None else env
    missing = [k for k in REQUIRED_ENV if not env.get(k)]
    if missing:
        raise RuntimeError(f"live deploy needs env vars: {', '.join(missing)}")
    cfg = {k: env[k] for k in REQUIRED_ENV}
    cfg["EVAL_KMS_KEY_ID"] = env.get("EVAL_KMS_KEY_ID", "")
    for k in ("EVAL_S3_BUCKET", "EVAL_GLUE_ROLE_ARN"):
        if PROD_RE.search(cfg[k]):
            raise RuntimeError(f"{k} looks like production; eval deploys to sandbox accounts only")
    return cfg


def _timed(fn: Callable[[], Any]) -> tuple[Any, float]:
    t0 = time.perf_counter()
    out = fn()
    return out, round((time.perf_counter() - t0) * 1000, 1)


def deploy_live(workload_dir: Path, case: str, run_id: str, res: StageResult, *,
                keep: bool = False, cfg: dict[str, str] | None = None, client_factory: Callable | None = None) -> None:
    cfg = cfg or read_config()
    if client_factory is None:
        import boto3
        client_factory = lambda svc: boto3.client(svc, region_name=cfg["EVAL_AWS_REGION"])  # noqa: E731
    s3, glue = client_factory("s3"), client_factory("glue")
    prefix = f"adop-eval/{run_id}"
    job_name = f"adop-eval-{case}-{run_id}"[:255]
    scripts = sorted(p for p in (workload_dir / "scripts").rglob("*.py"))
    keys: list[str] = []
    job_created = False
    kpis: dict[str, Any] = {"objects_expected": len(scripts)}
    try:
        extra_enc = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": cfg["EVAL_KMS_KEY_ID"]} \
            if cfg["EVAL_KMS_KEY_ID"] else {"ServerSideEncryption": "AES256"}

        def upload() -> None:
            extra = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": cfg["EVAL_KMS_KEY_ID"]} \
                if cfg["EVAL_KMS_KEY_ID"] else {"ServerSideEncryption": "AES256"}
            for p in scripts:
                key = f"{prefix}/{p.relative_to(workload_dir)}"
                s3.put_object(Bucket=cfg["EVAL_S3_BUCKET"], Key=key, Body=p.read_bytes(), **extra)
                keys.append(key)
        _, kpis["upload_ms"] = _timed(upload)
        kpis["objects_uploaded"] = len(keys)

        zip_key = f"{prefix}/shared.zip"
        s3.put_object(Bucket=cfg["EVAL_S3_BUCKET"], Key=zip_key, Body=build_zip(scripts), **extra_enc)
        keys.append(zip_key)
        silver_key = f"{prefix}/scripts/transform/bronze_to_silver.py"
        _, kpis["create_job_ms"] = _timed(lambda: glue.create_job(
            Name=job_name, Role=cfg["EVAL_GLUE_ROLE_ARN"], GlueVersion="4.0", WorkerType="G.1X", NumberOfWorkers=2,
            Command={"Name": "glueetl", "ScriptLocation": f"s3://{cfg['EVAL_S3_BUCKET']}/{silver_key}", "PythonVersion": "3"},
            DefaultArguments={"--extra-py-files": f"s3://{cfg['EVAL_S3_BUCKET']}/{zip_key}"},
            Tags={"adop-eval": "true", "adop-eval-run": run_id}))
        job_created = True
        job, kpis["verify_ms"] = _timed(lambda: glue.get_job(JobName=job_name))
        loc = job["Job"]["Command"]["ScriptLocation"]
        kpis["job_verified"] = loc.endswith("bronze_to_silver.py")
        if not kpis["job_verified"]:
            res.fail("job_mismatch", f"Glue job points at {loc}")
        head = s3.head_object(Bucket=cfg["EVAL_S3_BUCKET"], Key=silver_key)
        kpis["script_encrypted"] = bool(head.get("ServerSideEncryption"))
        if not kpis["script_encrypted"]:
            res.fail("script_not_encrypted", "uploaded script has no server-side encryption")
    except Exception as exc:  # noqa: BLE001
        res.fail("deploy_failed", f"{type(exc).__name__}: {exc}")
    finally:
        if keep:
            kpis["cleanup"] = "skipped (--keep)"
        else:
            def cleanup() -> int:
                n = 0
                if job_created:
                    glue.delete_job(JobName=job_name)
                    n += 1
                for k in keys:  # only the keys this run created
                    s3.delete_object(Bucket=cfg["EVAL_S3_BUCKET"], Key=k)
                    n += 1
                return n
            try:
                kpis["resources_cleaned"], kpis["cleanup_ms"] = _timed(cleanup)
            except Exception as exc:  # noqa: BLE001
                res.fail("cleanup_failed", f"{type(exc).__name__}: {exc} - remove job {job_name} and keys under {prefix}/ manually")
        res.kpis.update(kpis)
