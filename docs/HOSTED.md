# Hosted openci-cf

Use this deployment for one trusted GitHub repository, one registered trigger and one
target account. It needs an existing aws-execution-engine installation. Keep one writer
for a stack. The service, local CLI and Config0 native publisher have independent journals.

The HTTP API accepts signed read requests. GitHub issue comments on open PRs drive
review and confirmation. Opening or pushing to a PR can also start a preview when
[enabled](#automatic-previews). All of them create DynamoDB run records and start a Standard Step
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
   Add **Commit statuses: write** if you want the [folder checks](#folder-checks). Everything
   else works without it.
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
   with its head in the same repo. For [automatic previews](#automatic-previews), which
   are off by default, also select the pull request event. With the default `require_approval: true`,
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
closed PR gets one attempted reply. Post a new comment after correcting it. The reply
names apply and destroy commands only if the registration allows them.
Replaying a rejected comment cannot launch work after reopening the PR.
Look for the run ID in the acceptance comment before the engine wait. After
token consumption, the confirmation prompt changes to show the folder and grace period. It does not prove dispatch or success. If a reply is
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
checkpoint. Check the prior result and complete the indicated step first. The reply suggests
that step only if its own gate and the gate of every later step are open. Otherwise it names
the folder and the setting that block it. If the pipeline's preview was used or replaced, the
reply asks for a new one before the step.
If the checkpoint succeeded but the preview predates it, refresh the full
pipeline plan before requesting the next step. Deployments upgrading from count-only
checkpoints must replan and restart at step 1.
Use separate plans when resources must exist before downstream previews can run.
`cf drift pipeline demo` and `cf report pipeline demo` use the same folder list.

The controller records successful publication only after GitHub accepts the
full PR preview. A skipped, failed or oversized review cannot authorize a
change, even after restoring the registration. An upgrade keeps this record, so a
published preview stays usable within its limits. Runs from a version that did not
write the record cannot authorize a change, so request a fresh plan for them. See
[Open reviews after an upgrade](INSTALL.md#open-reviews-after-an-upgrade).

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
even with destroy disabled. Destroy intents show inventory size, or the stack status
if no inventory was read. Neither predicts how many resources AWS will delete or
retain. After drift or a failed
check, investigate and review a fresh preview. Drift does not invalidate a plan
or perform repairs. An authorized operator can be automation. PR approval
covers the head and can predate the preview.

## Automatic previews

Automatic previews are off. To turn them on, set `"auto_preview": true` at the top
level of the registration secret. A missing setting or any other value means off. Then
add **Pull requests** to the events of the existing webhook. Keep **Issue comments**, or
commands stop working. No new IAM permission, GitHub token permission or stack
parameter is needed. The optional [folder checks](#folder-checks) need one token permission.

Opening a pull request or pushing to it then starts the same `cf plan` for every
registered folder the pull request changes. It runs with the preview role and has the
same checks as the command. It never requests, confirms, applies or destroys. A person
still has to approve, request a change and confirm it.

* **Who can start one.** The signed event must come from this repository and the account
  that opened or pushed must be in `operators` and have write access. The pull request
  must be open, target `base` and have its head in this repository. Forks and other
  accounts get no preview. Drafts are previewed. Reopening, closing or editing a pull
  request starts nothing.
* **Which folders.** A registered folder counts when a file under `FOLDER/.openci_cf/`
  was added, edited, renamed or removed. The hosted parser reads nothing else, so a
  change elsewhere cannot alter the template. The whole pull request is compared, not
  only the last push. A folder whose `config.yaml` is removed is named and not previewed.
  Its stack stays as it is.
* **A complete file list.** The service compares two fixed commits, the pull request's base
  and head, so a push during the reads cannot mix two versions. Below 300 changed files,
  the comparison must name each file once and match the pull request's file count. GitHub
  compares at most 300 files, so from 300 the service compares the full Git trees of the
  head and the merge base. The head, the base branch and its commit, and the file count
  must be the same before and after. Otherwise nothing is previewed and nothing can be
  applied from that run. The reply says why. Post `cf plan` for the folders. After a push
  that moved the head, wait for the new commit's preview.
* **Nothing to preview.** One comment says so and the run ends without reading a stack.
  If a pipeline file changed, the comment gives its command. An automatic preview
  covers folders. Request `cf plan pipeline NAME` before confirming pipeline steps.
* **Busy target.** If another run holds a selected target, the whole preview is skipped.
  Nothing is queued. The reply names the folder and the run that holds it. If that run is
  active, post the command from the reply after it ends. If it ended and still holds the
  lock, its outcome is unresolved. Have an operator check it, and do not resubmit. See
  [Skipped previews](#skipped-previews) for what happens to the reply later.
* **A newer commit.** Each commit gets its own preview. An event for an older push is
  ignored, even if the newer push came in the same second. If GitHub still returns an older
  pull request record at that moment, the run checks the head again before it previews
  anything. A preview that ends after a newer push says it does not cover that commit. A
  plan never carries over to a new head.
* **Repeated deliveries.** The same signed event returns the original run. An event older
  than ten minutes is refused, so a late redelivery needs a manual `cf plan`.
* **Large changes.** More than 20 folders or more than 3000 changed files fail without a
  preview. So do reads of the changed files that have not finished within four minutes,
  including the last check of the pull request. From 300 changed files, a repository too
  large for GitHub to list in
  [one tree](https://docs.github.com/en/rest/git/trees#get-a-tree) fails as well. GitHub
  lists up to 100,000 entries or 7 MB. Post `cf plan` for up to 20 folders at a time.

An ignored event gets HTTP 200 with `{"ignored":true,"reason":"…"}` and no comment. Look
at the webhook's recent deliveries in GitHub. The reasons are `pull_request_action`,
`auto_preview_disabled`, `other_base_branch`, `pull_request_not_open` and
`pull_request_head_changed`. A fork or an account that is not an operator gets 403.

To stop, set `auto_preview` to `false`. New events are ignored at once, and a run that
has not dispatched a folder's job fails its recheck. Removing the webhook event as well is
optional.

### Side effects to accept before enabling

A CloudFormation preview writes to AWS. It creates a change set in the target account.
A preview of a new stack also reserves its name and leaves it in `REVIEW_IN_PROGRESS`.
Nothing cleans that up when the pull request closes.

**Editing a new stack's template after its first preview blocks the next preview.** It
fails with `Pending CREATE inputs changed` until the pending stack is resolved, because
the service does not replace a saved CREATE review. With automatic previews the first
preview happens as soon as the pull request opens. Teams that iterate on new stacks in
open pull requests should leave automatic previews off or open the pull request when the
template is ready. See [Recover a pending CREATE](#recover-a-pending-create).

A preview of the same stack from another pull request replaces the earlier one as the
current plan. The earlier pull request must preview again before it can apply. Automatic
previews make this more frequent.

If another system already plans on pull requests, such as a Config0 workflow or a script
that posts `cf plan`, enable only one of them. Two callers create two runs for each
commit and can find each other's target busy.

## Read the result

Each reply leads with the outcome, then the folders, the changes and the next step.
Run, commit, stack and change set identifiers are under **Run details**.

```text
⚠️ Preview for 2 folders: 1 removal, 1 replacement, 2 additions
Commit abc1234 · Requested by ci-service
⚠️ service/a  1 removal, 1 replacement, 1 addition
✅ service/b  1 addition
```

* Failed and unresolved folders come first, then removals and replacements, other
  changes and unchanged folders. Pipeline folders keep their step numbers.
* A removal takes the resource out of the stack. AWS deletes it unless its policy
  retains it. A replacement creates a new resource
  for the same logical ID. CloudFormation reports some replacements as conditional. The
  reply says "may be replaced" and counts them separately.
* `policy` is the policy action CloudFormation reported, such as `Retain`. `scope` names
  the parts of the resource that change. CloudFormation does not give old and new values
  here, so the reply has none. Changes inside nested stacks are not shown or counted,
  and the reply says so.
* "No changes" appears only when CloudFormation says so. An executable change set can list
  no resource changes and still change something else, such as outputs. The reply says "no
  resource changes listed" for it. For an action such as `Dynamic`, CloudFormation does not
  know the change yet, so the reply counts it as "effect unknown".
* A destroy preview lists the stack's resources. It is an inventory. It cannot tell which
  ones AWS will delete or retain. For a stack in `REVIEW_IN_PROGRESS` or
  `DELETE_IN_PROGRESS`, or one that no longer exists, the service reads no inventory. The
  reply then gives the stack status instead of a count.
* A stack report is marked as fine only after a completed create, update or import. Any
  other status, including a completed rollback, gets a warning sign.
* "Result unknown" is not zero changes and not a failure. An engine job may still be
  running. Follow the reply and do not resubmit.
* If one folder fails, the verified results of the others stay visible. None of them can
  be changed until the whole preview succeeds.
* If a setting blocks the apply or destroy, the reply starts with "This preview is for
  review only", names the setting and does not suggest the command. The same checks still
  run on every request.
* A config error names the file, the line and the field. The reply lists up to ten problems
  in the file, counts the rest and never repeats a value. This includes a `template` path that
  leaves the folder, is too long or uses characters that are not allowed. If GitHub does not return the template file, the
  reply says that the request failed and names no line. A hosted `timeout` must be a whole
  number of seconds from 61 to 3300. Without one, the service uses 1650.
* An engine failure is one of a
  fixed set of causes. Anything else says that the CloudFormation operation failed, because
  its message can contain private data. Look in the stack events for the full text.
* A drift reply gives a finding for each folder. A finished check is not a clean stack.
* A preview too large for one comment is shortened. It keeps every folder's result and the
  recovery steps, then adds the removals and replacements that fit as whole entries. It
  counts the entries and stack identifiers it leaves out. A total such as "260 removals in
  1 of 2 folders, 1 unknown" covers only the folders with a verified result. A shortened
  preview cannot authorize a change.

The short "accepted" comment of a preview, report or drift check is edited when the run
ends. It says one of these:

* **See the result comment.** The result was posted.
* **The result was posted, but it is not a complete review.** The preview was too large for
  one comment. It cannot authorize a change.
* **The result comment could not be confirmed.** GitHub did not confirm the post, so the
  result may or may not be visible. Check the registry. A visible preview cannot authorize a
  change, even if it suggests one. Follow the notice. It gives the command for a new
  preview, or says not to resubmit when the outcome is unresolved.

The service tries an edit a second time if GitHub's answer is lost. The comment stays as it
was if both tries fail, or if the registered repository or trigger changed during the run.
The service never edits a comment in another repository. The comment also
stays if the workflow is stopped from outside, because the finalizer has no GitHub access.
Check the registry in these cases.

### One comment for each change

`cf apply FOLDER` and `cf destroy FOLDER` are answered with a confirmation prompt. It shows
what will happen and where, then one command to copy.

```text
⚠️ Confirm apply of examples/demo: 1 removal, 1 replacement, 1 update
Account 123456789012 · Region us-east-1 · Stack example
- Remove Gone · AWS::S3::Bucket
- Modify Swap · AWS::EC2::Instance · replaced
To apply, post this comment before 2026-01-02 03:04:05 UTC.
cf apply confirm 0123abcd
Requested by ci-service · Commit abc1234 · Full preview
```

The prompt names what the change set removes or replaces. If the names do not fit, it
counts the ones it leaves out. A warning about another unmerged pull request comes before
the command. Full identifiers and the JSON block are under **Confirmation details**.

Once the confirmation is accepted, the same comment follows the change. It shows that the
change is confirmed, then that the job was sent, then the verified result. The next change
gets a new comment, so the pull request keeps its history.

* A refused confirmation does not touch the prompt. This includes one that is expired,
  already used, not approved or for a busy folder. The refusal is a separate reply. It says
  "Confirmation posted by NAME, not accepted". Only an accepted one says "Confirmed by".
* If the folder is busy, the reply says that nothing started and which run holds the folder.
  A busy folder never uses up a confirmation. The reply says when yours expires, that it has
  expired, or that another run already used it. It does not promise that the confirmation will
  be accepted later. A newer request or preview replaces it before it expires.
* If a setting blocks the change, the busy reply says "For review only", names the setting
  and does not suggest the command. If the folder's config cannot be read at that moment, the
  reply suggests only a new preview.
* A busy pipeline step is suggested again only if every earlier step is complete at that moment.
  If one is missing, or a running apply, destroy or preview could change that, the reply suggests only
  a new preview of the pipeline. That preview says which steps are open.
* If an accepted change stops before its job starts, for example because the approval was
  withdrawn during the wait, the comment says "not started". It keeps the account, the stack
  and what was approved, apart from the outcome.
* If the workflow is stopped from outside, the comment can still show progress. Check the
  registry. "Nothing is proven yet" means exactly that.

#### Where to find the result of a change

| Comment | What it shows at the end |
| --- | --- |
| The confirmation prompt, in the normal case | The result |
| A prompt that was deleted or could not be edited | The result is in a new comment. That comment links to the prompt it replaces. Once the prompt can be edited, it says that the change ended and links to the result. |
| A prompt from a release before this layout | The prompt stays as it was. The progress and the result are in a new comment. |
| A new comment that GitHub saved without confirming it | The service does not know its ID and cannot edit it, so it can keep showing progress. The result is in another comment for the same run. |

An edit is tried at most twice at each step. If GitHub accepts none of them, the old comment can
still show a command or progress. The new comment says that it is out of date. Its command
cannot start the change again, because the confirmation was used. To find the result, look
for the latest comment with the same run ID under **Run details**, or open the run in the
[console](../README.md#read-only-operator-console). The job is never sent again because a
comment failed. If no comment could be confirmed, the registry has the result.

### Folder checks

Each finished preview from the pull request posts a commit status for every folder, next to the merge button. It
is for the exact commit that was reviewed.

| Preview | Name of the check |
| --- | --- |
| `cf plan` | `openci-cf/plan/FOLDER` |
| `cf plan --destroy` | `openci-cf/destroy-plan/FOLDER` |

GitHub ignores case in these names. If two registered folders differ only by case, each
name ends with a short suffix.

* **Green** means that the folder succeeded, every other folder in the same preview
  succeeded and the full review is on the pull request. It does not mean that the change is
  small. The text of the check counts removals and replacements.
* **Red** covers every other result for a known folder. The folder failed, another folder
  failed, the review was too large, the folder was busy, or the preview was interrupted or is
  unresolved. The text says which.
* There is no pending check, because a stopped workflow could never finish it. After another
  preview of the same commit starts, the check shows the earlier result until the new one ends.
* A preview sends its checks before it lets go of its folders, so a newer preview of the folder
  can only report after it. The one exception is a check whose answer was lost, which GitHub
  could still save late. So the folders are held until the last check is sent. This is normally a
  few seconds. If GitHub does not answer, 20 folders can take several minutes. A command in that time
  finds them in use. If the checks fail, the folders are released all the same.
* A preview that was skipped for a busy folder leaves a folder's check to the run that held it, if
  that run is the same kind of preview of the same commit on the same pull request. This is decided
  for each folder, because several runs can hold the folders of one request. It does not matter
  which of them ends first. A check from a later preview of the folder stays as well. Every other
  folder in the request gets a red check. So does a folder whose holder was stopped or has an
  unresolved result.
* The service starts new checks for as long as its controller has time. The controller stops after
  eight minutes. With 90 seconds left, the service starts no more checks, so that it can save the run
  and release the folders. A check that is already on its way then can use part of that time. Checks
  that did not fit are not sent later.

Some previews post no check. An earlier check for the same commit then stays as it was, even
if it is green. It describes the earlier preview, not the one that failed.

| No check because | What to do |
| --- | --- |
| The service could not tell which folders to preview. It could not read the pull request's files or the pipeline file, or an automatic or pipeline preview was refused before that. | Read the reply, correct the cause and preview again. |
| An automatic preview found more than 20 changed folders. It previews none of them. | Comment `cf plan FOLDER,FOLDER` with up to 20 folders at a time. |
| The pull request changes no registered folder. | Nothing to do. |
| That folder is not registered. Registered folders in the same command get a red check. | Correct the name, or ask an operator to register the folder. |
| The same preview of that folder is already running. | Wait. The running one posts the check. Other folders in your request can get a red check. |
| The run was stopped from outside. If it was sending its checks at that moment, a green one can remain. | Check the run in the registry. Preview again once it is resolved. |
| The preview was started through the API and not from the pull request. | Comment `cf plan FOLDER` on the pull request. |
| GitHub refused the token. | The "accepted" comment says so. Check the token's permission, then preview again. |
| GitHub did not confirm the status. | The "accepted" comment says so. Preview again. |
| The controller ran out of time before it sent every check. | The "accepted" comment says so. This has nothing to do with the token. Preview again, with fewer folders at a time if there are several. |

A preview refused before the "accepted" comment, for example for a busy folder, records a missing
check only in the registry. `checks_missing` lists the folders and `checks_causes` says why, with
`refused`, `unconfirmed` or `no_time`.

If the same preview was stopped and its result is unresolved, it still holds the folder. A
new preview is refused and its check is red. Do not resubmit. Follow
[Dispatch and recovery](#dispatch-and-recovery), then preview again.

A check is never an approval. The registry has the current state, and apply and destroy
always check it.

To turn the checks on, give the service's GitHub token **Commit statuses: write** for this
repository. Nothing else changes. Without the permission GitHub refuses the check, previews
work as before, and the "accepted" comment says that GitHub refused the token.

You can make a check required in the branch rules. **Require a folder's check only if every
pull request previews that folder.** A pull request that never previews the folder has no
such check, and GitHub then waits for it. A required check is not an approval. Apply and
destroy keep their own gates, which do not read these checks.

### Skipped previews

A preview that was skipped for a busy folder leaves a notice. It gives the time and the commit of
the request and the run that held the folder then. It asks you to look for a later result first,
so it stays true even if it is never edited.

When later previews on the same pull request have posted a result for every folder in the notice,
the notice is edited to link to them. If the folders got their results from different previews,
each folder has its own link. A failed preview is a result as well, for example one with a config
error. A result for an older commit does not count, and neither does an unresolved one or one from
before the skip. The notice keeps its warning about a removed config. Notices from other
pull requests are not touched, and a preview never changes the notice of a destroy preview. Drift
checks and stack reports that were skipped work the same way.

If two commits are previewed within the same second, the order in which the runs reached the
folder decides which one is newer. Edits use the time that the controller has left. An edit that
fails or does not fit is tried again after the next preview of the same kind. Without one, the
notice stays as it was. It also stays if the workflow is stopped from outside, or if the registry did
not save the notice.

The service follows up to 100 open notices for each pull request and kind of preview. When
there are more, the oldest one is edited to say that it is no longer updated. Each notice is followed
for 90 days from its own request, however old the pull request is. After that it stays as it was.

### Apply and destroy history

The [operator console](../README.md#read-only-operator-console) lists applies and destroys
with who requested and who confirmed them, the status CloudFormation reported and the list
that was approved. Use the **Applies and destroys** filter. A failed change says what is
known about it:

* **Failed** with a stack status, such as `UPDATE_ROLLBACK_COMPLETE`. The worker read that
  status after the change failed.
* **Not started.** No job was sent to the engine. The approved list and the approved preview run
  stay in the record. They say what was asked for, not what happened.
* **Failed** alone. A job was sent, but the run has no verified stack status. Check the stack.
* **Do not resubmit.** The outcome is unknown.

A confirmation that was not accepted is listed under **All runs** as "Apply confirmation" or
"Destroy confirmation". It is not in the filter, because it changed nothing.

The console is read only and runs on the operator's computer, so comments do not link to it.

### Last apply from an unmerged pull request

After a verified apply, the service records which pull request made it. An apply of a
preview with no changes keeps the earlier record. A later preview
from a different pull request then shows a warning if the recorded one is not merged.
Applying a branch that lacks those changes can remove or revert them. The warning
appears in the preview, the console and the confirmation prompt, which checks again.

It is advice. It changes no approval, gate, lock or confirmation. If GitHub cannot be
read, the reply says the merge status is unknown. After the other pull request merges,
update this branch and preview again. Merging does not protect anything from a destroy.
The record starts with the first verified apply after the upgrade. Applies from the local
CLI, from Config0 or finished by hand in AWS are not recorded.

### Differences from OpenCI Terraform

| Topic | OpenCI Terraform | OpenCI CloudFormation |
| --- | --- | --- |
| Change detail | Plan text. The console can show old and new values, with sensitive ones hidden. | Action, replacement, scope and policy action from the change set. No old and new values, so a new setting cannot be marked as not set before. A new stack is named as such. |
| Replacement | The plan says which resources are replaced. | Some replacements are conditional and counted separately. CloudFormation does not settle them before execution. |
| Destroy preview | A saved destroy plan lists the deletions. | A resource inventory. It is not a prediction. |
| Automatic preview | On by default for a new standalone repository. Creates a plan file. | Off unless enabled. Writes a change set and can reserve a new stack name. |
| Changed folders | The nearest parent folder with a config. The root config selects every folder. | Registered folders with a change under their own `.openci_cf/` directory. |
| Busy target | That folder is skipped and the others are planned. | The whole preview is skipped, including folders that are free. |
| After an apply | Totals Terraform printed, and what finished or failed. | The verified stack status and ARN, plus the approved counts. No claim for each resource. |
| Unmerged apply warning | Adds the earlier title and author when GitHub returns them. Also appears on report and drift. | Pull request number, state and date. Appears on previews and prompts only. |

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
  Preview comments no longer contain the plan as JSON. Read it from these rows.
  No openci-tf policy checks are synthesized. Runs can also carry the optional fields
  `change_comment_id`, `replaced_comment_id`, `progress_comment_id`, `result_comment_id`,
  `checks_missing`, `checks_causes`, `target_revisions`, `target_holders` and `busy`. After a skip,
  `target_holders` has the run that held each busy folder. `change_comment_id` is the comment that follows a change. It
  differs from the prompt if `replaced_comment_id` names the prompt, or if the prompt is from
  an earlier release. A change that succeeded has no `result_comment_id`. Its result is in
  `change_comment_id`. If that comment could not be edited at the end, the result is in a later
  comment with the same run ID, and the registry does not record which one. Take the outcome
  from `status` and the folder rows, never from a comment. A confirmed change that stopped
  before its dispatch keeps `approved` in its folder row and has no `execution_id`.
  `notice#<digest>/meta` rows hold skipped notices and the latest preview results. Such a row expires
  with the newest run that wrote to it. This does not extend any run, and a notice in it is ignored
  once its own run has expired.
* For `gitops/pr_machine.py`, change the command prefix to `cf` in the openci-cf
  adapter. Match numeric `command_comment_id` exactly, with
  `notification_target.type=github_pr` and PR number. A destroy plan uses
  `action=plan_destroy`. Pipeline intents carry `pipeline_step`. Confirmation
  carries no such field and adds `pipeline`, `step_index`, `step_count` on
  success. An automatic preview has no `command_comment_id`. It carries
  `trigger_event` with `opened` or `synchronize`. In the confirmation prompt,
  parse the fenced JSON fields `intent_id`, `confirm_token`,
  `expires_at`, `pipeline` and `step`. The block is under **Confirmation details**, is the
  only JSON block in the comment and stays there when the comment later shows the result.
  A comment that replaces the prompt has no JSON block.
  Match `consumer` on the intent to know whether the token was used. Confirm only after reading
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
  arbitrary artifact API, GitHub App installer or live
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
