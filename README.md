# openci-cf

openci-cf reviews and executes AWS CloudFormation changes.
For GitOps, use the [hosted setup](docs/HOSTED.md). It requires an existing
aws-execution-engine installation and supports Config0-compatible IAM reads,
GitHub PR commands and DynamoDB history.

See [controller installation and removal](docs/INSTALL.md) for prerequisites,
`just install`, `just verify`, `just uninstall` and `just verify-clean`.

This guide covers the separate single-host CLI. Plan with a target AWS session,
inspect the saved change set, then confirm execution locally or through an existing
AWS execution engine. CloudFormation holds stack state. A private SQLite journal
tracks the ARN, plans, confirmations and results.

**Planning writes to AWS.** A CREATE change set can reserve the name and create a
`REVIEW_IN_PROGRESS` stack. Planning never executes the change set. openci-cf
does no automatic stack, change-set or artifact cleanup.

## Read-only operator console

Install once in the checkout. The wheel includes the UI, fonts, icons and licenses.
No frontend build or other OpenCI kit is needed.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

For hosted history, supply the deployed controller's **RegistryTable** output,
registered trigger ID and table region. Use the normal AWS SDK credential chain
on the operator machine. The reader needs DynamoDB GetItem on the table and
Query on its repo_created index. See [hosted permissions](docs/HOSTED.md).
Replace the example values with your own.

```bash
export AWS_PROFILE=my-read-only-profile
export AWS_REGION=ap-northeast-1
export OPENCI_REGISTRY_TABLE=my-registry-table
export OPENCI_TRIGGER_ID=my-trigger
openci-cf console
```

From the checkout, `just console` starts the same installed command. Open
<http://127.0.0.1:8765/> on the same computer. Use `--port 0` to print a free
port. Stop with Ctrl+C. Only run on a trusted machine. Other local processes
can read the console. Keep it on loopback and do not forward the port.
The browser receives a selection of review fields. AWS credentials, confirmation
tokens, raw logs, parameter values and stack outputs stay out of the page.

For local CLI history, run `openci-cf console --local` or `just console --local`.
No AWS session is needed. The reader opens the existing private journal at
`~/.local/state/openci-cf/runs.sqlite` or `OPENCI_CF_DB`. To select another file
run `openci-cf --db /absolute/path/to/runs.sqlite console --local`. Missing
journals are never created. The CLI updates one plan record through execution.
Local report and drift results go to stdout and have no journal history.

### Verify a review without changing infrastructure

1. Search **Runs** for a known run ID. Expand **Info**, open the target and
   compare the commit, account, operation, change set ARN and recorded resources
   with the original review. A multi-folder run has one entry per folder with
   the same run ID. **List** and **Map** share the same page and filters.
2. In hosted **Drift**, check the latest result per repository and folder.
   Select an earlier tile, then follow the latest check link. **Target history**
   includes older checks beyond the four tiles. A successful run alone cannot
   prove clean drift. Missing or failed checks stay unknown. A skipped or running
   check does not replace the last finding. Stack drift does not provide property diffs.
3. Choose **Refresh** to reload current status. Each refresh queries all index
   pages newest first and consistently rereads the run and folder rows. Large
   histories take more reads. A new run can take time to appear in the index.
   A PR number opens GitHub. Requests, reviews and confirmations stay there.
4. Use / to search, arrow keys to move between runs, Enter to open, Escape to
   return and ? for shortcuts. On narrow screens use **Filters** for sorting.

**Applies and destroys** lists confirmed changes with who requested and who confirmed them.
The status CloudFormation reported is the outcome. The approved list is shown apart, because
it says what was asked for and not what happened. Counts use the same words as the pull
request comments. A failed change shows the stack status that was read after the failure, or
**Not started** if no job was sent. A change that never started keeps its approved list, and
**Run details** names the approved preview run. Without a status or **Not started**, check the
stack. A confirmation that was not accepted is under **All runs** only.

**Destructive** lists previews with removals, replacements or a stack deletion. In an
open preview, search its resources or choose **Removals and replacements**. A banner
appears when an unmerged pull request last applied the stack. Skipped automatic previews
say why. Counts come from the recorded change set, so an unknown result is never shown as
zero changes.

The [offline design preview](docs/console-preview/README.md) uses simulated
examples. The installed console reads only the selected registry or journal.
For offline verification with requirements-ci.txt installed, run
`python -m pytest -q tests/test_console.py` and `scripts/check.sh`.

## Install and try the example

Requires Python 3.10+ and AWS credentials for the intended account. The source
distribution includes the example. From this checkout or the unpacked distribution,
run the following commands.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
openci-cf --help
openci-cf history
```

Edit [examples/demo/.openci_cf/config.yaml](examples/demo/.openci_cf/config.yaml)
to set your account ID and region. The example creates one SSM string parameter.
Use a dedicated, non-production stack name. The following operations use real AWS
when run with your credentials. The snippets use Bash and jq to read JSON.

```bash
export AWS_PROFILE=my-target
plan=$(openci-cf plan examples/demo)
id=$(jq -er .run_id <<<"$plan")
openci-cf show "$id"
```

Review the stack ARN, operation, input files, capabilities and every item in
`plan.changes`. Check `Action`, `LogicalResourceId`, `ResourceType`, `Scope`,
`Replacement` and `PolicyAction` where AWS supplies them. To proceed, enable the
specific account in the trusted operator environment. Replace the sample ID.

```bash
export OPENCI_CF_ENABLE_APPLY=123456789012
openci-cf apply "$id"
```

The response includes the review, expiry and a single-use `confirm` value. Keep
the token private. Run the following command and paste just that value on stdin.

```bash
openci-cf apply confirm -
```

A successful result includes `state=succeeded`, `result.stack_id`,
`result.change_set_id`, `result.status=CREATE_COMPLETE` and
`result.outputs.ParameterName`. Edit `parameters.Message` and repeat the plan
and approval steps for UPDATE. An unchanged update returns `no_change=true`
and rereads the selected outputs without execution.

```bash
openci-cf report examples/demo
openci-cf drift examples/demo
openci-cf history
```

To explicitly remove the stack, review a separate destroy preview. This inventory
cannot predict resource retention or every effect of a deletion policy.

```bash
removal=$(openci-cf plan --destroy examples/demo)
delete_id=$(jq -er .run_id <<<"$removal")
openci-cf show "$delete_id"
openci-cf destroy "$delete_id"
```

Only if you intend to delete that ARN, run `openci-cf destroy confirm -` and
paste the new confirmation token. The result must show `DELETE_COMPLETE` or
`NOT_FOUND` for the recorded ARN.

## Inputs and safeguards

A path names a YAML/JSON file or a folder containing `.openci_cf/config.yaml`.
Use a quoted 12-digit `aws_account_id`, `aws_default_region`, and `stack_name`.

| Field | Meaning |
| --- | --- |
| `template` or `template_body` | File relative to the config directory, or inline text. One required for create/update. UTF-8 inline API limit of 51,200 bytes. Use a block scalar for YAML with intrinsic tags. |
| `parameters` | Mapping of names to strings or an equivalent JSON string. Defaults to an empty object. Pass all required values. |
| `capabilities` | Explicit list from `CAPABILITY_IAM`, `CAPABILITY_NAMED_IAM`, `CAPABILITY_AUTO_EXPAND`. Defaults to empty. |
| `output_keys` | List or comma-separated names, distinct after Config0 snake-case conversion. Defaults to empty. Only select nonsecret string outputs. |
| `cloudformation_stack_id` | Full recorded commercial-partition stack ARN for an existing stack when starting with an empty registry. Standalone operator input only. Must match the account, region, name and any stored ARN. No discovery or adoption by name. |
| `timeout` | Positive seconds per phase, default 1650. The hosted service accepts 61 to 3300. SDK calls already in flight can outlast the polling deadline. |
| `apply.allow`, `destroy.allow` | Independent booleans, both default false. See the example for nested syntax. |

* The operator supplies a comma-separated account allowlist in
  `OPENCI_CF_ENABLE_APPLY`. Use separate AWS sessions for planning and mutation.
  The journal and environment belong to the trusted operator. A token confirms
  intent within that trust boundary and provides no independent reviewer identity.
  IAM determines which calls the session can make.
* The CLI pins a digest of parsed inputs and template content, absolute config path,
  AWS identity, change-set ARN and review. Each new plan supersedes older ready
  plans for the same account/region/name. A new intent replaces its prior token.
  Tokens expire after 600 seconds and are consumed atomically before the grace
  period. Ctrl-C during the 15-second apply or 60-second destroy pause stops
  submission. Recheck the run before retrying any interruption.
* After the pause the CLI rereads the file and gates. The target checks STS,
  stack identity and current status, checks the UPDATE snapshot or destroy inventory,
  and verifies the saved change set is still executable with matching review.
  A stack-level event with this execute request's token plus a final stack read
  proves success. The change set stays pinned across confirmation.
* `report` returns stack status and snapshot, plus selected outputs for a stable
  stack. `drift` starts native drift detection and returns `IN_SYNC` or `DRIFTED`
  with the detection ID. A completed drift check can report drift with exit 0.
  Neither command remediates resources. Unsupported properties and nested resources
  need separate consideration.
* A command emits JSON. Operational failures return 1 with a sanitized error on
  stderr. Usage errors return 2. A remote submission returns before completion.
  Save the run ID and check terminal state with `collect`.

## Multiple folders and recovery

`openci-cf plan path/a path/b` produces independent reviews.
`openci-cf plan --pipeline examples/pipeline.yaml` takes a `steps` list of
`folder` entries or `parallel` lists of folder entries, relative to the pipeline
file. `report` and `drift` also accept `--pipeline`. Up to 20 distinct targets
run serially in one session. `plan --destroy --pipeline FILE` reverses the order.
A single result is an object, multiple results form an array. A pipeline makes
plans eligible only after every preview succeeds. Confirm each run ID separately
in order. A failed prior checkpoint, superseded later plan or edited pipeline
blocks progress. Replan dependent folders after upstream changes. See
[feature mapping](docs/MAPPING.md) for differences from openci-tf.

Keep the private journal outside untrusted trees on a local filesystem.
`--db PATH` before the verb overrides `OPENCI_CF_DB` and the default
`~/.local/state/openci-cf/runs.sqlite`. Retain it across commands. The journal
stores selected outputs, ARN and review evidence. It excludes template text,
parameter values and plaintext tokens. Protect stdout, logs and backups.
Use `history` for the last 100 plan runs and `show RUN_ID` for full evidence.

A failed CREATE can retain an ARN with no successful outputs. Inspect AWS first.
A new plan with identical template, parameters and capabilities can reopen a
recorded pending CREATE change set, including after a gate edit. Different AWS
inputs for that placeholder require explicit recovery. Recover failed stacks in
AWS or explicitly preview and confirm their deletion. A failed update leaves earlier
successful runs available. Destroy waits for an in-progress deletion and only
clears the local ARN after proof of absence or completion. Remove any obsolete
explicit ARN from the config before a new CREATE.

A hard stop, lost reply to `ExecuteChangeSet` or `DeleteStack`, or failed
status read can leave a busy run. Even a refusal on an SDK retry cannot
rule out acceptance of the first request.
Do not resubmit. Use `openci-cf show RUN_ID` to check the recorded ARN,
account, Region and operation. For remote work, try `openci-cf collect RUN_ID`
and check the engine execution. A build can finish without a worker result
while CloudFormation is still changing the stack. Have an operator compare
stack events and status for that exact ARN, reconcile the outcome and verify
that all work, including rollback, has stopped. Only then use
`openci-cf abandon RUN_ID` to invalidate that local run and release the target
for a fresh plan. This preserves the recorded ARN and leaves AWS untouched.
If execution stopped before the ARN was recorded, reconcile AWS manually.
There is no distributed lock across separate journals.

## Packaging and integration

* [Engine and Config0 integration](docs/CONFIG0.md) covers roles, commands, the
  staged program, markers, proposed adoption steps and existing platform limits.
* [openci-tf mapping](docs/MAPPING.md) identifies implemented behavior and gaps.

```bash
python -m pip install -r requirements-ci.txt
scripts/check.sh
python -m pip install dist/openci_cf-0.1.0-py3-none-any.whl
```

The check script runs botocore simulations, builds a source archive and wheel,
installs the wheel in a fresh environment and exercises the installed commands
against a loopback AWS Query server with test credentials. Dependency installation
may require package index access. No cloud environment or Jiffy checkout is needed.

## License

openci-cf is licensed under the [GNU Affero General Public License v3.0 only](LICENSE).
Bundled fonts and icons retain their own licenses in the [console assets](src/openci_cf/console_assets/).
