---
name: openci-cf-pipeline
description: Trace hosted openci-cf plans, drift checks, PR approvals and reverse-order stack deletion in code and offline tests.
---

# Follow a hosted openci-cf pipeline

Start with `docs/HOSTED.md`. GitOps requires an existing aws-execution-engine and records runs in DynamoDB.
The CLI in `README.md` keeps a separate SQLite journal. Use one writer per stack.

Follow `tests/test_hosted.py` alongside `src/openci_cf/hosted/`.

1. In `test_api_and_pr_lifecycle`, trace `cf plan pipeline demo` from `ingress.py` to `workflow.py`.
   The IAM API accepts plan, report and drift. Apply and destroy require a current PR plan.
2. Follow `runner.py` into `src/openci_cf/cloudformation.py`. A live plan can write a change set
   and reserve a stack name. Apply rechecks the saved change set before execution.
   `Stack.drift` reports native drift without repairing it.
3. Use `test_gates` and `test_after_grace_head_recheck` to follow `gates.checked_plan` and `gates.authorize`.
   Confirmation consumes the token once. After the wait, `workflow.submit` rechecks the PR head,
   required approval and plan before dispatch.
4. In `test_two_checkpoint_pipeline_and_reverse_delete`, all folders must preview successfully.
   Confirm one folder at a time and replan the whole pipeline before the next step.
   `gates.selection` reverses the order for destroy. `cf plan --destroy` records an inventory.
   The runner rechecks the stack ARN and inventory before deletion.

With Python 3.12 and `requirements-ci.txt` installed, run `python -m pytest -q tests/test_hosted.py` offline.
Get user approval before live actions or git pushes.
