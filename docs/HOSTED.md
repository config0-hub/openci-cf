# Hosted openci-cf

Use this deployment for one trusted GitHub repository, one registered trigger and one
target account. It needs an existing aws-execution-engine installation. Keep one writer
for a stack. The service, local CLI and Config0 native publisher have independent journals.

The HTTP API accepts signed read requests. GitHub issue comments on open PRs drive
review and confirmation. Both create DynamoDB run records and start a Standard Step
Functions execution. A Lambda controller dispatches one engine job per selected folder.
Only IDs, folder names and control information pass through Step Functions. The
controller reloads registration, state and pinned inputs in new invocations. It never
checks out a working tree. The hosted path has no dependency on CLI SQLite or Jiffy.

## Build and verify offline

Use Linux x86-64, Python 3.12 and the official SOPS 3.9.4 linux.amd64 binary on PATH
or set `SOPS_BIN`. The packaging script verifies the SHA-256 pinned by openci-tf
`docker/Dockerfile` at `9e128b2`. Package installation may access a package index.
Tests use synthetic identities, Moto, fake GitHub and engine transports, and a local
HTTP server. They require no AWS account or GitHub token.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-ci.txt
ruff check src tests
cfn-lint infra/*.yaml
python -m pytest -q tests/test_hosted.py
scripts/check.sh
scripts/package-hosted.sh
```

CI pins the test, build and lint tools in [requirements-ci.txt](../requirements-ci.txt).
Use the virtual environment's Ruff 0.17.8 with its full default checks. For a
clean local lint check run `mkdir -p .build/clean` and
`HOME="$PWD/.build/clean" XDG_CONFIG_HOME="$PWD/.build/clean" .venv/bin/ruff check src tests`.
Python 3.12 also installs the pinned CloudFormation linter.

The last two build commands produce the source distribution, installed wheel and
`dist/hosted.zip`. The tests invoke the handlers in workflow order, intercept
SOPS and the engine, execute the actual ZIP runner with fake AWS responses,
and check the registry and PR comments. They exercise pending markers, both
dispatch lanes, token reuse, changed heads, two checkpoints and reverse deletion.
A subprocess test also decodes the plan and mutation commands and runs them in
an empty virtual environment with engine dependencies supplied via `PYTHONPATH`.
It verifies that missing credentials yield a controlled result. Fault tests cover
interrupted waits, concurrent lock acquisition, lost terminal writes, explicit
rejections, ambiguous submissions and output validation after CREATE.
They do not substitute for a deployed IAM, Step Functions, GitHub or KMS test.

## Operator installation

The following instructions concern real infrastructure. Review permissions and costs
before deployment. Use a dedicated test account first.

1. Prepare a private deployment bucket and an **existing** engine in the same commercial
   AWS Region. Use its permitted package and done buckets, SOPS KMS key ARN, init-job
   Lambda ARN and CodeBuild state machine ARN. Both engine lanes need Python 3,
   boto3, KMS decrypt and access to their package and done locations. Enforce exclusive
   trusted writers for deployment code, engine packages and results. An engine with
   untrusted tenants able to replace code or publish arbitrary done objects is unsuitable.
   Use standard S3 encryption or extend the policies for bucket-specific KMS keys.
   The controller needs ListBucket on the done bucket to distinguish a missing key
   from access denied. Configure retention on both engine buckets.
2. Create a Secrets Manager secret with the JSON shape in
   [registration.example.json](../infra/registration.example.json), encrypted
   with the service default key. Replace every example, including a unique random
   webhook secret of at least 32 characters and a separate random STS external ID.
   Use a GitHub token restricted to this repo with contents and metadata read,
   permission to check collaborators and read PRs/reviews, and write issue comments.
   Keep credentials out of git, deployment parameters and Lambda logs. Keep
   `enable_apply` false through read verification. The controller reads current
   settings per task. Use a new deployment for another repository or trigger.
3. Upload `dist/hosted.zip` under a new immutable key. Deploy
   [hosted.yaml](../infra/hosted.yaml) with CloudFormation and `CAPABILITY_IAM`.
   Set `CodeBucket`, `CodeKey`, `RegistrationSecretArn`, `PackageBucket`, `DoneBucket`,
   `SopsKeyArn`, `EngineInitArn`, `EngineCodeBuildArn`, `PreviewRoleArn` and
   `ExecuteRoleArn`. The last two must match the prospective target roles in
   the secret. The controller compares both registered lanes with the deployed
   ARNs before assuming either role. The ingress, controller and terminal-event
   finalizer share a ZIP and have separate IAM roles.
   Use a new code key for upgrades. Drain runs before updates or deletion.
4. Create the dedicated roles in the target account. For the repository's
   `examples/demo`, deploy [demo-roles.yaml](../infra/demo-roles.yaml) in the
   stack Region with `CAPABILITY_NAMED_IAM`, the hosted stack's
   `ControllerRoleArn` output and the matching `ExternalId` via a secure channel.
   The defaults assume `cf-preview`, `cf-execute`, `openci-cf-example` and an
   auto-named SSM parameter. Adapt resource permission boundaries for other
   templates. Verify actual resource names and permissions in a sandbox.
   openci-tf executor roles deny CloudFormation. Preview needs change-set creation,
   stack reads, drift and underlying read permissions. Keep execution and deletion
   exclusive to the execution role. Restrict any existing CloudFormation service
   role attached to the stack too. Review template transforms, macros, dynamic
   references, custom resources and resource permissions before allowing planning.
   Even an unexecuted CREATE plan can reserve a stack name. The review shows
   the changes CloudFormation reports and does not traverse nested change sets.

   The controller limits the STS session even when both role mappings agree.
   Plan and drift use the AWS managed `ReadOnlyAccess` session policy for
   CloudFormation and underlying resource reads. Plan adds `CreateChangeSet`
   for the target stack name in the registered account and Region and for
   AWS-managed transforms in that Region (`arn:aws:cloudformation:REGION:aws:transform/*`).
   The preview role must itself allow `CreateChangeSet` on the stack and each
   [required transform](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/control-access-with-iam.html),
   such as `transform/Serverless-2016-10-31` for SAM or `transform/Include` for
   `AWS::Include`. The demo role covers the plain example only.
   Report allows only `DescribeStacks` on the stack. Destroy preview also allows
   `ListStackResources`. These limits intersect with the target role's grants.
   A swapped role may lack required permissions. There is no unrestricted retry.
   Check the current managed policy, target grants and resource policies for
   your template. Keep the role narrow because reads can expose sensitive data.
   The controller manages registry locks with its own credentials.

   For `AWS::SecretsManager::Secret` drift without a stack service role, the
   preview role must allow the required reads on the secret. Drift alone adds
   `secretsmanager:GetSecretValue` to the session for secrets in the target
   account and Region when [`aws:CalledViaLast`](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html#condition-keys-calledvialast)
   equals `cloudformation.amazonaws.com`. Direct calls and missing or different
   forwarding context do not qualify. If the read is required without that
   context, drift can fail. A customer managed key also requires `kms:Decrypt`,
   which the session does not add. A separate CloudFormation service role uses
   its own permissions outside these session limits.

   Hosted plans do not support custom Lambda macros. CloudFormation checks
   [the caller's permission to invoke the function](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/template-macros-overview.html).
   The plan session permits neither account-owned transforms nor
   `lambda:InvokeFunction`. `CAPABILITY_AUTO_EXPAND` grants no IAM permissions.
   Where invocation is allowed, a macro can have side effects under its own
   execution role during change-set creation, before approval.
5. Give the Config0 executor `execute-api:Invoke` on output `InvokeRunsArn`.
   Register the pathless IAM role ARN in `callers` with its allowed actions.
   The service canonicalizes STS assumed-role callers. Give trusted readers
   `dynamodb:GetItem` and `dynamodb:Query` on the `RegistryTable` table and
   Query on its `/index/repo_created` ARN. Restrict writes and direct Lambda
   and Step Functions invocation to deployment services. Registry readers
   can see plans, target IDs and short-lived PR tokens.
6. Register output `WebhookUrl` on the repository for issue comments with JSON,
   TLS verification and the same HMAC secret. List allowed commenting accounts
   in `operators`. Each must currently have write access. Use a private repository
   with trusted contributors. The current PR must target `base` in this repo,
   with its head in the same repo. With the default `require_approval: true`,
   a configured reviewer other than the PR author must have an effective approval
   on this head. A subsequent dismissal or request for changes by that reviewer
   invalidates it. The service checks at intent creation, confirmation and after grace.
7. Add the registered folder at a commit, following the [CLI example](../examples/demo).
   Paths are repo-relative ASCII letters, digits, dots, underscores, dashes and
   slashes, up to 192 characters. Empty, dot, parent and .git components are
   refused. The hosted parser reads only the requested config, template and
   pipeline using the GitHub contents API at a full commit SHA. YAML aliases are
   disabled. Template paths are relative to the config directory. Timeout must
   be 61–3300 seconds. Register the exact `account/region/name` as `identity`.
   For an existing stack seed `stack_id` in the trusted target binding before
   the first run. A repository `cloudformation_stack_id` can only echo an
   established ARN. Changing the registration seed invalidates the old plan
   but cannot replace a recorded ARN. Verify the exact ARN in each new
   preview and intent. No name adoption. For changes require all three gates,
   `enable_apply: true`, the appropriate target boolean `apply` or `destroy`,
   and the matching folder `apply.allow` or `destroy.allow`. Replan after changes.

## Commands

Post each line separately on the PR. Read the returned review and replace the token
with the value from the corresponding intent. Do not automate approvals from prose.

```text
cf plan examples/demo
cf apply examples/demo
cf apply confirm 0123abcd
cf report examples/demo
cf drift examples/demo
cf plan --destroy examples/demo
cf destroy examples/demo
cf destroy confirm 4567abcd
```

For a signed, fresh command from an authorized operator, a syntax error or
closed PR gets one attempted reply. Post a new comment after correcting it.
Replaying a rejected comment cannot launch work after reopening the PR.
Look for the run ID in the acceptance comment before the engine wait. The
confirmation acknowledgement identifies the folder and grace period after
token consumption. It does not prove dispatch or success. If a reply is
missing, check the registry by command comment ID before taking further action.
If the head moved before a read, repeat the requested command on the new head.
Keep `drift` or `report` for inspections. A plan can write a change set.
If a confirmation token was already used, check the original run with an
operator even if the head has changed. Do not resubmit an unresolved operation.
When the token and current PR match, the reply can identify the run that
consumed it. If the head moved before verification, use the original
acknowledgement to find that run.

Read commands accept comma-separated folders. For a pipeline, put a file named
`.openci_cf/pipelines/demo.yaml` at the pinned commit, for example

```yaml
steps:
  - folder: examples/demo
  - parallel:
      - folder: service/a
      - folder: service/b
```

Register each folder and use `cf plan pipeline demo`, then `cf apply pipeline demo
step 1` and `cf apply confirm TOKEN`. After success, post a new whole-pipeline
plan before step 2 and again before step 3. Each new plan must be created in a
later epoch second than the previous checkpoint. All previews run concurrently,
including serial groups. All must succeed. Each mutation handles one folder,
in flattened order, or reversed for `cf plan --destroy pipeline demo` and
`cf destroy pipeline demo step N`. The first step defaults to 1. Progress is
scoped to trigger, repository, PR, head, action, name and pipeline digest.
For each earlier folder, the current stack record must still identify the
successful confirmation and its exact ARN. The gate checks the terminal run
and folder, input digest, checkpoint position and sequence of predecessor IDs.
A replacement, opposite mutation, missing terminal success or expired history
invalidates that checkpoint and its successors. After a fresh full plan you
can restart at step 1 on the same head. A plan alone cannot complete a missing
checkpoint. Check the prior result and complete the indicated step first.
If the checkpoint succeeded but the preview predates it, refresh the full
pipeline plan before requesting the next step. Deployments upgrading from count-only
checkpoints must replan and restart at step 1.
Use separate plans when resources must exist before downstream previews can run.
`cf drift pipeline demo` and `cf report pipeline demo` use the same folder list.

The controller records successful publication only after GitHub accepts the
full PR preview. A skipped, failed or oversized review cannot authorize a
change, even after restoring the registration. Request a fresh plan after an
upgrade because older runs lack publication evidence.

The latest successfully published PR plan must match the current target,
commit and inputs, be under one hour old, and remain the selected plan for
every folder. A newer successful API preview also displaces a PR plan and
cannot authorize a change. Pending CREATE reviews can be reopened with the
same AWS inputs. Intent lasts 600 seconds and carries an eight-character
hex token visible in the PR. Authorization still requires a signed fresh event
from an allowed operator. Each confirmation consumes the token conditionally
while it is valid, before a Step Functions pause of at least 15 seconds for apply
or 60 for destroy. Expiry during the pause does not revoke an already consumed
token. The controller verifies ownership by the same confirmation run, elapsed
grace, current PR, approval, plan freshness and all target gates before dispatch.
Closing the PR or revoking the gate during grace blocks dispatch at recheck.
Later changes can still race a dispatched job. Execution verifies the change
set again in AWS. Deletion rechecks the exact ARN and inventory. It cannot
predict every retention rule or eliminate an external race.

Check the source run, commit, account, Region and recorded stack ARN for the
selected step before confirming. Apply intents count removals, replacements
and conditional replacements reported in the change set. Review the full
changes and deletion policies. An authorized update can remove resources
even with destroy disabled. Destroy intents show inventory size, which cannot
predict how many resources AWS will delete or retain. After drift or a failed
check, investigate and review a fresh preview. Drift does not invalidate a plan
or perform repairs. An authorized operator can be automation. PR approval
covers the head and can predate the preview.

## Config0-facing contract

Map `ApiUrl` to `api_url` (no trailing route), `WebhookUrl` to `webhook_url`,
and `RegistryTable` to `run_registry_table_name`. Record trigger, owner, bare
repo and Region alongside them. This service uses a registration secret in place
of the openci-tf settings table. It does not supply an openci-tf add-on registration or token store.

* `config0_cli/gitops/api_run.py` signs `POST /runs` for service `execute-api`.
  Send exactly the fields below. Only plan, report and drift are accepted, with
  1–20 unique explicit folders. The normal idempotency key is `c0-<record_id>`
  (8–128 characters matching `[A-Za-z0-9._=-]+`). A retry returns the original
  ID with `created=false`. Different content under that key returns 409.
  Example response is HTTP 202 with `{"run_id":"…","created":true}`.
  A 503 after a start attempt may be ambiguous. Retry the same request.

```json
{"trigger_id":"demo","commit_hash":"0123456789abcdef0123456789abcdef01234567","action":"plan","idempotency_key":"c0-12345678","folder_mode":"explicit","folders":["examples/demo"]}
```

* `config0_cli/gitops/registry.py` reads `run#<id>/meta`, GSI `repo_created`
  with `gsi1pk=repo#<trigger_id>` and `gsi1sk=<20-digit epoch>#<id>`, and
  `run#<id>/folder#<sha256(folder)>`. Use the stored `folder`, `status` and
  optional boolean `drift_detected`. True wins in aggregate. False requires
  every answer. Absence means unknown. Run states are accepted, running,
  succeeded, failed and infrastructure_error. The latter three are terminal.
  Folder rows include sanitized plan or status evidence and the engine ID.
  No openci-tf policy checks are synthesized.
* For `gitops/pr_machine.py`, change the command prefix to `cf` in the openci-cf
  adapter. Match numeric `command_comment_id` exactly, with
  `notification_target.type=github_pr` and PR number. A destroy plan uses
  `action=plan_destroy`. Pipeline intents carry `pipeline_step`. Confirmation
  carries no such field and adds `pipeline`, `step_index`, `step_count` on
  success. Parse the fenced JSON fields `intent_id`, `confirm_token`,
  `expires_at`, `pipeline` and `step`. Confirm only after reading
  `intent#<token>/meta` and matching source run, action, PR, trigger, head,
  folder or checkpoint and pipeline digest. The digest is SHA-256 of compact
  JSON arrays of folder groups in forward order, matching `gitops/records.py`.
* Persist the accepted ID before parking via `CONFIG0_REGISTRY_WATCH` in the
  existing worker model. Resume from DynamoDB, including failed terminals.
  Jiffy's `gitops/pipeline_run.py` currently selects openci-tf steps. Its translator
  and SaaS day-one code path refuse CloudFormation replay. Jiffy still needs its own openci-cf
  add-on mapping, reviewed source export, typed steps and approval, watch and
  write-back routing. Never relabel a CloudFormation action as Terraform. The separate
  [native publisher](CONFIG0.md) retains placement, identity and output handling.
  Hosted reports verify selected keys and return names and status only. Values
  stay out of engine logs, PRs and this registry.

## Dispatch and recovery

Every execution uses fresh STS credentials checked against target account and
assumed-role session in both controller and runner. Only the trusted runner,
CloudFormation module and SOPS/KMS-encrypted environment enter the ZIP. The
fixed command `python3 -s runner.py` preserves the engine's `PYTHONPATH`
for boto3 under `/opt/engine`. The eight engine fields follow the openci-tf payload.
Reads use RequestResponse init-job
with Lambda up to 800 seconds and CodeBuild above that. Mutations start the
CodeBuild machine directly with string fields, derived numeric timeouts and a
unique execution name. Acknowledgement never proves completion. The workflow
polls `s3://<done>/<execution_id>/done` every 60 seconds. Only Poll retries
transient Lambda service, SDK and throttling errors, up to three times. A
repeated poll preserves terminal evidence. Submit has no retry. The controller
checks object age, trigger, single step, exit, markers, digest, ARN and
operation-specific evidence.
CREATE and UPDATE depend on the worker's token-matched stack event and final
read, except a stable no-change update. Delete requires exact absence or
DELETE_COMPLETE. A failed CREATE preview may retain only recovery identity.

* The controller records `dispatch_possible=true` just before sending an
  engine request. STS, packaging and upload failures release the lock. The
  exact init-job refusal `{"status":"error","errors":["…"]}` and definite
  first-attempt client rejections also release it. A singular `error`,
  malformed acknowledgment, timeout or ambiguous duplicate execution keeps
  the lock until reconciliation.
* After preflight, the worker treats a change as possible as soon as it calls
  `ExecuteChangeSet` or `DeleteStack`. CloudFormation can accept the request
  even if the worker never receives the reply. A definite refusal on the first
  attempt releases the lock. A refusal after an SDK retry or with unknown
  retry history cannot rule out earlier acceptance. Older workers could label
  a lost reply `CloudFormation check failed`. Reconcile these runs too.
* CloudFormation can continue creating, updating or deleting a stack after the
  worker loses access to stack events or status. A failed observation, a CodeBuild fallback
  without worker evidence, a killed command or a worker deadline can leave
  apply or destroy in `infrastructure_error` with the owner lock held.
  A failed preflight or an observed terminal failure such as `DELETE_FAILED`
  releases the lock. A verified partial CREATE marker preserves the ARN for recovery.
  It grants no checkpoint credit. The controller accepts done objects up to
  1,000,000 bytes and reports recognized failure labels without the private
  build context. Reconcile before retrying even if the engine is terminal.
* A controller abort records the interruption before attempting a PR notice.
  A scoped EventBridge rule invokes the registry-only finalizer for ABORTED, FAILED and
  TIMED_OUT Step Functions executions, including a stop during grace. It
  verifies the workflow and execution ARN, records infrastructure_error for
  unfinished runs and releases only undispatched or settled targets. Duplicate
  events preserve terminal outcomes and cannot release another run's locks.
  This finalizer has no GitHub access, so a stopped workflow can end silently.
  Event delivery can be delayed or missed. Check the actual execution and
  registry before proceeding. A stopped workflow does not cancel an engine job.
* Inspect the run, folder and `stack#<identity>/meta` rows and Step Functions
  execution by run ID. Preserve evidence. A missing or malformed answer, lost
  acknowledgement or interrupted dispatch can retain an owner lock even for
  reads. A busy target has no automatic takeover when history expires.
  Do not resubmit. Match the folder's `execution_id` to the engine execution
  and done object. Verify controller and engine termination. While the target
  is locked, even `cf report` cannot acquire it. Have an authorized operator
  inspect CloudFormation directly using the recorded ARN, account and Region.
  Compare stack events and current status with the run. Wait for any update,
  rollback or deletion to finish and reconcile the pending review.
  If any result is uncertain, leave the lock in place. Only after reconciliation
  may an authorized operator conditionally remove `owner` on that stack row,
  requiring both the original run ID and observed `revision`, and incrementing
  the revision in the same write. Stop on a conflict. Start a fresh plan. The service does
  no automated takeover, rollback, change-set cleanup or unconfirmed adoption.
* A deleted target keeps its historical ARN as a tombstone for subsequent
  pipeline destroy previews. Remove stale ARN echoes before a new CREATE.
  The table is retained on stack deletion. Run, folder and intent history
  expire via DynamoDB TTL after 90 days.
  Stack identities persist. Checkpoint credit requires retained run evidence.
* The initial release uses polling, one attempt per folder and bounded reviews.
  Job JSON must be under 120,000 bytes and review JSON under 90,000 characters.
  A combined PR review at or above 60,000 characters fails closed. If the
  short reply reports a job was not dispatched, correct the cause before
  a new request. If any dispatch is uncertain, reconcile the affected folders
  and locks as above before splitting or retrying the request. A missing PR
  result notification does not undo an executed change.
  Check `notification_failed` and registry status. There is no S3 callback,
  arbitrary artifact API, GitHub App installer, automatic discovery or live
  deployment verification in the offline suite.

### Recover a pending CREATE

Run `cf report examples/demo` and have an operator compare the recorded ARN,
stack status and change set in AWS with the run and folder evidence. Planning
can reserve the name even if the first change set fails.

* **Reopen the original review** only if those inputs are intended. For a saved,
  executable change set in `REVIEW_IN_PROGRESS`, restore the exact template,
  parameters and capabilities and post a fresh `cf plan examples/demo` (or full
  pipeline plan). Applying that review would deploy the original inputs.
* **Keep the edit or recover a failed first preview.** A failed preview can
  leave a recorded ARN with no saved review to reopen, even after restoring
  inputs. An UPDATE needs a stable stack. There is no automatic change
  set replacement. If the ARN is missing or uncertain, stop for operator
  reconciliation. Deleting outside the service alone can leave stale records.
* **Only for an independently authorized stack deletion**, review
  `cf plan --destroy examples/demo` against the exact ARN. Even an empty
  inventory can represent a reserved stack. After review, `cf destroy examples/demo`
  and `cf destroy confirm TOKEN` authorize deletion of the stack. All gates
  and approval checks apply. The example disables mutations. If blocked,
  stop and consult the operator. After verified success, remove stale ARN
  echoes and post a new plan with the desired inputs.
* For `ROLLBACK_COMPLETE`, consult the operator before any cleanup. If CREATE
  completed but output validation failed, correct the requested keys and plan
  again. A stable stack gets a fresh UPDATE preview on the same ARN. This
  does not grant checkpoint credit for a failed confirmation.
