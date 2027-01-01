# Scope and reference map

The reference is openci-tf `origin/main` at `9e128b2`, inspected through Git
objects. Its product starts at an authenticated GitHub comment or IAM HTTP API,
then uses registration, Step Functions, Lambda, a durable run registry and
aws-execution-engine. openci-cf includes a [hosted service](HOSTED.md),
a single-host CLI, a shared CloudFormation worker and an optional publisher adapter.
Config0 platform adoption remains separate work.

## Hosted scope

| openci-tf boundary at `9e128b2` | Hosted openci-cf counterpart |
| --- | --- |
| HTTP API and GitHub | API Gateway AWS_IAM `POST /runs` with explicit folders and three read actions. Signed PR comments use `cf`, a registered operator, pinned head and review checks. Signed opened and pushed PR events can preview changed registered folders when `auto_preview` is on. |
| Repo settings and roles | One secret per deployment with trusted folder mappings, account role pair and external ID. ZIP Lambda infrastructure and sample target roles under `infra/`. No ECR copy or multi-repo installer. |
| Registry and pipeline | Conditional DynamoDB writes, target locks, comment IDs, registry GSI and intent tokens. Standard Step Functions Map for concurrent previews. One ordered mutation per fresh whole-pipeline plan. |
| Intent and execution | One-hour plan lifetime, ten-minute token and 15/60 second minimum grace. Role-bound engine dispatch via init-job for reads and direct CodeBuild machine for mutations. S3 polling with single-step verification. No wake callback. |
| Reports and drift | Stack status, selected key names and native drift answer. No output values or raw logs in comments. |
| Result comments | Outcome first, with counts and entries from the native change set. Warning when an unmerged PR last applied the stack. One comment follows each confirmed change. Optional commit status for each previewed folder. No property values. See [the differences](HOSTED.md#differences-from-openci-terraform). |

## Single-host CLI scope

| openci-tf source or behavior | openci-cf equivalent and gap |
| --- | --- |
| `docs/INSTALL.md`, `install/config0_addon.py`, `infra/`, Docker Lambda image | Install the Python wheel. Use existing AWS credentials and optionally an existing engine. No bootstrap, Lambda image, role provisioning, console, ECR copy, account onboarding or uninstall service. |
| `src/domain/config/`, folder discovery and repository bindings | Explicit files or folders, YAML or JSON, AWS account/region/name and a recorded ARN. No repo cloning, changed-folder discovery in the CLI, private modules, SSM dotenv expansion or target alias registry. |
| `tf plan`, plan artifacts under `src/domain/engine/` | `openci-cf plan FOLDER` validates the template, creates one AWS change set and saves a paginated resource review. The executable artifact lives at its AWS ARN. The plan lane requires writes. No Terraform binary plan, state backend or tfvars. |
| `docs/APPLY.md`, `src/domain/intent/` | `apply RUN_ID`, then `apply confirm -`. Account allowlist, independent folder gates, single-use token, grace, current input digest, fresh AWS status and exact change-set check. No PR review lookup, plan-age TTL, branch-head service or identity separation between operator and approver. |
| Destroy plan and confirmation | `plan --destroy FOLDER`, `destroy RUN_ID`, `destroy confirm -`. Stack snapshot and resource inventory checked again before DeleteStack. CloudFormation has no equivalent executable destroy change set here. An external change can race the final check. |
| `docs/PIPELINES.md` | File-based ordered preview and per-target intent, reverse destroy, prior success required. All previews must succeed. Serial execution, including groups marked parallel. Each checkpoint rechecks the existing AWS plan. No automatic fresh downstream planning after the previous success, distributed concurrency or cross-account session switching. Use separate explicit plans when earlier resources must exist before later previews. |
| Drift and report | Native DetectStackDrift and DescribeStacks with selected outputs. No Terraform refresh, drift remediation, per-property dump or PR summary. |
| Saved-plan checks, cost/security comments | Review action, replacement, scope and policy action from AWS. No OPA policy engine, tfsec, Infracost, pricing, Guard evaluation or cost/security verdict. |
| `src/platform/aws/engine.py`, `src/services/run_folder/prepare_and_submit.py`, `src/domain/engine/payload.py` | Optional CodeBuild submission using the existing KMS payload and init Lambda, ack validation, S3 collection. openci-tf mutation lanes start their own CodeBuild state machine. This package has no openci-tf outer/inner machines, callback tokens or S3 wake-up handler. Config0 publisher orders retain their own SSM helper. |
| `docs/API.md`, `docs/GITHUB_WEBHOOK.md`, registry and locks | Local JSON commands, private SQLite run history, active-target uniqueness and atomic confirmation. No HTTP service, PR bot, remote artifact API, distributed lock or DynamoDB run table. Read results are returned directly. |
| Lifecycle | Create, update, unchanged update, explicit delete and recovery evidence. Inline commercial AWS stacks only. No StackSets, import, template upload, nested change-set traversal, automatic rollback repair or cleanup. |

## Historical and integration constraints

* In Jiffy's `.original/jiffy-pkgs/config0_publisher/config0_publisher/resource/aws_executor.py`
  CloudFormation is mentioned as an infrastructure type. The concrete marker,
  ARN, argument and output contract comes from the current authoring workflow and
  publisher. The older resource removal notes describe the legacy worker.
  The current two-pass helper is the integration target.
* The 2026-12-25 decision **A run may change a resource that another run created**
  treats run and schedule IDs as query context. Standalone state is keyed by
  account, region and name and requires the exact recorded ARN for changes.
  Jiffy's current CloudFormation record checks still refuse other placements.
  Reconcile placement and credential routing in the resource handlers before
  enabling cross-placement updates. Preserve duplicate and ARN checks.
* The 2026-10-12 partial-create decision requires sufficient identity for later
  removal. Preserve failed markers through finalize. The 2026-12-25 CON-285
  interface and pause decisions keep the engine wire contract and approval waits.
  See [integration details](CONFIG0.md).
* `config0-worker/internal/rendered/replay.go` classifies CloudFormation nodes.
  `config0_cli/gitops/translate.py` and the SaaS API's
  `run_definition_lib/day_one_code.py` and `start_day_one_code.py` refuse
  CloudFormation Create Replay. Use the current authored workflow from
  `config0.yaml`. The 2026-09-24 scripts decision also excludes arbitrary script
  replay. Removing a refusal alone would leave no reviewed execution path.
* `config0_cli/gitops/pr_machine.py` emits `tf plan [--destroy] pipeline NAME`,
  `tf apply pipeline NAME step N` or the destroy equivalent, followed by
  confirmation. `gitops/pipeline_run.py` reads the openci-tf registry.
  Neither currently routes to hosted openci-cf. An openci-cf integration needs explicit node
  translation, folder export, persisted approval identity and result routing.
  Preserve the 2026-10-12 monitored-head and two-phase mutation decisions.
  Consumers should park and resume by recorded ID. The local `collect` command
  alone provides no Config0 registry watch or SaaS approval.
