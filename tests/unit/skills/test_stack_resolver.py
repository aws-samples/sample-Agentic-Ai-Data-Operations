import re
import subprocess
import sys
from pathlib import Path

from shared.skills.stack_resolver import briefs, load_registry, resolve

ROOT = Path(__file__).resolve().parents[3]


def ids(r):
    return [s["id"] for s in r["selected"]]


def test_demo_stack_selects_core_only():
    r = resolve({"gold_schema_choice": "flat_iceberg", "compliance": ["GDPR"], "credentials": "existing IAM role"}, "csv")
    assert ids(r) == sorted(ids(r))
    assert "creating-data-lake-table" in ids(r) and "authoring-mwaa-workflow" in ids(r)
    for off in ("managing-amazon-msk", "aws-cdk", "redshift-guide", "setting-up-cloudtrail-multi-region",
                "creating-secrets-using-best-practices", "troubleshoot-spark-job", "iceberg-optimizer"):
        assert off in r["not_selected"]


def test_deterministic():
    a = {"compliance": ["SOX"]}
    assert resolve(a, "jdbc") == resolve(a, "jdbc")


def test_rules_fire():
    r = resolve({"compliance": ["SOX"], "iac_target_frameworks": ["cdk_python"], "credentials": "AWS Secrets Manager"}, "kafka")
    assert {"setting-up-cloudtrail-multi-region", "aws-cdk", "managing-amazon-msk",
            "creating-secrets-using-best-practices"} <= set(ids(r))
    assert "aws-cloudformation" not in ids(r)


def test_mcp_skill_flagged_inactive():
    s = next(x for x in resolve({}, None, {"glue_run_failed"})["selected"] if x["id"] == "troubleshoot-spark-job")
    assert s["requires_mcp"] and not s["active"]


def test_no_inference_from_missing_answers():
    assert "setting-up-cloudtrail-multi-region" not in ids(resolve({}, None))


def test_registry_subset_guarantees():
    reg = load_registry()
    assert len(reg["skills"]) <= reg["limits"]["max_skills"] <= 20
    for s in reg["skills"]:
        assert s["path"].endswith("/SKILL.md")
        assert not re.search(r"\.mcp\.json|plugin|marketplace|/scripts/|starter", s["path"])
    for p in (ROOT / "skills/aws").rglob("*"):
        assert p.is_dir() or p.name in ("SKILL.md", "SOURCE.lock")


def test_brief_size_cap_and_header():
    r = resolve({"gold_schema_choice": "flat_iceberg"}, "csv")
    for text in briefs(r, ROOT, 6000).values():
        assert "ADOP rules win" in text and len(text) <= 6000 * 4 + 2000


def test_vendored_matches_lock():
    assert subprocess.run([sys.executable, "scripts/sync_skills.py", "--check"], cwd=ROOT).returncode == 0
