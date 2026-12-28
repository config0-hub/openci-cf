#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .build dist
export TMPDIR="$PWD/.build" PIP_CACHE_DIR="$PWD/.build/pip"
stage=$(mktemp -d "$TMPDIR/lambda.XXXXXX")
python -m pip install --disable-pip-version-check --no-compile --only-binary=:all: \
    --target "$stage" --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 \
    dist/openci_cf-*.whl
install -m755 "${SOPS_BIN:-$(command -v sops)}" "$stage/sops"
echo "5488e32bc471de7982ad895dd054bbab3ab91c417a118426134551e9626e4e85  $stage/sops" | sha256sum --check -
python - "$stage" <<'PY'
from pathlib import Path
import sys,zipfile
root=Path(sys.argv[1])
assert (root/'sops').read_bytes()[:4]==b'\x7fELF'
with zipfile.ZipFile("dist/hosted.zip","w",zipfile.ZIP_DEFLATED) as out:
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out.write(path,path.relative_to(root))
with zipfile.ZipFile("dist/hosted.zip") as archive:
    assert archive.testzip() is None
    assert sum(f.file_size for f in archive.infolist()) < 250*1024*1024
    assert archive.getinfo("sops").external_attr >> 16 & 0o111
    for module in ("ingress","workflow","runner"):
        assert f"openci_cf/hosted/{module}.py" in archive.namelist()
    assert not any(".rexhub" in f for f in archive.namelist())
PY
(
 cd "$stage"
 PYTHONDONTWRITEBYTECODE=1 python -c 'from openci_cf.hosted import ingress, workflow'
 ./sops --version --disable-version-check
)
