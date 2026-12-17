#!/bin/bash
set -e

# --- Shared image helpers (used by both the main deploy and --ocr-standalone) ---
# De-duplicates the build->scan->push logic that was copy-pasted per image.

_ecr_logged_in=0
ecr_login() {  # $1 = ECR registry host
  [ "$_ecr_logged_in" = "1" ] && return 0
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$1"
  _ecr_logged_in=1
}

ensure_ecr_repo() {  # $1 = repo name
  aws ecr describe-repositories --repository-names "$1" --region "$REGION" >/dev/null 2>&1 || \
    aws ecr create-repository --repository-name "$1" --region "$REGION" --image-scanning-configuration scanOnPush=true --no-cli-pager >/dev/null
}

# trivy_scan <local_tag> <blocking>  — HIGH/CRITICAL, --ignore-unfixed.
# Handles podman (save->tar) vs docker transparently. blocking=1 aborts on findings;
# blocking=0 only warns (used for OCR images where a HIGH is tolerated).
# Returns 0 if OK/non-blocking, 1 only when blocking and findings exist.
trivy_scan() {
  local tag="$1" blocking="${2:-1}" rc=0
  if ! command -v trivy &>/dev/null; then
    echo "  Trivy: not installed (skipping scan for $tag)"
    return 0
  fi
  echo "  Scanning $tag for HIGH/CRITICAL vulnerabilities..."
  if command -v podman &>/dev/null && podman image exists "$tag:latest" 2>/dev/null; then
    local tar="/tmp/trivy-${tag//\//_}.tar"
    podman save "$tag:latest" -o "$tar" 2>/dev/null || true
    set +e; trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 --input "$tar" 2>&1 | tail -10; rc=${PIPESTATUS[0]}; set -e
    rm -f "$tar"
  else
    set +e; trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 "$tag:latest" 2>&1 | tail -10; rc=${PIPESTATUS[0]}; set -e
  fi
  if [ "$rc" -ne 0 ]; then
    if [ "$blocking" = "1" ]; then echo "  ✗ $tag: HIGH/CRITICAL vulnerabilities — aborting deploy"; return 1; fi
    echo "  ⚠ $tag: HIGH/CRITICAL vulnerabilities (non-blocking)"
  else
    echo "  Trivy $tag: OK"
  fi
  return 0
}

# build_scan_push <dockerfile|.> <local_tag> <repo_name> <full_image> <blocking>
# One place for the whole build->scan->push cycle. dockerfile "." = default Dockerfile.
build_scan_push() {
  local dockerfile="$1" tag="$2" repo="$3" image="$4" blocking="${5:-1}"
  ecr_login "${image%%/*}"
  ensure_ecr_repo "$repo"
  if [ "$dockerfile" = "." ]; then
    docker build --no-cache --progress=plain --build-arg GIT_SHA="$GIT_SHA" -t "$tag" .
  else
    docker build --no-cache --progress=plain --build-arg GIT_SHA="$GIT_SHA" -f "$dockerfile" -t "$tag" .
  fi
  trivy_scan "$tag" "$blocking" || exit 1
  docker tag "$tag:latest" "$image"
  docker tag "$tag:latest" "${image%:*}:$DEPLOY_TAG"
  docker push "$image"
  docker push "${image%:*}:$DEPLOY_TAG"  # the tag pin_image pins (unique to this run)
  note_built "$repo"
  echo "  Pushed: $image ($DEPLOY_TAG)"
}

# --- Deployed code must be committed (task 0.2, 2026-11-18) ---
# >>> deploy-version (tests/test_deploy_git_sha.py runs this block as-is)
# The pipeline image records the version it was built from (Dockerfile ARG GIT_SHA -> the
# `OBSERV pipeline.version sha=` line each phase logs first), so a run's logs name the code that
# ran. Version = <commit>+cfg-<first 8 hex of sha256(config.yaml)>: config.yaml is gitignored (local
# only, not pinned by the commit) but ships in the image and the Lambdas, so its content is named
# separately. An uncommitted or untracked file in any other path that ships (image, Lambdas, stacks)
# is a hard stop. tests/, docs/, logs/, tmp/ do not ship and do not block. Other gitignored files
# are invisible to git status; the only one under a deployed path today,
# config/equipment_aliases_learned.yaml, is excluded from the image by .dockerignore. The other images
# (chandra, paddle, video, clamav) declare no ARG GIT_SHA: docker warns the arg is unused and they
# carry no version.
# archive/ (retired code, archive/README.md) is deliberately absent: it ships in no image or Lambda zip.
DEPLOY_PATHS=(src scripts prompts search_queries config data ecs_modules lambda_handlers
              cloudformation ':(glob)*.py' ':(glob)requirements*.txt' ':(glob)Dockerfile*')
DEPLOY_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
stamp_version() {  # (re)compute GIT_SHA from HEAD_SHA + the current config.yaml
  local cfg
  cfg=$(sha256sum "$DEPLOY_ROOT/config.yaml" 2>/dev/null | cut -c1-8)
  [ -n "$cfg" ] || { echo "  ✗ $DEPLOY_ROOT/config.yaml is missing or unreadable. Hard stop."; exit 1; }
  GIT_SHA="${HEAD_SHA}+cfg-${cfg}"
  echo "  Version: $GIT_SHA"
}
require_committed_tree() {
  local dirty n
  git -C "$DEPLOY_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
    echo "  ✗ $DEPLOY_ROOT is not a git checkout - cannot tell which commit is deployed. Hard stop."; exit 1;
  }
  dirty=$(GIT_OPTIONAL_LOCKS=0 git -C "$DEPLOY_ROOT" status --porcelain --untracked-files=all -- "${DEPLOY_PATHS[@]}") || {
    echo "  ✗ git status failed - cannot verify the tree is committed. Hard stop."; exit 1;
  }
  if [ -n "$dirty" ]; then
    n=$(printf '%s\n' "$dirty" | wc -l)
    echo "  ✗ uncommitted changes in deployed paths - commit or stash them, then deploy again:"
    printf '%s\n' "$dirty" | head -20 | sed 's/^/      /'
    [ "$n" -gt 20 ] && echo "      ... and $((n - 20)) more"
    echo "    Hard stop (the image would not match the commit it reports)."; exit 1
  fi
  HEAD_SHA=$(git -C "$DEPLOY_ROOT" rev-parse --verify HEAD 2>/dev/null) || {
    echo "  ✗ no commit to deploy (git rev-parse HEAD failed). Hard stop."; exit 1;
  }
  echo "  Deploying commit $HEAD_SHA"
  stamp_version
}
# <<< deploy-version
require_committed_tree
cd "$DEPLOY_ROOT"  # every build below uses the tree that was just checked

# Images go to the stacks by digest (scripts/image_pin.sh). DEPLOY_TAG is unique to this run.
DEPLOY_TAG="deploy-$(date -u +%Y%m%dT%H%M%SZ)-${HEAD_SHA:0:12}"
source scripts/image_pin.sh
pin() { ensure_lifecycle "$1" && pin_image "$1"; }  # $1 = repo; prints the pinned uri

# --- OCR Standalone Mode ---
if [ "$1" = "--ocr-standalone" ]; then
    REGION="us-east-1"
    ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
    ECR_REPO="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
    CHANDRA_IMAGE="$ECR_REPO/wwii-chandra:latest"
    PADDLE_IMAGE="$ECR_REPO/wwii-paddle:latest"
    ENV="dev"
    TEMPLATE_BUCKET="wwii-pipeline-deploy"

    echo "=== OCR Standalone Deploy ==="
    echo "  Chandra image: $CHANDRA_IMAGE"
    echo "  Paddle image:  $PADDLE_IMAGE"
    echo ""

    if [ "${OCR_SKIP_BUILD:-0}" = "1" ]; then
        echo "=== 1. Skipping image build (OCR_SKIP_BUILD=1) ==="
        echo "  Using existing image: $CHANDRA_IMAGE"
    else
        echo "=== 1. Building Chandra image ==="
        # OCR images: Trivy non-blocking (a HIGH in the GPU/ML base is tolerated).
        build_scan_push Dockerfile.chandra wwii-chandra wwii-chandra "$CHANDRA_IMAGE" 0
    fi

    # --- Paddle (PP-StructureV3) table-recovery image ---
    # Built/pushed alongside Chandra. Skip with PADDLE_SKIP_BUILD=1 (e.g. to
    # deploy only Chandra). The CFN Paddle job def is created only when
    # PaddleImageUri is passed (below), so an empty build is never referenced.
    if [ "${PADDLE_SKIP_BUILD:-0}" = "1" ]; then
        echo "=== 1b. Skipping Paddle image build (PADDLE_SKIP_BUILD=1) ==="
        echo "  Using existing image: $PADDLE_IMAGE"
    else
        echo "=== 1b. Building Paddle (PP-StructureV3) image ==="
        build_scan_push Dockerfile.paddle wwii-paddle wwii-paddle "$PADDLE_IMAGE" 0
    fi

    CHANDRA_IMAGE=$(pin wwii-chandra) || exit 1
    PADDLE_IMAGE=$(pin wwii-paddle) || exit 1
    echo ""
    echo "=== 2. Validating CloudFormation ==="
    set +e
    cfn-lint cloudformation/ocr.yaml
    CFN_EXIT=$?
    set -e
    if [ $CFN_EXIT -eq 0 ] || [ $CFN_EXIT -eq 4 ]; then
        echo "  OK (exit $CFN_EXIT)"
    else
        echo "  ✗ cfn-lint failed (exit $CFN_EXIT)"
        exit 1
    fi

    echo ""
    echo "=== 3. Deploying OCR stack ==="
    # Read subnet and SG from SSM (set by network stack). The network stack now
    # guarantees PrivateSubnet1/2 are BOTH in GPU-capable AZs (deploy-time GPU
    # probe -> GpuAz1/GpuAz2), so the OCR Batch CE uses those 2 canonical subnets —
    # the SAME 2 subnets that carry Fargate + the (ECS/ECR/...) interface endpoints.
    # This retires the old g5-only 6-subnet probe that mis-aligned OCR subnets with
    # the endpoints (root cause of the OCR RUNNABLE stall).
    SG=$(aws ssm get-parameter --name "/${ENV}-wwii-pipeline/LambdaSGId" --query Parameter.Value --output text --region $REGION)

    GPU_SUBNETS=""
    for i in 1 2; do
        SUBNET=$(aws ssm get-parameter --name "/${ENV}-wwii-pipeline/PrivateSubnet${i}Id" --query Parameter.Value --output text --region $REGION 2>/dev/null) || continue
        GPU_SUBNETS="${GPU_SUBNETS:+$GPU_SUBNETS,}$SUBNET"
    done

    if [ -z "$GPU_SUBNETS" ]; then
        echo "  ❌ No private subnets from network stack. Cannot deploy OCR."
        exit 1
    fi
    echo "  OCR Batch CE subnets (GPU-capable, endpoint-aligned): $GPU_SUBNETS"

    aws s3 cp cloudformation/ocr.yaml s3://$TEMPLATE_BUCKET/cloudformation/ocr.yaml --region $REGION

    STACK_NAME="wwii-ocr-${ENV}"
    STACK_STATUS=$(aws cloudformation describe-stacks --stack-name $STACK_NAME --region $REGION --query "Stacks[0].StackStatus" --output text 2>/dev/null || echo "DOES_NOT_EXIST")

    if [ "$STACK_STATUS" = "DOES_NOT_EXIST" ]; then
        ACTION="create-stack"
    else
        ACTION="update-stack"
    fi

    set +e
    aws cloudformation $ACTION \
        --stack-name $STACK_NAME \
        --template-url "https://${TEMPLATE_BUCKET}.s3.amazonaws.com/cloudformation/ocr.yaml" \
        --parameters \
            ParameterKey=EnvironmentName,ParameterValue=$ENV \
            ParameterKey=PrivateSubnetIds,ParameterValue=\"$GPU_SUBNETS\" \
            ParameterKey=SecurityGroupId,ParameterValue=$SG \
            ParameterKey=ChandraImageUri,ParameterValue=$CHANDRA_IMAGE \
            ParameterKey=PaddleImageUri,ParameterValue=$PADDLE_IMAGE \
            ParameterKey=ComputeType,ParameterValue=${OCR_COMPUTE_TYPE:-EC2} \
        --capabilities CAPABILITY_NAMED_IAM \
        --region $REGION \
        --no-cli-pager
    CF_EXIT=$?
    set -e

    if [ $CF_EXIT -ne 0 ]; then
        echo "  (No changes to deploy, or error above)"
    else
        echo "  Waiting for stack..."
        aws cloudformation wait stack-${ACTION%%-stack}-complete --stack-name $STACK_NAME --region $REGION 2>/dev/null || \
            aws cloudformation wait stack-update-complete --stack-name $STACK_NAME --region $REGION 2>/dev/null || true
        echo "  Stack status: $(aws cloudformation describe-stacks --stack-name $STACK_NAME --region $REGION --query 'Stacks[0].StackStatus' --output text)"
    fi
    _pins=("ChandraImageUri=$CHANDRA_IMAGE" "PaddleImageUri=$PADDLE_IMAGE")
    verify_stack_images "$STACK_NAME" "${_pins[@]}" || exit 1
    mark_live "$ENV" "${_pins[@]#*=}" || exit 1

    echo ""
    echo "=== OCR Deploy Complete ==="
    echo ""
    echo "Submit jobs with:"
    echo "  python3 scripts/submit_ocr_job.py s3://dev-wwii-data-pipeline/source/MyBook.pdf --wait"
    echo ""
    echo "  Options:"
    echo "    --chunk-size 25     Pages per parallel job (default 50)"
    echo "    --page-range 1-10   Process specific pages only"
    echo "    --wait              Block until done, then merge output"
    exit 0
fi

REGION="us-east-1"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CLUSTER="dev-wwii-pipeline"
ECR_REPO="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
PIPELINE_IMAGE="$ECR_REPO/wwii-pipeline:latest"
OPENSERP_IMAGE="$ECR_REPO/wwii-openserp:latest"
VIDEO_IMAGE="$ECR_REPO/wwii-video:latest"
AV_IMAGE="$ECR_REPO/wwii-clamav:latest"
TEMPLATE_BUCKET="wwii-pipeline-deploy"
ENV="dev"
EMAIL="dchristian@cirrusnine.com"
# >>> dedup-auth (task 0.5; tests/test_deploy_dedup_auth.py runs this block as-is)
# The dedup review UI's login lives ONLY in Secrets Manager (${ENV}-wwii-pipeline/dedup-auth). There
# is no fallback value: a missing or empty secret stops the deploy before anything is built, and the
# value never appears on a command line (it reaches the Lambda through a 0600 temp file).
DEDUP_AUTH_SECRET="${ENV}-wwii-pipeline/dedup-auth"
read_dedup_auth() {  # prints the secret value; hard stop if it is missing or empty
  local v err
  err=$(umask 077 && mktemp)
  v=$(aws secretsmanager get-secret-value --secret-id "$DEDUP_AUTH_SECRET" \
        --query SecretString --output text --region "$REGION" 2>"$err") || v=""
  if [ -z "$v" ] || [ "$v" = "None" ]; then
    # the AWS error (never the value) says whether it is missing, denied or a credentials problem
    [ -s "$err" ] && sed 's/^/    aws: /' "$err" | head -3 >&2
    rm -f "$err"
    echo "  ✗ Secrets Manager secret $DEDUP_AUTH_SECRET is missing or empty - create it" >&2
    echo "    (aws secretsmanager create-secret --name $DEDUP_AUTH_SECRET --secret-string 'user:password')" >&2
    echo "    then deploy again. Hard stop." >&2
    exit 1
  fi
  rm -f "$err"
  printf '%s' "$v"
}
require_dedup_auth() {
  read_dedup_auth >/dev/null
  echo "  ✓ dedup UI login found in Secrets Manager ($DEDUP_AUTH_SECRET)"
}
push_dedup_auth() {  # CloudFormation resolves the secret only when the function changes; push it
  # NOTE: --environment REPLACES the function's whole environment. ${ENV}-wwii-dedup-auth has only
  # AUTH_TOKEN (cloudformation/compute.yaml); a new variable there must be added here too.
  local tmp v
  v=$(read_dedup_auth) || exit 1
  tmp=$(umask 077 && mktemp)
  DEDUP_AUTH_TMP="$tmp"  # the temp holds the login: removed on Ctrl-C / kill / exit too
  trap 'rm -f "${DEDUP_AUTH_TMP:-}"' EXIT
  trap 'rm -f "${DEDUP_AUTH_TMP:-}"; exit 130' INT TERM HUP
  printf '%s' "$v" | python3 -c 'import json,sys; print(json.dumps({"Variables": {"AUTH_TOKEN": sys.stdin.read()}}))' > "$tmp" \
    || { rm -f "$tmp"; echo "  ✗ could not prepare the dedup UI login. Hard stop."; exit 1; }
  aws lambda update-function-configuration --function-name "${ENV}-wwii-dedup-auth" \
      --environment "file://$tmp" --region "$REGION" --no-cli-pager > /dev/null \
    || { rm -f "$tmp"; echo "  ✗ updating ${ENV}-wwii-dedup-auth failed. Hard stop."; exit 1; }
  rm -f "$tmp"
  DEDUP_AUTH_TMP=""
  trap - EXIT INT TERM HUP
  echo "  Auth updated"
}
# <<< dedup-auth
require_dedup_auth

# Start-of-deploy epoch (minus a 120s skew margin) for the post-push image-freshness assertion —
# the pipeline image MUST be pushed AFTER this, else a silent no-push left a stale image deployed.
DEPLOY_START_EPOCH=$(( $(date +%s) - 120 ))

# Preflight: warn (or fail, if STRICT_COMPONENTS=1) when vendored components/base images are
# stale vs upstream — catches the kind of drift that broke OpenSERP (78 commits behind).
# Set COMPONENT_UPGRADE_PROMPT=1 to be interactively offered a submodule upgrade when one is behind
# (TTY only; Enter = skip; stages the new gitlink for you to review+commit — never auto-pulls).
if [ "${SKIP_COMPONENT_CHECK:-0}" != "1" ]; then
  if [ "${STRICT_COMPONENTS:-0}" = "1" ]; then
    bash "$(dirname "$0")/check_component_versions.sh" --strict || {
      echo "Component check failed (STRICT_COMPONENTS=1) — update stale components or set SKIP_COMPONENT_CHECK=1."; exit 1;
    }
  else
    bash "$(dirname "$0")/check_component_versions.sh" || true
  fi
fi

# Phase-2 batch mode: BATCH_PHASE2=true|false sets it; unset keeps the LIVE value (never silently
# reverts to the template default on redeploy). Anything else is a hard stop. Validated EARLY (fail
# fast, before the build/test minutes) and then UNSET: it is a deploy input, and left exported it
# leaks into the QA pytest run, where env-sensitive tests (test_batch_routing_guard) abort the deploy.
BATCH_ARG=""
case "${BATCH_PHASE2:-}" in
    "")         echo "  BATCH_PHASE2 unset → keeping the live Phase-2 batch mode" ;;
    true|false) BATCH_ARG="--batch-phase2 $BATCH_PHASE2"; echo "  BATCH_PHASE2=$BATCH_PHASE2 → Phase-2 batch mode will be set" ;;
    *)          echo "  ✗ BATCH_PHASE2='$BATCH_PHASE2' invalid (expected true|false) — hard stop"; exit 1 ;;
esac
unset BATCH_PHASE2 BATCH_PHASE3  # BATCH_PHASE3 is not a deploy input; same QA leak shape

echo "=== 0. Select config profile ==="
echo "  1) balanced          — batch extraction, live enrichment (default)"
echo "  2) cost-optimized    — no OpenSERP for supplemental, no map image downloads"
echo "  3) performance       — live (non-batch) Phase 2, max concurrency, fastest"
echo "  4) review-all-data   — force reprocess everything (expensive)"
echo "  5) keep current      — don't change config.yaml"
echo "     (1-4 set EVERY profile-managed key — see config/profiles/ — overwriting local tuning"
echo "      of those keys; a backup + the full change list are printed. Use 5 to keep tuning.)"
# Non-interactive safe: honor DEPLOY_PROFILE env; else prompt only if a TTY is attached; else
# HARD-FAIL (a silent default in a piped/CI run is how a deploy half-runs undetected).
if [ -n "${DEPLOY_PROFILE:-}" ]; then
    profile_choice="$DEPLOY_PROFILE"; echo "  Profile (env DEPLOY_PROFILE): $profile_choice"
elif [ -t 0 ]; then
    read -p "  Profile [1-5, default=5]: " -r profile_choice
else
    echo "  ✗ No TTY and DEPLOY_PROFILE unset — refusing to guess a config profile in a"
    echo "    non-interactive deploy (set DEPLOY_PROFILE=1..5). Hard stop."; exit 1
fi
# Profiles are OVERLAYS (config/profiles/<name>.yaml) deep-merged onto config.yaml — never a full
# copy (the old `cp config.<p>.yaml config.yaml && echo` silently no-op'd when the file was absent,
# since set -e ignores a failure inside an && list, and a present copy was 84+ keys stale).
# apply_config_profile.py fails loud on a missing overlay or a stale key; any failure stops here.
_apply_profile() {
    # Runs BEFORE the later `cd`/venv activation: resolve the repo root and use the venv's Python
    # (PyYAML) explicitly; the script defaults to absolute repo-root paths.
    local root py
    root="$(cd "$(dirname "$0")/.." && pwd)"
    py="$root/.venv/bin/python"; [ -x "$py" ] || py=python3
    "$py" "$root/scripts/apply_config_profile.py" "$1" || {
        echo "  ✗ config profile '$1' failed — deploy aborted (config.yaml unchanged)."; exit 1;
    }
    stamp_version  # the profile rewrote config.yaml: the version names the new content
}
case "${profile_choice:-5}" in
    1) _apply_profile balanced ;;
    2) _apply_profile cost-optimized ;;
    3) _apply_profile performance-optimized ;;
    4) echo "  (WARNING: review-all-data is expensive)"; _apply_profile review-all-data ;;
    5) echo "  → keeping current config.yaml" ;;
    *) echo "  ✗ unknown profile choice '$profile_choice' (expected 1-5) — deploy aborted."; exit 1 ;;
esac
echo ""

echo "=== 1. Stopping running tasks ==="
TASKS=$(aws ecs list-tasks --cluster $CLUSTER --region $REGION --query "taskArns[]" --output text 2>/dev/null)
if [ -n "$TASKS" ] && [ "$TASKS" != "None" ]; then
    echo "  WARNING: Running tasks detected!"
    echo "  Stopping them will lose any in-progress batch results."
    echo "  Tasks: $TASKS"
    # Non-interactive safe: DEPLOY_STOP_TASKS=yes authorizes; TTY prompts; else HARD-FAIL (do NOT
    # silently abort AFTER the QA/build steps may have mutated state — and do NOT silently proceed).
    if [ "${DEPLOY_STOP_TASKS:-}" = "yes" ]; then
        confirm="y"; echo "  (DEPLOY_STOP_TASKS=yes — stopping)"
    elif [ -t 0 ]; then
        read -p "  Continue? (y/N) " -r confirm
    else
        echo "  ✗ No TTY and DEPLOY_STOP_TASKS unset — a task is running and this deploy would need"
        echo "    to stop it. Refusing to decide non-interactively (set DEPLOY_STOP_TASKS=yes to"
        echo "    authorize, or wait for the task). Hard stop."; exit 1
    fi
    if [ "$confirm" != "y" ]; then
        echo "  Aborted. Wait for tasks to finish."
        exit 1
    fi
    for task in $TASKS; do
        aws ecs stop-task --cluster $CLUSTER --task $task --region $REGION --no-cli-pager > /dev/null \
            || { echo "  ✗ stop-task failed for $task — hard stop"; exit 1; }
        echo "  Stopped: ${task##*/}"
    done
fi
echo "  Done"

echo ""
echo "=== 2. Clearing locks ==="
aws s3 rm s3://dev-wwii-data-pipeline/locks/ --recursive --region $REGION 2>/dev/null || true
# Clear DynamoDB locks
for key in "lock#dev-wwii-phase1-parse" "lock#dev-wwii-phase2-extract" "lock#dev-wwii-phase3-enrich"; do
    aws dynamodb delete-item --table-name dev-wwii-api-cache --key "{\"cache_key\":{\"S\":\"$key\"}}" --region $REGION 2>/dev/null || true
done
echo "  Done"

echo ""
echo "=== 3. Running QA checks ==="
cd "$(dirname "$0")/.."
source .venv/bin/activate
python3 -c "import ast; ast.parse(open('ecs_entrypoint.py').read()); ast.parse(open('src/utils/batch_api.py').read()); print('  Syntax OK')"
python3 -c "
import yaml, json, sys
from pathlib import Path

REQUIRED = ['events', 'people', 'places', 'dates',
            'equipment_extract_broad', 'equipment_refine',
            'equipment_vision', 'equipment_urls', 'equipment_enrichment',
            'weather_batch', 'casualties', 'logistics',
            'supplemental', 'people_groups', 'biography',
            'map_search', 'map_vision', 'license_check',
            'isbn_lookup', 'author_death_date', 'publication_search',
            'bibliography_verify', 'bibliography_alt_title', 'nara_identify',
            'nara_verify', 'equipment_disambiguation',
            'language_detect', 'source_section', 'translation', 'book_metadata']
errors = []
for name in REQUIRED:
    p = Path(f'prompts/{name}.yaml')
    if not p.exists():
        errors.append(f'MISSING: prompts/{name}.yaml')
        continue
    data = yaml.safe_load(p.read_text())
    if not data.get('prompt_template'):
        errors.append(f'NO prompt_template: {p}')
    schema = data.get('schema')
    if schema:
        # Verify schema parses as JSON (only if present)
        try:
            json.loads(schema)
        except (json.JSONDecodeError, TypeError) as e:
            errors.append(f'INVALID schema JSON in {p}: {e}')
if errors:
    print('  ✗ Prompt validation failed:')
    for e in errors:
        print(f'    {e}')
    sys.exit(1)
print(f'  Prompts OK ({len(REQUIRED)} validated)')
" || { echo "  ✗ Prompt check failed — aborting deploy"; exit 1; }
# Hard stop if a prompt's {schema} EXAMPLE drifts from the authoritative output schema (a prompt
# that tells the model to emit a field the validator would reject, or that omits a new required
# shape). Fail-closed: a misalignment aborts the deploy.
python3 scripts/check_prompt_schema_alignment.py || { echo "  ✗ Prompt↔schema alignment check failed — aborting deploy"; exit 1; }
python3 -c "
import yaml, sys
from pathlib import Path

REQUIRED = ['people', 'equipment', 'events', 'bibliography', 'maps', 'nara', 'people_groups', 'places']
errors = []
for name in REQUIRED:
    p = Path(f'search_queries/{name}.yaml')
    if not p.exists():
        errors.append(f'MISSING: search_queries/{name}.yaml')
        continue
    data = yaml.safe_load(p.read_text())
    if not isinstance(data, dict) or not data:
        errors.append(f'EMPTY/INVALID: {p}')
if errors:
    print('  ✗ Search query validation failed:')
    for e in errors:
        print(f'    {e}')
    sys.exit(1)
print(f'  Search queries OK ({len(REQUIRED)} validated)')
" || { echo "  ✗ Search query check failed — aborting deploy"; exit 1; }
# The tests run as CI and scripts/gate.sh run them: against config.yaml.example (gate.sh swaps the
# deployed config.yaml out and always restores it) and without the operator's AWS credentials. With
# the deployed config (credit gating on) and the credentials, credit-gate and Grok-client tests reach
# the real dev spend counter and fail the deploy.
env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
  -u AWS_CREDENTIAL_EXPIRATION \
  bash scripts/gate.sh --tests-only || { echo "  ✗ Tests failed — aborting deploy"; exit 1; }
# Hard stop if the stored data has not had a breaking schema step of this code (owner 2026-11-25,
# D2-4): the release script must upgrade it first. One S3 read; passes while no step is breaking.
python3 scripts/schema_upgrade.py check --env "$ENV" --region "$REGION" || { echo "  ✗ Breaking schema step(s) not yet applied to the stored data — run scripts/schema_upgrade.py (dry run, then --apply), then deploy"; exit 1; }

echo ""
echo "=== 3b. Security checks ==="
# Dockerfile linting. "Installed but cannot run" is its own failure, never "warnings": until
# 2026-12-12 a non-executable /usr/local/bin/hadolint printed "warnings (non-blocking)" on every
# deploy and nothing was ever linted. Findings stay non-blocking (counted).
if command -v hadolint &>/dev/null; then
  if ! hadolint --version >/dev/null 2>&1; then
    echo "  ✗ Hadolint is installed ($(command -v hadolint)) but cannot run - fix its permissions"
    echo "    (chmod +x) or install the release pinned in .github/workflows/lint.yml into ~/.local/bin"
  else
    # `|| true` and if/fi: under `set -e` a finding (hadolint exits non-zero) or a missing glob
    # match must not end the deploy silently - findings are reported, never fatal
    hl_out=$(for f in Dockerfile Dockerfile.*; do
      if [ -f "$f" ]; then hadolint --no-color "$f" || true; fi
    done 2>&1) || true
    hl_n=$(printf '%s\n' "$hl_out" | grep -c ' DL[0-9]' || true)
    if [ "$hl_n" = 0 ]; then echo "  Hadolint: OK"; else
      echo "  Hadolint: $hl_n finding(s) (non-blocking):"; printf '%s\n' "$hl_out" | head -10 | sed 's/^/    /'
    fi
  fi
else
  echo "  Hadolint: not installed (skipping) - install the release pinned in .github/workflows/lint.yml"
fi
# CloudFormation linting (non-blocking). "Cannot run" is said, never "OK": until 2026-12-12 a
# broken cfn-lint (ModuleNotFoundError) printed its traceback, then "cfn-lint: OK" (| head ate the
# exit status).
if command -v cfn-lint &>/dev/null; then
  if ! cfn-lint --version >/dev/null 2>&1; then
    echo "  ✗ cfn-lint is installed ($(command -v cfn-lint)) but cannot run - reinstall it"
    echo "    (pipx install cfn-lint, or pip install --user cfn-lint)"
  else
    cfn_out=$(cfn-lint cloudformation/*.yaml 2>&1) && cfn_rc=0 || cfn_rc=$?  # set -e safe
    if [ "$cfn_rc" = 0 ]; then echo "  cfn-lint: OK"; else
      echo "  cfn-lint: findings (non-blocking, exit $cfn_rc):"; printf '%s\n' "$cfn_out" | head -10 | sed 's/^/    /'
    fi
  fi
else
  echo "  cfn-lint: not installed (skipping)"
fi
# CloudFormation security
if command -v cfn_nag_scan &>/dev/null; then
  cfn_nag_scan --input-path cloudformation/ 2>&1 | grep -E "FAIL|WARN" | head -10
  echo "  cfn-nag: done"
else
  echo "  cfn-nag: not installed (skipping)"
fi
# Secrets scanning: the working tree against .gitleaks.toml (default rules + allowlisted data
# paths; known false positives by fingerprint in .gitleaksignore). Required: until 2026-12-12 the
# config had no rules, so "no secrets found" was printed whatever the tree held.
if command -v gitleaks &>/dev/null; then
  gitleaks dir . --config .gitleaks.toml --redact --no-banner 2>&1 | tail -3 \
    && [ "${PIPESTATUS[0]}" = 0 ] && echo "  Gitleaks: OK (no secrets found)" \
    || { echo "  ✗ Gitleaks found potential secrets (or could not run) — aborting deploy"; exit 1; }
else
  echo "  ✗ gitleaks is not installed — aborting deploy (install the release pinned in"
  echo "    .github/workflows/lint.yml, checksum-verified, into ~/.local/bin)"; exit 1
fi

echo ""
echo "=== 4. Building and pushing container ==="
if command -v trivy &>/dev/null; then
  # Trivy VERSION CHECK (owner 2026-10-30): the image scanner engine must be reasonably current —
  # a stale engine misses newer detection logic even though the vuln DB auto-updates. Report the
  # current-vs-latest explicitly. Default: loud WARN (a GitHub-API hiccup must not block a deploy).
  # STRICT_TRIVY_VERSION=1 turns a confirmed out-of-date engine into a HARD STOP.
  TRIVY_CURRENT=$(trivy --version 2>/dev/null | head -1 | grep -oP '\d+\.\d+\.\d+') || true  # grep no-match must not trip set -e
  TRIVY_LATEST=$(curl -sf https://api.github.com/repos/aquasecurity/trivy/releases/latest | grep -oP '"tag_name":\s*"v\K[^"]+' 2>/dev/null) || true  # offline/API-down -> empty, handled below (not a set -e abort)
  if [ -z "$TRIVY_LATEST" ]; then
    echo "  ⚠ Trivy version check: could not reach GitHub releases API — cannot verify currency"
    echo "    (installed $TRIVY_CURRENT). Proceeding with the scan; set STRICT_TRIVY_VERSION=1 to require a check."
    if [ "${STRICT_TRIVY_VERSION:-0}" = "1" ]; then
      echo "  ✗ STRICT_TRIVY_VERSION=1 and the latest version is unknown — hard stop."; exit 1
    fi
  elif [ "$TRIVY_CURRENT" != "$TRIVY_LATEST" ]; then
    echo "  ⚠ Trivy OUT OF DATE: installed $TRIVY_CURRENT, latest $TRIVY_LATEST — upgrade the scanner."
    if [ "${STRICT_TRIVY_VERSION:-0}" = "1" ]; then
      echo "  ✗ STRICT_TRIVY_VERSION=1 — refusing to scan with a stale Trivy engine. Hard stop."; exit 1
    fi
  else
    echo "  ✓ Trivy up to date ($TRIVY_CURRENT)"
  fi
  build_scan_push . wwii-pipeline wwii-pipeline "$PIPELINE_IMAGE" 1
else
  # No Trivy: build+push but gate on pip-audit instead (requirements-level).
  ecr_login "$ECR_REPO"
  docker build --no-cache --progress=plain --build-arg GIT_SHA="$GIT_SHA" -t wwii-pipeline . \
    || { echo "  ✗ docker build FAILED — hard stop"; exit 1; }
  echo "  Trivy not installed — falling back to pip-audit"
  pip-audit -r requirements.txt --severity high 2>&1 | tail -10 || { echo "  ✗ pip-audit found vulnerabilities — aborting deploy"; exit 1; }
  echo "  pip-audit: OK"
  docker tag wwii-pipeline:latest $PIPELINE_IMAGE
  docker tag wwii-pipeline:latest "${PIPELINE_IMAGE%:*}:$DEPLOY_TAG"
  docker push $PIPELINE_IMAGE || { echo "  ✗ docker push FAILED — hard stop"; exit 1; }
  docker push "${PIPELINE_IMAGE%:*}:$DEPLOY_TAG" || { echo "  ✗ docker push FAILED — hard stop"; exit 1; }
  note_built wwii-pipeline
fi
# HARD freshness assertion: the pipeline image MUST have been pushed during THIS run. A silent
# no-push (e.g. a swallowed build/push failure) previously left a STALE image deployed undetected
# (2026-10-30). Fail loud if the ECR pushedAt is not newer than this deploy's start.
_pushed_at=$(aws ecr describe-images --repository-name wwii-pipeline --region $REGION --image-ids imageTag=latest --query 'imageDetails[0].imagePushedAt' --output text 2>/dev/null)
echo "  Pushed: $_pushed_at"
_pushed_epoch=$(date -d "$_pushed_at" +%s 2>/dev/null || echo 0)
if [ "$_pushed_epoch" -lt "$DEPLOY_START_EPOCH" ]; then
  echo "  ✗ wwii-pipeline:latest pushedAt ($_pushed_at) is OLDER than this deploy's start — the image"
  echo "    did NOT get pushed this run (stale image would be deployed). Hard stop."; exit 1
fi
echo "  ✓ image freshness verified (pushed during this deploy)"

echo ""
echo "=== 4b. Optional separate images (video, clamav) ==="
# SEPARATE containers (own Dockerfiles, heavy/independent deps) — NOT rebuilt on
# every deploy. Build only when asked (VIDEO_BUILD=1 / AV_BUILD=1). Regardless,
# if the image exists in ECR we PASS it to the deploy so a routine deploy never
# silently drops VideoImageUri/AvImageUri (which would un-deploy video / AV).
if [ "${VIDEO_BUILD:-0}" = "1" ]; then build_scan_push Dockerfile.video wwii-video wwii-video "$VIDEO_IMAGE" 1; fi
if [ "${AV_BUILD:-0}" = "1" ]; then build_scan_push Dockerfile.clamav wwii-clamav wwii-clamav "$AV_IMAGE" 1; fi
# Resolve pass-through: only pass an optional image flag if that repo+tag exists.
VIDEO_ARG=""; AV_ARG=""
if aws ecr describe-images --repository-name wwii-video --region $REGION --image-ids imageTag=latest >/dev/null 2>&1; then
  VIDEO_IMAGE=$(pin wwii-video) || exit 1
  VIDEO_ARG="--video-image $VIDEO_IMAGE"; echo "  video image present → passing $VIDEO_IMAGE"
fi
# ClamAV is ON for every binary (owner 2026-11-23): a missing image is built now, and a deploy
# never goes out without it (it would silently turn the AV gate and the unscanned/ drain off).
if ! aws ecr describe-images --repository-name wwii-clamav --region $REGION --image-ids imageTag=latest >/dev/null 2>&1; then
  echo "  clamav image absent → building it (AV scanning is mandatory)"
  build_scan_push Dockerfile.clamav wwii-clamav wwii-clamav "$AV_IMAGE" 1
fi
if aws ecr describe-images --repository-name wwii-clamav --region $REGION --image-ids imageTag=latest >/dev/null 2>&1; then
  AV_IMAGE=$(pin wwii-clamav) || exit 1
  AV_ARG="--av-image $AV_IMAGE"; echo "  clamav image present → passing $AV_IMAGE (AV scanning ENABLED)"
else
  echo "  ✗ clamav image still absent after the build: NOT deploying with AV scanning off. Fix the"
  echo "    Dockerfile.clamav build (or ECR access) and re-run. Hard stop."; exit 1
fi

# The stacks get each image by digest (pin_image above): the `:latest` URIs were only for the push.
PIPELINE_IMAGE=$(pin wwii-pipeline) || exit 1
OPENSERP_IMAGE=$(pin wwii-openserp) || exit 1
# non-prod OpenSERP runs dev-latest (the OpenSERP updater's): seed it on the first deploy
[ "$ENV" = "prod" ] || seed_dev_tags "$OPENSERP_IMAGE" || exit 1
echo ""
echo "=== 5. Deploying CloudFormation ==="
# Check stack is in a deployable state
STACK_STATUS=$(aws cloudformation describe-stacks --stack-name wwii-pipeline-$ENV --region $REGION --query "Stacks[0].StackStatus" --output text 2>/dev/null || echo "DOES_NOT_EXIST")
if [[ "$STACK_STATUS" == *"IN_PROGRESS"* ]]; then
    echo "  ❌ Stack is $STACK_STATUS — wait for it to finish before deploying"
    echo "  Monitor: aws cloudformation describe-stacks --stack-name wwii-pipeline-$ENV --query Stacks[0].StackStatus --output text --region $REGION"
    exit 1
fi
echo "  Stack status: $STACK_STATUS"
aws s3 sync cloudformation/ s3://$TEMPLATE_BUCKET/cloudformation/ --region $REGION \
    || { echo "  ✗ cloudformation/ S3 sync failed — hard stop"; exit 1; }
# The OpenSERP updater's CodeBuild source (cloudformation/openserp_updater.yaml): rebuilt every
# deploy, so the next run uses the committed update.py / buildspec.yml
bash scripts/openserp_updater/package.sh "$TEMPLATE_BUCKET" "$REGION" \
    || { echo "  ✗ OpenSERP updater source upload failed — hard stop"; exit 1; }
python3 scripts/deploy_aws.py deploy --env $ENV --region $REGION --template-bucket $TEMPLATE_BUCKET --pipeline-image $PIPELINE_IMAGE --openserp-image $OPENSERP_IMAGE $VIDEO_ARG $AV_ARG $BATCH_ARG --notification-email $EMAIL \
    || { echo "  ✗ CloudFormation deploy (deploy_aws.py) FAILED — hard stop (expected infra did not deploy)"; exit 1; }
# The stack must now run every pinned image (a rolled-back stack would keep the old ones); only
# then do they become live-$ENV (scripts/image_pin.sh: the tag no lifecycle rule selects).
_pins=("PipelineImageUri=$PIPELINE_IMAGE" "OpenSerpImageUri=$OPENSERP_IMAGE" "AvImageUri=$AV_IMAGE")
[ -n "$VIDEO_ARG" ] && _pins+=("VideoImageUri=$VIDEO_IMAGE")
verify_stack_images "wwii-pipeline-$ENV" "${_pins[@]}" || exit 1
mark_live "$ENV" "${_pins[@]#*=}" || exit 1

echo ""
echo "=== 5b. Archiving the deployed config.yaml ==="
# config.yaml is gitignored but ships: keep the exact file under its version in the private config
# bucket (created by the StorageStack above), so this deploy's config can be fetched back later
# (bash scripts/config_archive.sh get <version|latest>). Task 0.3.
source scripts/config_archive.sh
config_archive_put "$ENV" "$REGION" "$GIT_SHA" config.yaml \
    || { echo "  ✗ config.yaml archive failed — hard stop (this deploy's config would not be recoverable)"; exit 1; }

echo ""
echo "=== 6. Updating Lambda code ==="
bash scripts/update_lambdas.sh \
    || { echo "  ✗ Lambda update (update_lambdas.sh) FAILED — hard stop (expected lambdas did not deploy)"; exit 1; }

echo ""
echo "=== 7. Fixing auth ==="
push_dedup_auth

echo ""
echo "=== 8. Verification ==="
# Clear locks again (triggers may have re-acquired during deploy)
for key in "lock#dev-wwii-phase1-parse" "lock#dev-wwii-phase2-extract" "lock#dev-wwii-phase3-enrich"; do
    aws dynamodb delete-item --table-name dev-wwii-api-cache --key "{\"cache_key\":{\"S\":\"$key\"}}" --region $REGION 2>/dev/null || true
done
echo "  Locks cleared"
echo "  Image: $(aws ecr describe-images --repository-name wwii-pipeline --region $REGION --image-ids imageTag=latest --query 'imageDetails[0].imagePushedAt' --output text)"
echo "  Tasks: $(aws ecs list-tasks --cluster $CLUSTER --region $REGION --query 'taskArns' --output text)"
echo "  Dedup: $(aws s3 cp s3://dev-wwii-data-pipeline/dedup/review_status.json - --region $REGION 2>/dev/null || echo 'not set')"
echo ""
echo "=== Deploy complete ==="
echo "  $(date)"
echo ""
echo "=== 9. Validate structured logging ==="
bash scripts/validate_logging.sh --cloudwatch || echo "  ⚠ CloudWatch validation incomplete (may need a pipeline run first)"
echo ""
echo "Monitor with:"
echo "  aws logs tail /ecs/dev-wwii-pipeline --follow --region $REGION --since 2m"
echo ""
echo "Analyze logs with:"
echo "  bash scripts/utils/analyze_logs.sh"
