# AWS execution engine and Config0

[Hosted openci-cf](HOSTED.md) provides the GitOps service and deployment.
This page covers two other entry paths. Choose one authority for a particular stack. Using
separate local and Config0 journals for the same target can leave stale outputs,
a row pointing at a deleted ARN or concurrent mutations.

## Standalone remote execution

The package works locally without Config0 or a deployed engine. For delegated
execution, supply an existing aws-execution-engine installation supporting the
KMS SimplePayload and a CodeBuild image with Python 3 and boto3. Install the
`sops` CLI on the submitting host. The reference openci-tf Dockerfile pins 3.9.4.
The checkout, journal, CLI, SOPS executable, AWS configuration, S3 package and
result locations must all be controlled by the trusted operator.

1. Run the README plan, review and intent commands in a target planning session.
   Keep the same working files, journal, account gate and run ID.
2. For confirmation use an **engine** AWS session for S3, KMS and Lambda. Supply
   the short-lived **target** mutation credentials separately through a trusted
   secret provider in `CONFIG0_TARGET_AWS_ACCESS_KEY_ID`,
   `CONFIG0_TARGET_AWS_SECRET_ACCESS_KEY` and `CONFIG0_TARGET_AWS_SESSION_TOKEN`.
   The worker calls STS in the target session. Neither role is provisioned by this package.
3. Set the actual installation values in the following example. Paste the intent
   token into stdin after starting the confirm command. For delete use
   `openci-cf destroy confirm - --engine`.

```bash
export AWS_PROFILE=my-engine
export AWS_DEFAULT_REGION=us-east-1
export CONFIG0_ENGINE_INIT_LAMBDA=config0-xe-init-job
export CONFIG0_ENGINE_INTERNAL_BUCKET=my-engine-internal
export CONFIG0_ENGINE_DONE_BUCKET=my-engine-done
export OPENCI_CF_KMS_KEY=arn:aws:kms:us-east-1:123456789012:key/REPLACE_WITH_KEY_ID
openci-cf apply confirm - --engine
openci-cf show "$id"
openci-cf collect "$id"
```

`--engine` belongs on confirmation. The init Lambda defaults to
`config0-xe-init-job`. Both bucket names and the KMS key ARN are required.
Submission returns `submitted` only on a synchronous Lambda acknowledgement
with `status=ok` and the same `trigger_id`. It does not imply stack success.
The submitter records the result address before invocation, disables automatic
Lambda retries, and leaves an ambiguous acknowledgement in `submitting`.
`collect` performs one S3 read, with no new submission. A missing result
returns a nonzero exit and leaves the run pending. Recheck the same ID when the
marker arrives. A verified preflight or terminal failure closes the run as failed.
An uncertain CloudFormation submission, interrupted status check, engine
timeout or CodeBuild fallback without worker evidence leaves the submission
pending. Older workers could report a lost reply as `CloudFormation check failed`.
Treat that diagnostic as uncertain. Even a stopped or failed build
can leave CloudFormation running. Repeating `collect` on that fallback cannot
resolve the stack outcome. Follow the [journal recovery steps](../README.md#multiple-folders-and-recovery).
Upgrade hosted and standalone readers before upgrading a shared engine.
Both legacy long errors and newer errors with `details omitted` retain their
failure class.
Malformed or mismatched success evidence cannot prove completion. Check the
actual execution before any manual recovery.

The engine request uses these fields.

| SimplePayload field | Value |
| --- | --- |
| `trigger_id` | Unique journal run ID |
| `s3_package_uri` | `s3://<internal>/executions/<id>/source.zip` written conditionally |
| `sops_type`, `sops_path` | `kms`, empty string |
| `commands_b64` | Base64 JSON array `["python3 cloudformation.py --approved"]` |
| `done_endpoint` | `s3://<done>/executions/<id>/xe_result.json` |
| `execution_target`, `timeout_seconds` | `codebuild`, configured timeout |

The zip contains the self-contained worker, `approved.json` with the public
review and exact stack/change-set IDs, and `secrets.enc.json` encrypted by SOPS.
Only credentials and worker environment are sealed. The plan omits template
and parameter values. Data for the confirmed mutation comes from AWS by ID.
Limit package writes to the trusted submitter and result writes to the engine.
A forged package or result compromises the workflow. Budget session lifetime
for queue time as well as execution. `CFN_DEADLINE` starts during staging.
Verify CodeBuild quotas, role policies, region, bucket prefixes and KMS access
against the actual installation before use. No engine installation, S3 retention
policy, key rotation or cleanup runs here.

### AWS calls by responsibility

| Session | Calls to account for |
| --- | --- |
| All target phases | STS GetCallerIdentity and region-specific CloudFormation calls |
| Plan | DescribeStacks, ValidateTemplate, CreateChangeSet, DescribeChangeSet |
| Report and destroy preview | DescribeStacks, ListStackResources for destroy inventory |
| Drift | DetectStackDrift and DescribeStackDriftDetectionStatus |
| Apply | DescribeStacks, DescribeChangeSet, ExecuteChangeSet, DescribeStackEvents |
| Destroy | DescribeStacks, ListStackResources and DeleteStack |
| Standalone engine submit and collect | S3 PutObject for the package and GetObject for the done marker, KMS encryption for SOPS, Lambda InvokeFunction |
| Existing engine | Read the package, decrypt the SOPS key with KMS, launch CodeBuild and write the result |

CloudFormation also needs authority to operate on the underlying resources.
Check existing stack service roles, transforms, required capabilities and
account-specific constraints. A standalone plan can invoke a custom macro if
the caller has permission to invoke its Lambda function. The function can have
side effects during change-set creation, before approval. [Hosted plans](HOSTED.md#operator-installation)
exclude custom Lambda macros. Separate permission to create change sets from
authority to execute them or delete stacks. Supply
credentials through the normal AWS chain locally. There is no target-role
registration or assumption service in this package.

## Config0's existing path

Jiffy snapshot `t3-84755a3d` used `config0_core/stacks/` and `config0_stack_runtime`.
The paths below use `config0_core/workflows/` and `config0_workflow_runtime` as of
Config0 commit `07e5132de`. Short package paths start at `src/packages/<package>/`.

Config0 has its own **already authorized single-order** create/update and remove flow.
It does not run the standalone CLI. No platform change is installed here.

1. `src/authoring/config0_core/workflows/_config0_configs/cloudformation_executor/_files/run.py`
   takes `stack_name`, `aws_default_region`, `template_body` as strings.
   Optional `parameters` is a JSON object encoded as a string, `capabilities`
   is a list, `output_keys` is CSV and `timeout` defaults to 1650.
   It inserts `provider=aws`, `resource_type=cloudformation_stack`,
   `name=stack_name` through `config0-hub:::aws::cloudformation`.
   The action in `src/authoring/aws/execgroups/_config0_configs/cloudformation/_actions/30-cloudformation.yaml`
   resolves `config0-hub:::aws::cloudformation-wrapper`. Its script imports
   `config0_publisher.resource.cloudformation.run_cloudformation`.
2. `config0_cli/handlers/resource.py` resolves the identity from the order and
   QHost on fire and finalize. `_resource_record.py` matches provider, type,
   name and AWS account, then checks run definition, schedule, region and
   recorded ARN. It requires one numeric-version-pinned CloudFormation
   execgroup. The current placement checks are a platform restriction.
   `_execgroup_run.py` supplies the verified name, region, recorded ARN and
   resolved execution ID. Ignore caller attempts to override those fields.
3. The publisher constructs `CODEBUILD_PARAMS_HASH`, sets `APP_NAME` and
   `APP_DIR` to `cloudformation`, then invokes
   `config0_publisher/cloud/aws/codebuild_srcfile_helper.py` with
   `CodebuildSrcFileHelper(program=...).run()`. Required action settings
   are `METHOD`, `STATEFUL_ID`, `TMP_BUCKET`, `LOG_BUCKET`,
   `REMOTE_STATEFUL_BUCKET` (mapped to `UPLOAD_BUCKET`) and `BUILD_TIMEOUT`.
   Keep the existing Config0 runtime, resource JSON, phase and target-session
   environment. This helper uses the existing AWSAsyncExecutor, stages only on
   FIRE and writes terminal evidence on finalize. The plain source archive at
   `<stateful_id>/state/src.<stateful_id>.zip` contains the program alone.
   The engine copy adds SOPS sealed values with an age key in SSM under
   `/exe-sys/sops-keys/`. The publisher owns this SSM path and timeout margins.
   Do not apply the standalone KMS configuration to the helper.
4. The helper runs `./cloudformation.py` after chmod. Equivalently the wheel
   exposes `openci-cf-worker`. This low-level program executes the authorized
   order immediately. Never expose it as a user-facing plan command. It does
   not accept arbitrary shell commands, load the CLI journal or need Config0
   imports. The worker environment follows the table below.
5. `config0_publisher/cloud/aws/xe_engine.py` parses the done object.
   The helper writes `{status: boolean, execution_result: object}` to
   `CONFIG0_RESOURCE_JSON_FILE`. `_execgroup_run.py` and `_resource_record.py`
   verify it and own QHost writes. Preserve phase parking (exit 135) and
   finalize for failed markers as well as successes. A resumed pass must read
   existing evidence without restaging, republishing or starting a new stack.

| Worker variable | Contract |
| --- | --- |
| `METHOD` | `create` selects CREATE without an ARN, UPDATE with one. `destroy` selects DELETE and requires the recorded ARN. |
| `TARGET_AWS_ACCOUNT`, `CFN_REGION`, `CFN_STACK_NAME` | Verified target identity |
| `CFN_STACK_ID` | Full recorded ARN for UPDATE or DELETE |
| `EXECUTION_ID`, `CFN_DEADLINE` | Engine trigger and absolute Unix epoch seconds |
| `CFN_TEMPLATE_BODY`, `CFN_PARAMETERS`, `CFN_CAPABILITIES`, `CFN_OUTPUT_KEYS` | Create-family only. Template text, JSON string map, JSON array and JSON array respectively. No template or inputs on DELETE. |

Worker exit 0 proves program success, exit 1 indicates a failed order. A
create/update emits one line beginning `CONFIG0_CLOUDFORMATION_PREVIEW=`
immediately after validating returned IDs, before change-set polling. The
terminal line begins `CONFIG0_CLOUDFORMATION_RESULT=`. DELETE has only the
terminal line. Each suffix is JSON. Example of a successful CREATE pair follows.

```text
CONFIG0_CLOUDFORMATION_PREVIEW={"trigger_id":"order","operation":"CREATE","success":false,"stack_id":"arn:aws:cloudformation:us-east-1:123456789012:stack/demo/x","change_set_id":"arn:aws:cloudformation:us-east-1:123456789012:changeSet/review/y"}
CONFIG0_CLOUDFORMATION_RESULT={"trigger_id":"order","operation":"CREATE","success":true,"stack_id":"arn:aws:cloudformation:us-east-1:123456789012:stack/demo/x","change_set_id":"arn:aws:cloudformation:us-east-1:123456789012:changeSet/review/y","status":"CREATE_COMPLETE","outputs":{"ParameterName":"example"}}
```

The engine object has `trigger_id`, `status` (`succeeded` or `failed`) and
`steps` with string `output`. The reader matches the operation, trigger, ARN,
change set and successful terminal status. An unchanged UPDATE accepts
`CREATE_COMPLETE`, `UPDATE_COMPLETE` or `UPDATE_ROLLBACK_COMPLETE`. A changed
UPDATE requires `UPDATE_COMPLETE`. Successful DELETE needs `DELETE_COMPLETE`
or exact ARN `NOT_FOUND`. A failed CREATE with verified preview can establish
identity only, even if execution was interrupted before the terminal line.

## Recommended Jiffy adoption sequence

1. Pin the tested wheel in the publisher/CLI build. Re-export the two functions
   below from `config0_publisher/resource/cloudformation.py` for the smallest
   possible integration. Keep the public wrapper, stack inputs, pinned driver,
   executor, engine phases and marker reader call signatures. As a lower-risk
   first step, use only the new action with the current Jiffy reader.

   ```python
   from openci_cf.publisher import run_cloudformation, read_cloudformation_result
   ```

   The new reader additionally requires real change-set ARNs and ordered evidence.
   Replace synthetic IDs such as `change-1` in compatibility fixtures with AWS
   shapes and verify sanitized diagnostics. The file staged by the new action
   is `openci_cf/cloudformation.py`, independent of the importing shim.
2. Retain the existing `_record_cloudformation` snapshot contract. Save
   `cloudformation_stack_id`, pinned execgroup, placement and
   `mod_params.env_vars.BUILD_TIMEOUT`. Map selected outputs to
   `output_<snake_case>` (for example `output_parameter_name`). Keep
   `destroy_params.env_vars` and `validate_params.env_vars` empty. Mark a proven
   failed CREATE `install_unconfirmed=true`. Keep the last successful outputs
   on update failure. A missing ARN needs reconciliation. Never persist the engine
   envelope or inputs as outputs.
3. Keep the state-pointer checks in
   `src/packages/config0_workflow_runtime/config0_workflow_runtime/resource_record.py`
   and the authored `delete_resource` path. A stack ARN implies teardown.
   `ResourceRemoveHandler` uses the recorded driver, ARN and timeout.
   `_complete_destroy` deletes the exact row only after verified success.
   No Terraform state restoration, state counting, record-only deletion or
   autonomous teardown. Preserve the direct CloudFormation exception in
   `run_definition_lib/pipeline_run_placement.py`.
4. Before rollout exercise Jiffy's `tests/authoring-guards/test_cloudformation_executor.py`,
   publisher `tests/unit/test_cloudformation.py`, CLI
   `tests/unit/test_cloudformation_resource.py` and
   `src/packages/config0_workflow_runtime/tests/unit/test_delete_resource.py`
   in its own authorized CI. Add fire/watch/finalize replay, truncated output,
   wrong-order and failed CREATE recovery cases against actual engine envelopes.
   Verify live role permissions and a disposable lifecycle separately. Those
   suites and deployments were outside this package build.
5. For reviewed GitOps execution, use the [hosted contract](HOSTED.md#config0-facing-contract).
   Keep the native publisher and openci-tf routing intact. Export the reviewed stack inputs,
   route commands and registry watches explicitly by product, and reconcile placement
   in Jiffy before enabling CloudFormation replay. Never feed repository-supplied approvals or
   stack IDs to the publisher or treat the CLI journal as a distributed store.
