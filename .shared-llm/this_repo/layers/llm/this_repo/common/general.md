# openci-cf reviews and executes AWS CloudFormation changes

The header's `just update` refers only to the llm-config-setup kit. In openci-tf it deploys.
Use the [local compose loop](.shared-llm/this_repo/README.md) to regenerate these files.

For GitOps, follow [the hosted setup](docs/HOSTED.md). It requires an existing aws-execution-engine.
`src/openci_cf/hosted/` handles PR commands and DynamoDB runs. [README.md](README.md) covers the separate CLI and its SQLite journal.
Use `openci-cf-pipeline` to trace plan, drift, approval and destroy from the controller to `src/openci_cf/cloudformation.py`.

A live plan writes a CloudFormation change set or reuses one. In GitOps, only a confirmed apply can execute it.
Destroy previews list resources. Confirmed destroy deletes the stack. Get user approval before live actions or git pushes.

With Python 3.12 and `requirements-ci.txt` installed, run `python -m pytest -q tests/test_hosted.py` offline.
`scripts/check.sh` runs all simulations and installed CLI smoke tests. Installing the wheel may need package index access.
