#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .build
export TMPDIR="$PWD/.build" AWS_EC2_METADATA_DISABLED=true
export PIP_CACHE_DIR="$TMPDIR/pip" UV_CACHE_DIR="$TMPDIR/uv"
export AWS_DEFAULT_REGION=us-east-1
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
unset AWS_PROFILE AWS_DEFAULT_PROFILE
python -m pytest -q
work=$(mktemp -d "$TMPDIR/check.XXXXXX")
python -m build --no-isolation --outdir "$work/dist"
if command -v uv >/dev/null; then
    uv venv --python "$(command -v python)" "$work/install"
    uv pip install --python "$work/install/bin/python" "$work"/dist/*.whl
else
    python -m venv "$work/install"
    "$work/install/bin/python" -m pip install "$work"/dist/*.whl
fi
(
    cd "$work"
    unset PYTHONPATH
    export PATH="$work/install/bin:$PATH"
    export OPENCI_CF_DB="$work/check.sqlite"
    openci-cf --help >/dev/null
    python -m openci_cf history | grep -Fx '[]'
    python "$OLDPWD/tests/installed_smoke.py"
    python -c 'from openci_cf.publisher import read_cloudformation_result, run_cloudformation'
    if env -i PATH="$PATH" METHOD=destroy EXECUTION_ID=smoke CFN_DEADLINE=0 \
        CFN_STACK_NAME=test CFN_REGION=us-east-1 TARGET_AWS_ACCOUNT=123456789012 \
        openci-cf-worker > worker.log; then
        echo "unexpected worker success" >&2
        exit 1
    fi
    grep -F 'CONFIG0_CLOUDFORMATION_RESULT=' worker.log | grep -F 'deadline reached'
)
mkdir -p dist
cp "$work"/dist/* dist/
echo "Verified distributions in dist/"
