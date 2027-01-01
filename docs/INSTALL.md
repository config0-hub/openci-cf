# Manage the hosted openci-cf controller

These commands operate on **one real CloudFormation controller stack**. Use a trusted
checkout, a dedicated installation name and an authorized deployment session. Keep
a single operator during changes. The local CLI and target stacks are separate.

## Before deploying

1. Follow [hosted setup steps 1–2](HOSTED.md#operator-installation). Supply an existing
   aws-execution-engine, private deployment bucket in its Region, engine buckets,
   key and job ARNs, registration secret and matching prospective target role ARNs.
   Leave mutations disabled. Keep one writer per target stack.
2. Use Linux x86_64, Git, tar, just, a recent AWS CLI v2 supporting
   `s3api put-object --if-none-match`, and the [Python 3.12 build environment](HOSTED.md#build-and-verify-offline)
   with SOPS 3.9.4 on PATH or an absolute `SOPS_BIN`. Run the offline checks first.
   `python -m pytest -q tests/test_install.py` exercises the recipes against a simulated
   AWS CLI. Without just it tests the controller script directly.
3. Outside the checkout, prepare a trusted JSON object with exactly the ten string
   parameters of [hosted.yaml](../infra/hosted.yaml). Use a **new immutable CodeKey**
   on every deployment. Supply only references here. Keep registration contents,
   GitHub tokens, webhook secrets and external IDs in their existing secure locations.

```json
{
  "CodeBucket": "<private deployment bucket>",
  "CodeKey": "<unused ZIP key>",
  "RegistrationSecretArn": "<registration secret ARN>",
  "PackageBucket": "<engine package bucket>",
  "DoneBucket": "<engine results bucket>",
  "SopsKeyArn": "<engine KMS key ARN>",
  "EngineInitArn": "<engine init Lambda ARN>",
  "EngineCodeBuildArn": "<engine CodeBuild workflow ARN>",
  "PreviewRoleArn": "<registered preview role ARN>",
  "ExecuteRoleArn": "<registered execution role ARN>"
}
```

## Install or upgrade

Replace all examples. Use the same selectors throughout. The CLI honors your AWS
profile. Each command checks the installation account with STS and uses `AWS_REGION`
or, if unset, `AWS_DEFAULT_REGION`. For upgrades, pause webhook and API submissions,
drain controller and engine jobs and discard pending reviews first.

```bash
export AWS_PROFILE=my-operator AWS_REGION=eu-west-1 INSTALL_ACCOUNT=123456789012
export OPENCI_STACK=my-cf-controller OPENCI_PARAMETERS=/secure/controller.json
just install
just verify
```

Install builds committed HEAD in a temporary directory, uploads the fresh ZIP
without overwriting an object and creates or updates the controller with
`CAPABILITY_IAM`. It waits and verifies the result. If interrupted, inspect stack
events and the upload before retrying. An uploaded key stays used even if deployment fails.

Verify checks stack status, parameters and all five outputs against the stack
resources. It compares the S3 SHA-256 with the active ingress, controller and
finalizer Lambda packages. Install also checks against the local build. Record the
stack ARN, checksum and registry table. An older upload without SHA-256 needs a
fresh deployment for this check.

Complete [hosted steps 4–7](HOSTED.md#operator-installation) separately. Check
target role trust against `ControllerRoleArn`, restrict API callers, and configure
the GitHub issue comment webhook at `WebhookUrl` with JSON, TLS verification and
the registered HMAC secret. Add the pull request event only if you turn on
[automatic previews](HOSTED.md#automatic-previews). Exercise reads before enabling changes. Verify does
not exercise the webhook, permissions, engine or targets. Replan after upgrades.

### Upgrade to outcome-first results

This upgrade needs the new ZIP only. Template parameters, IAM roles and the GitHub token
stay the same.

* **Automatic previews stay off.** Existing webhooks and registration secrets behave as
  before. Read the [side effects](HOSTED.md#side-effects-to-accept-before-enabling) before
  you set `auto_preview`.
* **Comments have a new layout.** Result comments no longer contain the plan as JSON, and
  the "accepted" comment is edited when the run ends. A script that reads the plan from a
  comment must use the [registry rows](HOSTED.md#config0-facing-contract). The JSON block
  in the confirmation prompt keeps its fields.
* **Wording is stricter.** "No changes" needs an explicit answer from CloudFormation. An
  unread destroy inventory shows the stack status, not zero. Match on registry fields, not
  on comment text.
* **The unmerged apply warning starts empty.** It needs one verified apply after the
  upgrade for each stack.
* **Upgrade the console on operator machines too.** The registry fields it adds are
  optional, so older runs still open.

To go back, install the earlier commit under a new key and replan. Set `auto_preview` to
`false` first. The earlier version ignores pull request events.

### Upgrade to one comment for each change and folder checks

This upgrade needs the new ZIP only. Template parameters and IAM roles stay the same.

* **Folder checks need a token permission.** Add **Commit statuses: write** to the service's
  GitHub token to see a [check for each folder](HOSTED.md#folder-checks). Without it,
  previews and changes work as before and the "accepted" comment says that the status was
  not confirmed. Do not require a check in the branch rules before you have seen it on a
  pull request.
* **The confirmation prompt is edited.** It turns into the progress and the result of that
  change. A script that waits for a new comment with the result must read the
  [registry](HOSTED.md#config0-facing-contract). The JSON block keeps its fields. If GitHub
  does not accept an edit, the result is in
  [a new comment](HOSTED.md#where-to-find-the-result-of-a-change).
* **Open prompts keep working.** A prompt from the earlier version can still be confirmed
  until it expires. Its result is a new comment, and the old prompt stays as it was.
* **Upgrade the console on operator machines too.** The new registry fields are optional.

To go back, install the earlier commit under a new key and replan. Remove any required
folder check from the branch rules first, because the earlier version does not post it.

## Remove only this controller

Disable the webhook, stop API submissions and drain all runs. Reconcile uncertain
jobs and locks before removal. Save the table name and confirm the full stack ARN
from verification. Removal checks the product, resources and retention policies,
then requests native stack deletion by ARN and waits.

```bash
OPENCI_DELETE_STACK_ID='<exact controller stack ARN>' just uninstall
just verify-clean
```

Verify-clean checks only that the selected stack name is absent in this account
and Region. Access errors fail the check. The retained registry contains sensitive
history and locks. Reinstallation creates a new table without reconnecting it.
Keep the old records secure and reconcile ownership before resuming. The engine,
buckets, ZIPs, keys, secrets, external roles, GitHub webhook, service logs and
user stacks remain outside removal. Retire the webhook separately and check the
user resources independently. Target destruction requires its own reviewed request.
