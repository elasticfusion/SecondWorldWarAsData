#!/usr/bin/env bash
# Package the OpenSERP updater's CodeBuild source (buildspec.yml + update.py) and upload it where
# cloudformation/openserp_updater.yaml reads it. Run by every deploy path (deploy_all.sh).
# Usage: package.sh <template-bucket> <region>
set -euo pipefail
bucket="$1"
region="$2"
here="$(cd "$(dirname "$0")" && pwd)"
zip_path="$(mktemp --suffix=.zip)"
trap 'rm -f "$zip_path"' EXIT
python3 - "$here" "$zip_path" <<'PY'
import sys
import zipfile

here, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for name in ("buildspec.yml", "update.py"):
        z.write(f"{here}/{name}", name)
PY
aws s3 cp "$zip_path" "s3://$bucket/openserp-updater/source.zip" --region "$region" --only-show-errors
echo "  ✓ OpenSERP updater source uploaded (s3://$bucket/openserp-updater/source.zip)"
