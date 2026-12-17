#!/bin/bash
# Update all Lambda functions with the latest code package.
# Usage: bash scripts/update_lambdas.sh [--env dev] [--region us-east-1] [--bucket wwii-pipeline-deploy]

set -e

ENV="${1:-dev}"
REGION="${2:-us-east-1}"
BUCKET="${3:-wwii-pipeline-deploy}"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

cd "$PROJECT_DIR"

echo "=== Building Lambda package ==="
rm -rf lambda_package lambda-code.zip
# Pass 1: install everything (pure-Python deps resolve normally).
pip install -r requirements-lambda.txt -t lambda_package/ -q
# Pass 2: OVERLAY Lambda-runtime-correct binary wheels for packages with NATIVE extensions.
# The Lambda runtime is Linux x86_64 / CPython 3.12; a wheel built for the BUILD host (e.g. a
# different arch or glibc) fails at import time — this is what broke the validation backstop:
# jsonschema -> referencing -> rpds, where rpds ships a compiled .so and the wrong-platform wheel
# raised "ModuleNotFoundError: No module named 'rpds.rpds'" on every invocation. Force the
# manylinux2014 x86_64 / cp312 wheels so native extensions match the runtime.
pip install -r requirements-lambda.txt -t lambda_package/ -q \
  --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 \
  --only-binary=:all: --upgrade
# prompts/: the OCR merge Lambda renders prompts (book_metadata) - load_prompt reads them locally
# archive/ (retired code, archive/README.md) is deliberately not packaged
cp -r src/ lambda_handlers/ prompts/ config.yaml lambda_package/
# The dedup detectors live in src/dedup/ (copied above). The metrics API's handler is a script.
mkdir -p lambda_package/scripts
cp scripts/__init__.py scripts/view_metrics.py lambda_package/scripts/
rm -rf lambda_package/scripts/archive  # defensive: retired scripts never ship
# Every packaged Lambda's handler module must be in the package (a missing one fails every call
# with Runtime.ImportModuleError): hard stop before anything is uploaded.
python3 scripts/lambda_targets.py check-handlers --env "$ENV" --region "$REGION" \
  --package lambda_package \
  || { echo "  ✗ a Lambda handler is missing from the package (see above) - nothing deployed"; exit 1; }
# Scan Lambda dependencies for vulnerabilities
if command -v trivy &>/dev/null; then
  trivy fs lambda_package/ --severity HIGH,CRITICAL --exit-code 0 2>&1 | tail -5
fi
cd lambda_package
zip -r ../lambda-code.zip . -x "*.pyc" "*__pycache__*" > /dev/null
cd "$PROJECT_DIR"
rm -rf lambda_package

echo "=== Uploading to S3 ==="
aws s3 cp lambda-code.zip "s3://${BUCKET}/lambda/code.zip" --region "$REGION"

echo "=== Updating Lambda functions ==="
# Compute the validation fingerprint (schemas + guard + stats catcher) so the s3-validation-backstop
# Lambda can advertise which validation code it is running — the deploy preflight compares this to
# repo-HEAD to catch a stale backstop.
VALIDATION_FP="$(bash scripts/validation_fingerprint.sh 2>/dev/null || echo unknown)"
# Every Lambda that runs the S3 code package, DISCOVERED (scripts/lambda_targets.py): a
# hand-kept list left five functions on their first package (credit-check among them).
TARGETS="$(python3 scripts/lambda_targets.py list --env "$ENV" --region "$REGION")" \
  || { echo "  ✗ could not list the Lambdas to update: $TARGETS"; exit 1; }
for fn in $TARGETS; do
  echo "  Updating ${fn}..."
  aws lambda update-function-code \
    --function-name "${fn}" \
    --s3-bucket "$BUCKET" \
    --s3-key lambda/code.zip \
    --region "$REGION" \
    --no-cli-pager > /dev/null
done

# Proof: every packaged Lambda now runs the package just uploaded (its CodeSha256). Before the
# backstop's configuration stamp below: a configuration update while the code update is still in
# progress is refused (ResourceConflictException) and the stamp was dropped silently.
for fn in $TARGETS; do
  aws lambda wait function-updated --function-name "$fn" --region "$REGION" \
    || { echo "  ✗ ${fn} did not finish updating"; rm -f lambda-code.zip; exit 1; }
done
python3 scripts/lambda_targets.py verify --env "$ENV" --region "$REGION" --zip lambda-code.zip \
  || { echo "  ✗ a Lambda is not running the uploaded package (see above)"; rm -f lambda-code.zip; exit 1; }

# Stamp the validation fingerprint onto the backstop Lambda's env (best-effort; the function may
# not exist yet on a first deploy — the CFN sets a default).
aws lambda get-function --function-name "${ENV}-wwii-s3-validation-backstop" --region "$REGION" \
  --no-cli-pager >/dev/null 2>&1 && \
aws lambda update-function-configuration \
  --function-name "${ENV}-wwii-s3-validation-backstop" \
  --environment "Variables={VALIDATION_FINGERPRINT=${VALIDATION_FP},ENV_NAME=${ENV},S3_BUCKET=${ENV}-wwii-data-pipeline,NOTIFICATION_TOPIC_ARN=arn:aws:sns:${REGION}:$(aws sts get-caller-identity --query Account --output text 2>/dev/null):${ENV}-wwii-phase2-complete}" \
  --region "$REGION" --no-cli-pager >/dev/null 2>&1 || true

rm -f lambda-code.zip
echo "=== Done ==="
