# ADOP eval framework

```
python3 -m eval.run_eval                       # offline suite, every case (~0.2 s each)
python3 -m eval.run_eval --case subscription_billing --update-baseline
python3 -m eval.run_eval scenario --list
python3 -m eval.run_eval scenario --dry-run    # show what a headless session would run
python3 -m eval.run_eval scenario --name subscription_billing_e2e [--parallel 2] [--clean]
python3 -m eval.run_eval --case subscription_billing --deploy live --yes   # sandbox AWS only
```
In Claude Code: `/eval`.

## Layers
| Layer | Cost | Answers |
|---|---|---|
| offline suite | free, seconds | Do specs validate, render deterministically, stay drift-free, parse, mask PII, and form a deployable DAG? |
| scenario | API spend, minutes | Do the real agents carry a run end to end, and where does it break? |
| live deploy | AWS sandbox | Do the generated scripts upload to S3 and register as a Glue job? |

## KPIs
- Per stage: runtime ms, pass/fail/skip. Total runtime and stage pass rate; both are compared with `eval/baseline.json`
  (runtime regression = >1.5x and >250 ms slower).
- codegen: render_success_rate, generated_loc, render_ms per template
- determinism: determinism_rate (byte-identical re-render), spec_sensitivity (spec change changes the hash)
- drift: drifted count, tamper_detected (negative control: a tampered file must be flagged)
- static: syntax_valid_rate, header_rate, secret_findings, structured_logger_coverage, pii_masking_coverage
- sample_data: rows_in / rows_after_dedup / duplicate_keys / active_subscriptions / total_mrr vs expectations
- deploy_plan: script_refs_resolved, glue_jobs, cron/timezone present
- scenario: wall_s, api_duration_s, turns, cost_usd, tokens, tool_calls, tool_errors, permission/hook denials,
  per-agent duration, termination reason, first failed step
- live deploy: upload_ms, create_job_ms, verify_ms, cleanup_ms, resources_cleaned, script_encrypted

## Scenario failure analysis
Steps checked in order: seeded, metadata, transformation, quality, dag, drift_clean, tests_pass, completed.
The first false step is reported as the failure point. Tool errors, hook denials, permission denials and the
termination reason are matched against a recommendation table (`RECOMMENDATIONS` in `eval/scenarios.py`).

## Scoping notes
- The generated PySpark is not executed locally (pyspark is not a dependency); `sample_data` is a pure-Python
  reference model of the expected Silver/Gold numbers, and the live stage proves deployability, not data correctness.
- Scenario sessions run with project hooks ON. The runner (acting as orchestrator) seeds `run/context.json` and
  `.discovery_complete` for an isolated `workloads/eval_*` dir from the scenario's `human_answers`, because a headless
  session cannot ask questions. Those answers are eval fixtures, not a human conversation. Sub-agents never create the marker.
- Live deploy: default credential chain only; env vars for bucket/role/region; names containing prod/prd are refused;
  only `adop-eval-*` jobs and `adop-eval/<run>/` keys are created, tagged, and removed by tracked key.
- `iceberg_ddl` is now a required artifact: its `tables` slot comes from `config/silver_ddl.yaml`, validated by `contracts/v1/ddl_spec.schema.json` (spec type `ddl`).

Add a case: `eval/cases/<name>/case.yaml` + specs. Add a scenario: `eval/scenarios/<name>.yaml`.
