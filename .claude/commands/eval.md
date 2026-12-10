---
allowed-tools: Bash(python3:*), Bash(ls:*), Bash(cat:*), Read, AskUserQuestion
description: Run the ADOP eval framework - offline readiness suite, headless end-to-end scenarios, optional sandbox deploy
---

# /eval - Readiness evaluation

Arguments (all optional): `/eval [offline|scenario|deploy|score] [name ...]`. With no argument, ask which mode.

## offline (default, seconds, free, no AWS, no LLM)
```
python3 -m eval.run_eval [--case NAME]
```
Stages: contracts, codegen, determinism, drift, static (syntax, secrets, header, StructuredLogger, PII masking
actually rendered), sample_data (reference model over the sample CSV), deploy_plan. Exit 1 = NOT_READY or regression.

## scenario (minutes, spends API budget)
Runs a headless `claude -p` subsession through the agent chain and reports the first failed step with recommendations.
1. Show the user `python3 -m eval.run_eval scenario --dry-run` output (workload name, flags), and the scenario's
   `max_budget_usd` and `timeout_s`. **Use AskUserQuestion to confirm before the real run** - it costs money.
2. Run `python3 -m eval.run_eval scenario --name <n> [--parallel 2]` (use a long Bash timeout / background).
3. Summarize `eval/results/<run>/scenario_<n>/report.md`: failed step, tool errors, recommendations. Do not
   rewrite the report; quote it. Offer to fix the top recommendation but do not apply it unasked.

## deploy (opt-in, creates AWS resources in a SANDBOX account)
Requires env `EVAL_S3_BUCKET`, `EVAL_GLUE_ROLE_ARN`, `EVAL_AWS_REGION` (optional `EVAL_KMS_KEY_ID`). Refuses names
containing prod/prd. **Always ask the user to confirm the account is a sandbox**, then:
`python3 -m eval.run_eval --case <n> --deploy live --yes`. It uploads scripts, creates one `adop-eval-*` Glue job,
verifies it, and deletes only what it created (`--keep` to skip cleanup). Never run this against production.

## score
`python3 -m eval.run_eval --score-workload workloads/<name> [--events <agent_events.jsonl>]` grades a workload the
agents built by hand. Use `eval mark --run-id R --agent A --event start|end` around each agent spawn for timings.

Results land in `eval/results/<run_id>/` (report.json, report.md, history.jsonl). Details: `eval/README.md`.
