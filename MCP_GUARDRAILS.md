# MCP_GUARDRAILS.md — Per-Phase Runtime Guardrails

> Prescriptive rules for which MCP tool to call at each pipeline phase.
> MCP tools are the FIRST choice. CLI/local fallback only when MCP is unavailable.
> For the full server table and intent routing, see → [TOOL_ROUTING.md](./TOOL_ROUTING.md)
> Canonical server list: [tool-registry/servers.yaml](./tool-registry/servers.yaml)

---

## Phase 0: Environment Health Check & Auto-Detect

> Run before any other phase. Auto-detects existing AWS resources and verifies MCP connectivity.
> This is what `runbooks/environment-setup-agent/01-setup-aws-infrastructure.md` Step 0 and Step 1 execute.
> Safe to re-run — never creates or modifies anything.

### Step 0.1: Auto-Detect Existing Resources

Before asking the user what to create, scan the AWS account for all resources the platform needs.

| Resource | Detection Method | MCP Tool | CLI Fallback |
|---|---|---|---|
| IAM Glue role | Look for `*-glue-service-role` | `mcp__iam__list_roles` | `aws iam list-roles` |
| S3 data lake bucket | Look for project bucket with zone folders | `core` MCP | `aws s3 ls` |
| KMS keys | Look for `alias/{PROJECT}-*-key` | `core` MCP | `aws kms list-aliases` |
| Glue databases | Look for `landing_db`, `staging_db`, `publish_db` | `glue-athena` MCP | `aws glue get-databases` |
| LF-Tags | Look for `PII_Classification`, `PII_Type`, `Data_Sensitivity` | `lakeformation` MCP | `aws lakeformation list-lf-tags` |
| TBAC grants | Check Glue role has LF grants | `lakeformation` MCP | `aws lakeformation list-permissions` |
| MWAA environment | Check for active environment | — | `aws mwaa list-environments` |
| Airflow Variables | Check required vars exist | — | `aws mwaa create-cli-token` + curl |
| Cedar policies | Check AVP policy store | — | `python3 runbooks/environment-setup-agent/scripts/setup_avp.py --dry-run` |

**Output:**
```
EXISTING RESOURCE SCAN
──────────────────────────────────────────
IAM Role:       {PROJECT}-glue-service-role     [FOUND / NOT FOUND]
S3 Bucket:      {BUCKET}                        [FOUND / NOT FOUND]
KMS Keys:       alias/{PROJECT}-*-key           [4/4 FOUND / N/4 FOUND]
Glue DBs:       landing_db, staging_db, publish [3/3 FOUND / N/3 FOUND]
LF-Tags:        3 tags                          [3/3 FOUND / N/3 FOUND]
TBAC Grants:    Glue role grants                [FOUND / NOT FOUND]
MWAA:           environment name                [FOUND / NOT FOUND]
Airflow Vars:   required variables              [FOUND / NOT FOUND / SKIPPED]
Cedar Policies: AVP policy store                [FOUND / NOT FOUND]
──────────────────────────────────────────
Resources to create: {N} (skipping {M} already exist)
```

**Rules:**
- If ALL resources found → environment is fully set up, skip to verification
- If SOME found → only create what's missing
- If NONE found → full setup required

### Step 0.2: MCP Health Check + Endpoint Inventory

MCP setup is part of initial environment setup (`runbooks/environment-setup-agent/01-setup-aws-infrastructure.md` Step 1). The health check verifies the active profile, shows where each active server is hosted, and determines tool selection for the session. Do not block a default session because optional servers are not loaded.

For a live end-to-end demonstration, prepare the demo profile first:

```bash
python3 scripts/mcp_demo.py check --profile demo
python3 scripts/mcp_demo.py activate --profile demo --apply
```

The demo profile checks `aws-mcp`, `lakeformation`, `iam`, `pii-detection`, and
`cloudtrail`. Glue, Athena, S3, KMS, and CloudWatch use the managed `aws-mcp`
surface.

> **The custom `glue-athena` MCP is excluded for now** (`mcp-profiles/demo/profile.json`
> `excluded_servers`). Wherever a table below names a `glue-athena` tool, use `aws-mcp`
> (`call_aws` / `run_script`) for the same Glue or Athena API, or the CLI in the Fallback
> column. Re-enable it by adding `glue-athena` back to the profile's `servers` and running
> `python3 scripts/mcp_demo.py activate --profile demo --apply`. The complete 13-server
inventory is relevant only when explicitly using the optional catalog or
AgentCore Gateway deployment.

**Hosting modes:**
- **Default local mode** (`.mcp.json`): `aws-mcp` via stdio transport
- **Demo local mode**: the five-server demo profile via stdio transport
- **Gateway mode** (`.mcp.gateway.json`): optional server inventory via SSE transport

If using Gateway mode, deploy the Gateway FIRST via `runbooks/environment-setup-agent/02-deploy-agentcore-gateway.md` before running health check.

**3-tier classification:**

| Server | Category | If Failed |
|--------|----------|-----------|
| `aws-mcp` | **REQUIRED** | BLOCK — serves Glue and Athena while the custom `glue-athena` MCP is excluded |
| `glue-athena` | EXCLUDED (for now) | Not loaded; use `aws-mcp` for Glue/Athena |
| `lakeformation` | **REQUIRED** | BLOCK — cannot apply LF-Tags or TBAC grants |
| `iam` | **REQUIRED** | BLOCK — cannot verify or create permissions |
| `cloudtrail` | WARN | Proceed, defer audit verification |
| `redshift` | WARN | Fall back to `athena_query` tool |
| `core` | WARN | Fall back to `aws s3` / `aws kms` CLI. *Slow startup — may timeout but works in conversation.* |
| `s3-tables` | WARN | Fall back to `aws s3` CLI |
| `pii-detection` | WARN | Fall back to `shared/utils/pii_detection_and_tagging.py`. *Slow startup.* |
| `sagemaker-catalog` | OPTIONAL | Defer metadata enrichment. *Slow startup.* |
| `lambda` | OPTIONAL | Fall back to `aws lambda invoke` CLI |
| `cloudwatch` | OPTIONAL | Defer monitoring setup |
| `cost-explorer` | OPTIONAL | Defer cost tracking |
| `dynamodb` | OPTIONAL | Defer operational-state table operations |

**Output:**
```
MCP HEALTH CHECK
──────────────────────────────────────────────────────────────────
Mode: [LOCAL (.mcp.json) / GATEWAY (.mcp.gateway.json)]

Server              Status      Transport  Endpoint
─────────────────── ─────────── ────────── ─────────────────────────
REQUIRED:
glue-athena         [CONNECTED] stdio/SSE  [local / https://gw:8001]
lakeformation       [CONNECTED] stdio/SSE  [local / https://gw:8002]
iam                 [CONNECTED] stdio      [local / https://gw:PORT]

WARN (CLI fallback):
cloudtrail          [CONNECTED] stdio      [local / https://gw:PORT]
redshift            [CONNECTED] stdio      [local / https://gw:PORT]
core                [CONNECTED] stdio      [local / https://gw:PORT]
s3-tables           [CONNECTED] stdio      [local / https://gw:PORT]
pii-detection       [CONNECTED] stdio/SSE  [local / https://gw:8004]

OPTIONAL:
sagemaker-catalog   [CONNECTED] stdio/SSE  [local / https://gw:8003]
lambda              [CONNECTED] stdio      [local / https://gw:PORT]
cloudwatch          [CONNECTED] stdio      [local / https://gw:PORT]
cost-explorer       [CONNECTED] stdio      [local / https://gw:PORT]
dynamodb            [CONNECTED] stdio      [local / https://gw:PORT]
──────────────────────────────────────────────────────────────────
Result: active profile connected | Mode: {LOCAL/GATEWAY}
```

**Rules:**
1. **ALWAYS** run health check before Phase 1 (discovery) and Phase 5 (deploy)
2. If any REQUIRED server fails → BLOCK and report error. Do not proceed.
3. WARN servers → proceed with CLI fallback, log: `Warning: MCP fallback — {server} not loaded. Using CLI.`
4. OPTIONAL servers → proceed silently, features deferred
5. Slow-startup servers (`core`, `pii-detection`, `sagemaker-catalog`) may timeout on `inspect Codex MCP configuration` — test with a simple call to confirm
6. If Gateway mode selected but Gateway not deployed → prompt user to run `runbooks/09` first, or fall back to Local mode

### Guardrail Rules — Phase 0
1. Phase 0 is **read-only** — it never creates, modifies, or deletes resources
2. Auto-detect results feed into ALL subsequent phases — no phase should re-check what Phase 0 already found
3. Health check results determine tool selection for the rest of the session
4. Store health check results in memory so they don't need to be re-run mid-session (unless a server comes online)

---

## Phase 1: Discovery (Interactive)

> Mostly human interaction. MCP used for checking existing infrastructure.

| Step | MCP Tool (if available) | Fallback | Notes |
|---|---|---|---|
| Check existing Glue databases | `mcp__redshift__execute_query` (via Spectrum external schema) | `aws glue get-databases` CLI | Redshift Spectrum can see Glue catalog |
| Check existing S3 data | `core` MCP (S3 operations) | `aws s3 ls` CLI | core MCP now loaded (slow startup) |
| Verify IAM roles exist | `mcp__iam__list_roles` | `aws iam list-roles` CLI | Check Glue/LF roles before starting |
| Check existing permissions | `mcp__iam__simulate_principal_policy` | `aws iam simulate-principal-policy` CLI | Verify role can access source |
| Audit who accessed source data | `mcp__cloudtrail__lookup_events` | `aws cloudtrail lookup-events` CLI | Security check on source |
| Tag discovery on resources | `mcp__lambda__tagging_finder` | `aws resourcegroupstaggingapi` CLI | Find related tagged resources |

### Guardrail Rules — Phase 1
1. **ALWAYS** check IAM role existence via `mcp__iam__list_roles` before asking discovery questions
2. **ALWAYS** run `mcp__cloudtrail__lookup_events` on the source to check recent access patterns
3. If checking whether data exists in Redshift, use `mcp__redshift__list_tables` — do NOT run CLI
4. For S3 checks, prefer `core` MCP (now loaded); CLI acceptable as fallback if timeout
5. Local workload folder scans use native file tools (Read/Glob/Grep) — never MCP

---

## Phase 2: Dedup & Validate Source

> Source overlap detection + connectivity verification.

| Step | MCP Tool (if available) | Fallback | Notes |
|---|---|---|---|
| Scan existing workloads | Native file tools (Glob/Read) | — | Always local — scan `workloads/*/config/source.yaml` |
| Validate S3 source exists | `core` MCP (S3 operations) | `aws s3 ls` CLI | core MCP now loaded |
| Validate IAM can read source | `mcp__iam__simulate_principal_policy` | `aws iam simulate-principal-policy` CLI | Test `s3:GetObject` on source path |
| Validate Glue role permissions | `mcp__iam__list_role_policies` + `mcp__iam__get_role_policy` | `aws iam list-role-policies` CLI | Inspect attached policies |
| Check for duplicate Glue tables | `mcp__redshift__execute_query` (query `information_schema`) | `aws glue get-tables` CLI | Via Spectrum if external schema exists |
| Audit recent changes to source | `mcp__cloudtrail__lookup_events` (EventName=PutObject) | `aws cloudtrail lookup-events` CLI | Detect if source is actively written to |

### Guardrail Rules — Phase 2
1. **ALWAYS** simulate IAM permissions before attempting source access: `mcp__iam__simulate_principal_policy` with `s3:GetObject`, `s3:ListBucket` on the source ARN
2. **NEVER** proceed to Phase 3 if IAM simulation returns `implicitDeny` — fix permissions first
3. Dedup scan is ALWAYS local file operations — never needs MCP
4. If Redshift Spectrum external schema exists, prefer `mcp__redshift__execute_query` over Glue CLI for catalog checks

---

## Phase 2.5: Streaming Source Identification & Option Presentation

> **CRITICAL**: This phase runs ONLY when user mentions streaming sources (Kinesis, Kafka, MSK) to S3.
> Purpose: Prevent defaulting to batch Glue ETL jobs for streaming data.

### Step 2.5.1: Detect Streaming Source

| Intent Phrases | Tool | Action |
|---|---|---|
| "stream Kinesis to S3", "ingest from Kafka", "MSK to S3", "streaming data to lake", "real-time ingestion" | **stream-source-identify** (routing logic, no MCP) | Detect streaming scenario → route to Step 2.5.2 (do NOT proceed with batch Bronze ingestion) |

### Step 2.5.2: Capture Requirements

| Question | Tool | Purpose |
|---|---|---|
| "What's your latency requirement?" | **streaming-requirements-capture** (questionnaire, no MCP) | Determines if Firehose (60s+), Glue Streaming (configurable), or Lambda (<60s) is appropriate |
| "Do you need transformations?" | **streaming-requirements-capture** | Simple delivery → Firehose/MSK Connect; Complex logic → Glue Streaming; Custom → Lambda/Python Consumer |
| "What's your data volume?" | **streaming-requirements-capture** | Low volume → Lambda/Python; High volume → Firehose/Glue Streaming/MSK Connect |
| "Operational overhead preference?" | **streaming-requirements-capture** | Minimize ops → Firehose/MSK Connect/DMS; Need control → Glue Streaming/Lambda/Python Consumer |

### Step 2.5.3: Present Options

| Source Type | Tool | Options Presented |
|---|---|---|
| **Kinesis → S3** | **streaming-ingestion-advisor** (presentation logic, no MCP) | 1. Kinesis Data Firehose (managed, zero-code, 60-900s latency, $0.029/GB)<br>2. AWS Glue Streaming (Spark, transformations, configurable latency, $0.44/DPU-hour)<br>3. AWS Lambda (event-driven, <60s latency, $0.20/million requests) |
| **Kafka/MSK → S3** | **streaming-ingestion-advisor** | 1. MSK Connect with S3 Sink Connector (Kafka-native, no custom logic, $0.11/hour/worker)<br>2. AWS Glue Streaming (complex transforms, schema evolution, $0.44/DPU-hour)<br>3. Python Consumer + S3 SDK (custom logic, full control, EC2/ECS/Fargate compute costs) |

**Recommendation logic**: Advisor recommends ONE option based on captured requirements, but user makes final choice.

### Step 2.5.4: Validate Choice

| Guard | Tool | Rule |
|---|---|---|
| **batch-vs-streaming-guard** | Validation logic (no MCP) | BLOCK if batch Glue ETL job is recommended for Kinesis/Kafka/MSK source. Force option presentation if not already done. |

### Guardrail Rules — Phase 2.5
1. **ALWAYS** run this phase when user mentions streaming sources (Kinesis, Kafka, MSK) to S3
2. **NEVER** default to batch Glue ETL for streaming sources — always present 3 options first
3. **ALWAYS** ask clarifying questions (latency, transformations, volume, ops preference) before recommending
4. **ALWAYS** recommend ONE option based on requirements, but let user choose
5. If user selects batch Glue ETL for streaming source, **batch-vs-streaming-guard** must BLOCK and re-present options
6. These tools use NO MCP calls — pure routing/advisory/validation logic

---

## Phase 3: Profiling & Metadata Discovery

> Schema discovery + data sampling. Sub-agent generates profiling scripts; main conversation can verify via MCP.

| Step | MCP Tool (if available) | Fallback | Notes |
|---|---|---|---|
| Run Glue Crawler | `glue-athena` MCP | `aws glue create-crawler` + `aws glue start-crawler` CLI | Schema discovery |
| Profile via Athena | `glue-athena` MCP | `aws athena start-query-execution` CLI | 5% sample profiling |
| Profile via Redshift Spectrum | `mcp__redshift__execute_query` | Athena CLI | If external schema exists, query via Spectrum |
| Verify profiling results | `mcp__redshift__list_columns` | `aws glue get-table` CLI | Check discovered schema |
| PII detection | `glue-athena` MCP | Glue ETL `DetectPII` or local regex | |
| Audit profiling operations | `mcp__cloudtrail__lookup_events` (EventName=StartCrawler) | `aws cloudtrail lookup-events` CLI | Verify crawler ran |

### Guardrail Rules — Phase 3
1. **PREFER** `mcp__redshift__execute_query` for profiling if Redshift Spectrum external schema exists — it gives direct SQL results without async polling
2. If no Spectrum schema, fall back to Athena CLI (requires async: start-query → wait → get-results)
3. **ALWAYS** verify schema was registered: use `mcp__redshift__list_tables` (Spectrum) or `aws glue get-table` CLI
4. Sub-agent generates profiling scripts locally — does NOT have MCP access
5. Main conversation executes profiling MCP/CLI calls and feeds results back to sub-agent if needed

---

## Phase 4: Build Pipeline (Sub-Agents)

> Sub-agents generate artifacts locally. NO MCP access in sub-agents.

| Step | Tool | Notes |
|---|---|---|
| Metadata Agent | Local file tools only | Generates `config/semantic.yaml`, `config/source.yaml`, tests |
| Transformation Agent | Local file tools only | Generates `scripts/transform/`, `sql/`, tests |
| Quality Agent | Local file tools only | Generates `config/quality_rules.yaml`, `scripts/quality/`, tests |
| DAG Agent | Local file tools only | Generates `dags/`, tests |
| Test gates | `pytest` via Bash | Run after each sub-agent returns |

### Guardrail Rules — Phase 4
1. **NEVER** call MCP tools from a sub-agent — they don't have access
2. Sub-agents write artifacts + tests to `workloads/{name}/` directories
3. **ALWAYS** run test gate after each sub-agent: `pytest workloads/{name}/tests/ -v`
4. Pipeline scripts reference AWS services (Glue, Athena, S3) but do NOT execute them — execution happens in Phase 5
5. Local integration tests use fixture CSVs in `workloads/{name}/output/` — they simulate what Glue/Athena would produce

---

## Phase 5: Deploy

> Main conversation deploys artifacts to AWS. MCP first, CLI fallback.

### Step 5.0: MCP Health Check (MANDATORY)

Re-run the **Phase 0 Step 0.2 health check** before any deployment. If Phase 0 was run earlier in the same session and all REQUIRED servers passed, you may skip re-running — but confirm with the user.

See [Phase 0 Step 0.2](#step-02-mcp-health-check) for the full 3-tier server table (REQUIRED / WARN / OPTIONAL).

**Rules:**
1. Do NOT proceed with deployment if any REQUIRED server (`aws-mcp`, `lakeformation`, `iam`) fails
2. Slow-startup servers (`core`, `pii-detection`, `sagemaker-catalog`) may timeout on health check — test with a simple call to confirm
3. Present health check results to human before deploying
4. If health check was already run in Phase 0, report: `"MCP health check: reusing Phase 0 results ({N}/13 connected). Re-run? [y/N]"`

### Step 5.1: S3 Upload

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Upload Bronze data | `core` MCP (S3 operations) | `aws s3 cp` CLI | **MCP** (core now loaded) |
| Upload Silver data | `s3-tables` MCP | `aws s3 cp` CLI | **MCP** (s3-tables now loaded) |
| Upload Gold data | `s3-tables` MCP | `aws s3 cp` CLI | **MCP** (s3-tables now loaded) |
| Upload quarantine | `core` MCP (S3 operations) | `aws s3 cp` CLI | **MCP** (core now loaded) |
| Verify upload | `mcp__cloudtrail__lookup_events` (EventName=PutObject) | `aws s3 ls` CLI | MCP preferred for audit |

### Step 5.2: Glue Catalog Registration

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Create database | `glue-athena` MCP (`create_database`) | `aws glue create-database` CLI | **MCP** |
| Create tables | `glue-athena` MCP (`create_table`) | `aws glue create-table` CLI | **MCP** |
| Verify tables registered | `mcp__redshift__list_tables` (via Spectrum) | `aws glue get-table` CLI | MCP preferred |
| Verify columns | `mcp__redshift__list_columns` (via Spectrum) | `aws glue get-table` CLI | MCP preferred |
| Audit catalog ops | `mcp__cloudtrail__lookup_events` (EventName=CreateTable) | — | MCP required |

### Step 5.3: IAM & Permissions

Before the first IAM mutation, run the local preflight (or the CLI form
`python3 -m shared.utils.deployment_checks preflight --context workloads/{name}/run/context.json --glue-role {workload}-glue-service-role`):

```python
from shared.utils.deployment_guardrails import validate_deployment_preflight

validate_deployment_preflight(
    run_context,
    glue_role_name=glue_role_name,
    glue_policy=glue_policy_document,
)
```

The preflight blocks missing human-selected TBAC principals, missing query
principal or IaC framework answers, shared Glue execution roles, wildcard IAM
actions, and unbounded `Resource: "*"`. It performs no AWS calls.

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Find Glue execution role | `mcp__iam__list_roles` | `aws iam list-roles` CLI | **MCP** |
| Verify role permissions | `mcp__iam__simulate_principal_policy` | `aws iam simulate-principal-policy` CLI | **MCP** |
| Inspect inline policies | `mcp__iam__list_role_policies` + `mcp__iam__get_role_policy` | `aws iam list-role-policies` CLI | **MCP** |
| Add inline policy | `mcp__iam__put_role_policy` | `aws iam put-role-policy` CLI | **MCP** |
| Create new role | `mcp__iam__create_role` | `aws iam create-role` CLI | **MCP** |

### Step 5.3a: Role Simulation Gate (MANDATORY, read-only)

Run after the Glue role policy is in place and **before** Step 5.8a creates jobs.
IAM simulation does not need the jobs to exist; it evaluates the job ARNs.

```bash
python3 -m shared.utils.deployment_checks simulate --region {region} \
  --mwaa-role-arn {mwaa_execution_role_arn} --glue-role-arn {glue_role_arn} \
  --jobs {glue_job_names...} --databases {glue_databases...} --kms-key-arn {kms_key_arn}
```

| Role | Actions simulated | Resources |
|---|---|---|
| MWAA execution role | `glue:GetJob`, `glue:StartJobRun`, `glue:GetJobRun` | each workload job ARN |
| MWAA execution role | `iam:PassRole` (context `iam:PassedToService=glue.amazonaws.com`) | the workload Glue role |
| Workload Glue role | `glue:GetDatabase/GetTable/GetTables/CreateTable/UpdateTable` | catalog, workload databases **and `default`** |
| Workload Glue role | `kms:Decrypt`, `kms:GenerateDataKey` | the catalog/data KMS key |

Exit code 2 = a required action is denied. Fix the policy (Step 5.3) and re-run;
do not create jobs or upload the DAG until this passes. The same simulations run
again as Step 5.9i/5.9j.

### Step 5.4: Lake Formation Grants

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Grant table permissions | `mcp__lambda__AWS_LambdaFn_LF_access_grant_new` | `aws lakeformation grant-permissions` CLI | **MCP (via Lambda)** |
| Revoke permissions | `mcp__lambda__AWS_Lambda_LF_revoke_access_new` | `aws lakeformation revoke-permissions` CLI | **MCP (via Lambda)** |
| Audit LF grants | `mcp__cloudtrail__lookup_events` (EventName=GrantPermissions) | — | **MCP** |

### Step 5.5: Encryption (KMS)

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Create/verify KMS keys | `core` MCP (KMS operations) | `aws kms create-key` / `aws kms describe-key` CLI | **MCP** (core now loaded) |
| Create key aliases | `core` MCP (KMS operations) | `aws kms create-alias` CLI | **MCP** (core now loaded) |
| Audit KMS operations | `mcp__cloudtrail__lookup_events` (EventName=CreateKey) | — | MCP preferred |

### Step 5.6: Query Verification

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| List Redshift clusters | `mcp__redshift__list_clusters` | — | **MCP** |
| List external schemas | `mcp__redshift__list_schemas` | — | **MCP** |
| Verify tables visible | `mcp__redshift__list_tables` | `aws athena start-query-execution` CLI | **MCP** |
| Run validation query | `mcp__redshift__execute_query` | `aws athena start-query-execution` CLI | **MCP** |
| Star schema join test | `mcp__redshift__execute_query` | Athena CLI | **MCP** |

### Step 5.7: Audit Trail

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Verify S3 uploads logged | `mcp__cloudtrail__lookup_events` (EventName=PutObject) | — | **MCP** |
| Verify Glue ops logged | `mcp__cloudtrail__lookup_events` (EventName=CreateTable) | — | **MCP** |
| Verify LF grants logged | `mcp__cloudtrail__lookup_events` (EventName=GrantPermissions) | — | **MCP** |
| Verify IAM changes logged | `mcp__cloudtrail__lookup_events` (EventName=PutRolePolicy) | — | **MCP** |
| Complex audit queries | `mcp__cloudtrail__lake_query` (SQL on CloudTrail Lake) | — | **MCP** |

### Step 5.8: Ontology Staging (AWS Semantic Layer handoff, Phase 7 Step 8.5)

> Optional sub-agent runs after Step 5.4 (TBAC grants) and before Step 5.8a (Glue jobs). File-emission only in this iteration.

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Fetch Gold-zone Glue schema | `mcp__glue-athena__get_table` | `aws glue get-table` CLI | **MCP** |
| Induce OWL + R2RML | `shared.semantic_layer.induce_and_stage` (local Python, no MCP) | — | **Local** |
| Validate Turtle syntax | rdflib (local Python) | — | **Local** |
| Write ontology.ttl + mappings.ttl + manifest | Local filesystem to `workloads/{name}/config/` | — | **Local** |
| Publish to Neptune SPARQL | **FUTURE — requires AWS Semantic Layer deployment** | — | Not available today |
| Upload to `s3://{knowledge-layer-bucket}/` | **FUTURE — requires AWS Semantic Layer deployment** | — | Not available today |
| Write DynamoDB `aws-semantic-layer-ontology-versions` | **FUTURE — requires AWS Semantic Layer deployment** | — | Not available today |
| SNS steward notification | **FUTURE — requires AWS Semantic Layer deployment** | — | Not available today |

**Rules for Step 5.8**:
1. Sub-agent has ONE MCP permission: `mcp__glue-athena__get_table`. Everything else is local.
2. `shared.semantic_layer.induce_and_stage(mode="aws_semantic_layer", ...)` currently raises `NotImplementedError`. Do not call it with that mode until AWS Semantic Layer ships.
3. The `glue-athena` MCP is excluded for now: before spawning the ontology agent, the orchestrator fetches the Gold table with `aws-mcp` (`glue get-table`, or the CLI) and writes the response to `workloads/{name}/run/gold_schema.json`. The agent reads that file; `induce_and_stage` accepts a plain dict.
4. If Turtle validation fails after 2 auto-fix retries, STOP and surface the error. Do not commit invalid TTL files.

### Step 5.8a: Glue Jobs

Upload the rendered scripts, then create or update one job per script.

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Upload `scripts/**` to the artifact prefix | `core` MCP (S3 operations) | `aws s3 cp` CLI | **MCP** |
| Create job | `mcp__glue-athena__create_job` | `aws glue create-job` CLI | **MCP** |
| Update existing job | `mcp__glue-athena__update_job` | `aws glue update-job` CLI | **MCP** |
| Confirm job definition | `mcp__glue-athena__get_job` | `aws glue get-job` CLI | **MCP** |

Every job uses `{workload}-glue-service-role` and the job names passed to Step 5.3a.

**Ship `shared.*` with every job.** Rendered scripts import `shared.utils.structured_logger` and friends, which a Glue worker does not have (the job fails with `ModuleNotFoundError: No module named 'shared'`). Build the zip with `python3 -m shared.utils.glue_packaging workloads/{name} -o shared.zip`, upload it next to the scripts, and set `--extra-py-files s3://{bucket}/{prefix}/shared.zip` in the job's `DefaultArguments`.

### Step 5.8b: MWAA DAG Deploy

| Operation | MCP Tool | Fallback | Status |
|---|---|---|---|
| Upload `dags/{name}_dag.py` to the MWAA DAG prefix | `core` MCP (S3 operations) | `aws s3 cp` CLI | **MCP** |
| Confirm environment | — | `aws mwaa get-environment` CLI | **CLI required** (no MWAA MCP) |

Then run Step 5.9 (`shared/utils/post_deployment_verifier.py`) with `--mwaa-env`,
`--dag-id`, `--mwaa-role-arn`, `--glue-role-arn`, `--glue-jobs` and `--kms-key-arn`.
5.9f fails on any `dags list-import-errors` entry for the workload, and 5.9i/5.9j
re-simulate both roles against the deployed state.

### Step 5.8c: No Overlapping Runs (MANDATORY before any manual job start)

Before starting any Glue job by hand — the Step 5.10 E2E test, a re-run after a
fix, a backfill — run:

```bash
python3 -m shared.utils.deployment_checks active-runs --region {region} --jobs {glue_job_names...}
```

Exit code 2 = a scheduled or catch-up run is still in flight. Wait for it; never
start a second run on top of it (Glue `ConcurrentRunsExceededException`).

### Guardrail Rules — Phase 5
1. **MCP-FIRST**: For every operation, check the table above. If MCP Tool column has a value, use it. CLI only for "CLI required" rows.
2. **Log every fallback**: When using CLI instead of MCP, print: `Warning: MCP fallback — {server} not loaded for {operation}. Using CLI.`
3. **NEVER** skip audit trail (Step 5.7) — CloudTrail MCP is loaded and must be used
4. **NEVER** skip permission verification (Step 5.3) — IAM MCP is loaded and must be used
5. **ALWAYS** verify deployment via query (Step 5.6) — Redshift MCP is loaded, use it over Athena CLI
6. **ALWAYS** run steps in order: S3 Upload → Glue Catalog → IAM → Role Simulation (5.3a) → Lake Formation → KMS → Query Verify → Audit → Glue Jobs (5.8a) → MWAA DAG (5.8b) → Verify (5.9)
7. **IAM role scope**: use `{workload}-glue-service-role` (underscores become hyphens); never expand a shared platform Glue role.
8. **TBAC/query principals**: read only `human_answers.iac_tbac_principals` and `human_answers.iac_query_principal_arn`; never derive principals from PII columns or the current caller. Missing values block deployment.
9. **If deployment fails**: Do NOT retry automatically. Record `deployment_step_failed`, apply and verify any repair as `deployment_repair`, then record the human decision as `deployment_retry_decision` before retrying.
10. **NEVER** start a Glue job manually without a passing `active-runs` check (Step 5.8c)

---

## Gateway Mode (Agentcore)

Gateway mode is chosen during initial setup (`runbooks/environment-setup-agent/01-setup-aws-infrastructure.md` Step 1a). If selected, deploy the Gateway via `runbooks/environment-setup-agent/02-deploy-agentcore-gateway.md` BEFORE proceeding with AWS resource creation. Gateway is a one-time setup — once deployed, all team members connect via `.mcp.gateway.json`.

### Two Execution Modes (Same Gateway)

| Mode | Agent Location | Tools | Human-in-the-loop | Setup |
|------|---------------|-------|-------------------|-------|
| **Local Demo** | Codex (laptop) | All 13 Gateway servers via `.mcp.gateway.json` | Yes | Gateway only (prompt 09) |
| **Production** | Agentcore Runtime (cloud) | All 13 Gateway servers (auto-connected) | Optional | Gateway + Runtime (prompts 09 + 10) |

Gateway is deployed **once** and shared by both modes. See `runbooks/environment-setup-agent/agentcore/README.md` for full details.

### Transport
- All 13 servers are hosted on Gateway (4 custom via SSE, 9 PyPI as managed packages)
- **Local demo**: `.mcp.gateway.json` contains all 13 server endpoint URLs. Replace `.mcp.json` with `.mcp.gateway.json`.
- **Production**: Runtime agent connects to Gateway automatically -- no `.mcp.gateway.json` needed.

### Tool Names
- Tool names are IDENTICAL across all three modes (local stdio, Gateway demo, Gateway production)
- All guardrail rules in Phases 1-5 apply unchanged regardless of execution mode
- No code changes needed when switching between modes

### IAM Policies
- Each of the 13 Gateway servers runs with its own least-privilege IAM policy (from `runbooks/environment-setup-agent/agentcore/gateway/iam/`)
- Gateway policies are MORE restrictive than local credentials (scoped to specific resources)
- If a tool call fails with AccessDenied in Gateway mode, check the server's IAM policy in `runbooks/environment-setup-agent/agentcore/gateway/iam/`

### Agent Behavior (Both Modes)
- Same agent behavior regardless of where it runs -- sub-agents still generate artifacts only, no MCP access
- Phase 5 deploy operations use Gateway tools in both modes
- In production mode, the Runtime agent uses the same AGENTS.md + ADOP_WORKFLOWS.md instructions

### Health Check
- **Local demo**: `inspect Codex MCP configuration` (same as local mode)
- **Production**: `aws bedrock-agent get-agent --agent-id {GATEWAY_ID}` + health check per server
- If Gateway is down, fall back to local stdio mode (`git checkout .mcp.json`)

---

## Local Mode (Current Default)

When running locally (no AWS target), the deploy phase operates in **simulation mode**:

1. Pipeline artifacts stay in `workloads/{name}/output/` (Silver, Gold, quarantine, quality reports)
2. MCP calls that **are loaded** (IAM, Lambda, S3-Tables, CloudTrail, Redshift, CloudWatch, Cost-Explorer, DynamoDB, Core, PII-Detection) execute against the real AWS account
3. CLI fallback calls are **logged but not executed** — printed as `[DRY-RUN] aws glue create-table ...`
4. Local `.iceberg_metadata` sidecar files simulate Iceberg table registration

To switch to **live deploy mode**, set environment variable:
```bash
export DEPLOY_MODE=live  # Execute all CLI fallback commands
export DEPLOY_MODE=local  # Default — dry-run CLI, live MCP
```

---

## MCP Call Summary Template

After every deploy, present this summary:

```
Deploy Summary: {workload_name}
===============================

MCP Calls (live):
  glue-athena:       {count} calls  (create_database, create_table, athena_query, ...)
  lakeformation:     {count} calls  (create_lf_tag, grant_permissions, ...)
  iam:               {count} calls  (list_roles, simulate_principal_policy, ...)
  lambda:            {count} calls  (LF_access_grant_new, spark_on_aws_lambda, ...)
  s3-tables:         {count} calls  (Iceberg table operations, ...)
  cloudtrail:        {count} calls  (lookup_events, ...)
  redshift:          {count} calls  (execute_query, list_tables, ...)
  cloudwatch:        {count} calls  (log queries, metrics, ...)
  cost-explorer:     {count} calls  (cost analysis, ...)
  dynamodb:          {count} calls  (operational state, ...)
  core:              {count} calls  (S3 ops, KMS, Secrets Manager, ...)
  pii-detection:     {count} calls  (detect_pii, apply_tags, ...)
  sagemaker-catalog: {count} calls  (put_custom_metadata, search_metadata, ...)

CLI Fallback (dry-run in local mode):
  aws mwaa:    {count} calls  (Reason: no MWAA MCP server)
  aws s3:      {count} calls  (Reason: core MCP timeout — CLI fallback)

Total: {mcp_count} MCP + {cli_count} CLI = {total} operations
MCP Coverage: {mcp_pct}%
```

---

## MCP Server Installation

See [docs/mcp-setup.md](./docs/mcp-setup.md) for full installation instructions, or use the canonical registry at [tool-registry/servers.yaml](./tool-registry/servers.yaml).

The active `.mcp.json` contains the default `aws-mcp` profile. Use
`mcp-profiles/demo/` for the six-server live demo or `.mcp.optional.json` for
the complete optional inventory. Test connectivity:

```bash
inspect Codex MCP configuration
```
