# Lambda IAM matrix (per-function roles)

Owner decision 2026-12-02: "Each Lambda should have a separate role, least privileged."
Replaces the shared `LambdaExecutionRole` (`<env>-wwii-lambda-role`, `iam.yaml`). The roles live in
`cloudformation/compute.yaml` next to their functions. Rules pinned by `tests/unit/test_lambda_roles.py`.

Method: read each handler (`lambda_handlers/<h>.py`) and the `src/` modules on its code path; no graph
access, so grep + read only. Handlers `dedup_ui_handler.py` / `urlreview_ui_handler.py` /
`_ui_common.py` carry uncommitted edits from other work; the matrix reads the working copy as of this run.
`UNCERTAIN` = granted although the code path may not run in that function.

Verification: `scripts/lambda_api_audit.py` derives every AWS API call each function can make from the code (AST, import and call reachability from the handler) and checks it against the role; the result is `docs/current/LAMBDA_API_AUDIT.md`, enforced by `tests/unit/test_lambda_api_audit.py`. Action level only; the resource scope in the tables below is still read by hand.

Shorthand: `T` = table `<env>-wwii-api-cache` (`CacheTableName`); `B` = the data bucket (`DataBucketName`); `phase2-complete` = the alert topic `<env>-wwii-phase2-complete` (`observe.publish_alert`
and every `_notify` publish there). `*(region)` = Resource `*` with an `aws:RequestedRegion` condition.

## Functions and roles

| Function | Handler | Role | VPC |
|---|---|---|---|
| trigger | `lambda_handlers.trigger_handler.handler` | TriggerRole | no |
| openserp-manager | `lambda_handlers.openserp_manager.handler` | OpenSerpManagerRole | no |
| nat-manager | `lambda_handlers.nat_manager.handler` | NatManagerRole | no |
| openserp-worker-autoscaler | `lambda_handlers.openserp_worker_autoscaler.handler` | OpenSerpWorkerAutoscalerRole | no |
| idle-backstop-reaper | `lambda_handlers.idle_backstop_reaper.handler` | IdleBackstopReaperRole | no |
| nat-teardown | `lambda_handlers.nat_teardown.handler` | NatTeardownRole | yes (VPC policy) |
| metrics | `scripts.view_metrics.handler` | MetricsRole | no |
| batch-poller | `lambda_handlers.batch_poller.handler` | BatchPollerRole | no |
| ocr-merge | `lambda_handlers.ocr_merge_handler.handler` | OcrMergeRole | no |
| slack-formatter | `lambda_handlers.slack_formatter.handler` | SlackFormatterRole | no |
| dedup-ui | `lambda_handlers.dedup_ui_handler.handler` | DedupUIRole | no |
| mdreview-ui | `lambda_handlers.mdreview_ui_handler.handler` | MdReviewUIRole | no |
| urlreview-ui | `lambda_handlers.urlreview_ui_handler.handler` | UrlReviewUIRole | no |
| dedup-gate | `lambda_handlers.dedup_gate_handler.handler` | DedupGateRole | no |
| dedup-auth | inline `index.handler` | DedupAuthRole | no |
| enumerate-pending | `lambda_handlers.dispatcher_handlers.enumerate_pending` | EnumeratePendingRole (dispatcher.yaml) | no |
| clamp-pool | `lambda_handlers.dispatcher_handlers.clamp_pool` | ClampPoolRole (dispatcher.yaml) | no |
| human-gate | `lambda_handlers.dispatcher_handlers.human_gate` | HumanGateRole (dispatcher.yaml) | no |

Unchanged (already own roles): price-refresh (PriceRefreshRole), credit-check (CreditCheckRole),
s3-validation-backstop (BackstopRole), ocr-spot-controller (ocr.yaml), s3-notif-setup (events.yaml).
`DispatcherLambdaRole` (shared by enumerate-pending, clamp-pool, human-gate) is gone: each now has its own role
(nothing referenced it: no output, no other template). `tests/unit/test_lambda_roles.py` asserts that no two
functions in any template share a role.

### Dispatcher roles (dispatcher.yaml)
| Role | Grants | Evidence / why `*` |
|---|---|---|
| EnumeratePendingRole | dynamodb Scan on T; UpdateItem on `doc#*`; GetItem on `credit#balance`; PutItem on `credit#hold_alerted`; Deny writes to `credit#holds#*`, `credit#balance` and the operator rows (rounds/reclock/pull/pullscan/copynote); lambda:InvokeFunction credit-check; sns:Publish phase2-complete | `_scan_ready_candidates`, `_claim_doc`, `credit_hold._cached` / `alert_held` -> `alert_window.claim`, `_notify_large_dispatch` |
| ClampPoolRole | servicequotas:GetServiceQuota on `*`; sns:Publish phase2-complete | `clamp_pool` calls no ecs: API, so the old `ecs:ListTasks` is dropped. `*` is needed: the Service Quotas authorization reference lists no resource type for GetServiceQuota |
| HumanGateRole | dynamodb Put/Get/DeleteItem on `gate#*`; states:SendTaskSuccess on `*`; sns:Publish phase2-complete | `human_gate`. `*` is needed: SendTaskSuccess authorizes on a task token, not an ARN. `SendTaskFailure` is dropped (never called). The sns grant is for the shared alert path: this handler has no alert call today |

The state-machine role (DispatcherStateMachineRole) is unchanged; it invokes the functions by `!GetAtt <Function>.Arn`.

## Actions, resources, evidence

`s3:ListBucket` is on the bucket without an `s3:prefix` condition in every S3 role on purpose: a conditional
ListBucket makes S3 answer a GET/HEAD of a missing key with 403 instead of 404 (handlers branch on 404:
`trigger_handler._read_manifest`/`_s3_key_missing`, `review_reject.clear_metadata_gap`).

### ClamAV task roles (AvScanTaskRole, AvFreshclamTaskRole, AvFreshclamScheduleRole; `compute.yaml`, not Lambdas)
Review round 1 (SEC M3). The scan task and the freshclam task no longer run under the shared ECS task
role. Fixed `RoleName`s, which `storage.yaml` DataBucketPolicy names: it DENIES `s3:PutObject` /
`DeleteObject` / `DeleteObjectVersion` on `av-scan/results/*` to every principal except the scan task
role, and on `clamav-sigs/*` to every principal except the freshclam task role (the ECS task role, the
trigger and operators included). Pinned by `tests/unit/test_lambda_roles.py`.
Round 6 (S-H1) adds two more Denies (same style): `DenyAvReleasePutExceptOperators` on
`av-scan/released/*` (every principal except the ARNs in the storage parameter `AvReleaseOperatorArns`;
default empty = nobody) and `DenyAvStatePutExceptTrigger` on `av-scan/held/*`, `held-claim/*`,
`oversize/*`, `blocked/*`, `infected/*` and `last_verdict.json` (every principal except the trigger role and those operators). No
ECS task role writes any of them (grep of `ecs_entrypoint.py`, `src/`, `scripts/`).
Round 8 (S-M2) inverts the state Deny: ONE Deny on `av-scan/*` (a new prefix is closed by default) for every
principal except the trigger role, the scan task role and the operators; `results/*` (scan task only),
`released/*` (operators only) and `DenyAvScanTaskWritesOutsideResults` (NotResource `results/*`: the scan
task writes nothing else in the bucket) carve the rest. Every Deny is a PUT half and a DELETE half
(`...DeleteExcept...AndAdmins`); the DELETE half also exempts `AvAdminArns` (default empty), so an
administrator can delete but never put. The trigger's S3Write gains `av-scan/quarantine-reason/*`
(`av_scan._write_quarantine_reason`; read by `scripts/av_release.py`, an operator). Grep of every writer
under `av-scan/`: `av_scan.py` (trigger), `av_release.py` (operator), `av_entrypoint.py` (scan task,
`results/`); `av_totals.py`, `ecs_entrypoint.py`, `phase1_handler.py`, `web_photos.py` only read. Pinned by
`tests/unit/test_lambda_roles.py::test_every_av_scan_prefix_the_code_names_is_writable_by_exactly_its_writer`.

Round 9 (M1b) adds `DenyQuarantinePutExceptTriggerAndOperators` (`s3:PutObject` on `quarantine/*`: everyone
except the trigger role and `AvReleaseOperatorArns`; no administrator put) and
`DenyQuarantineDeleteExceptOperatorsAndAdmins` (`DeleteObject`/`DeleteObjectVersion`: operators and
`AvAdminArns` only; with neither listed nobody). Grep of every writer of `quarantine/` (`src/`, `scripts/`,
`lambda_handlers/`, `ecs_entrypoint.py`, phase scripts, `web_photos`, dedup, `review_reject`, `av_scan`):

| Writer | Key | Role |
|---|---|---|
| `av_scan._quarantine` (upload gate, held-retry quarantine) | `quarantine/<key>` | trigger |
| `av_scan._move_infected` (drain, unscanned/ -> quarantine/) via `_ensure_prefix` | `quarantine/<key>`, `quarantine/.keep` | trigger (the drain runs in the trigger Lambda; the scan task writes only `av-scan/results/`) |
| `av_scan.freeze_submitter` | `quarantine/frozen/<identity>.json` | trigger |
| `av_release.py` | deletes `quarantine/<key>` after a release | operator |

No ECS task role, OCR/Batch role or other Lambda writes `quarantine/` (`s3_validation_backstop` /
`record_quarantine` tag in place under `output/`; `source_retrieval`, `shared_record_upload`,
`review_reject` use other prefixes), so no exception beyond the trigger was needed. Pinned by
`tests/unit/test_lambda_roles.py::test_quarantine_put_is_the_trigger_and_the_operators_only`,
`::test_quarantine_delete_is_the_operators_and_admins_only` and
`::test_the_quarantine_denies_cover_only_quarantine_and_no_prefix_a_task_writes`.

| Role | Actions | Resources | Evidence |
|---|---|---|---|
| AvScanTaskRole | s3:GetObject | B/contentrepository/*, B/unscanned/*, B/clamav-sigs/* | `av_entrypoint._download_scanned` / `_size_of` (HEAD needs GetObject) / `_sync_signatures_from_s3` |
| AvScanTaskRole | s3:ListBucket | B (no prefix condition: 404 semantics) | the signature sync lists `clamav-sigs/` |
| AvScanTaskRole | s3:PutObject | B/av-scan/results/* | `av_entrypoint._put_result` |
| AvFreshclamTaskRole | s3:PutObject, s3:AbortMultipartUpload | B/clamav-sigs/* | `av_entrypoint._freshclam` upload_file (multipart above 8 MB) |
| AvFreshclamTaskRole | sns:Publish | phase2-complete | `_freshclam_fail` -> observe_error |
| AvFreshclamScheduleRole (trust events.amazonaws.com) | ecs:RunTask | task-definition/<env>-wwii-av-freshclam:* , condition ecs:cluster = the pipeline cluster | `AvFreshclamSchedule` target `RoleArn` (round 2: it used the ECS task role, which EventBridge cannot assume) |
| AvFreshclamScheduleRole | iam:PassRole | AvFreshclamTaskRole, the ECS execution role; PassedToService ecs-tasks.amazonaws.com | RunTask passes the task and execution roles |

### trigger (TriggerRole)
| Actions | Resources | Evidence |
|---|---|---|
| s3:GetObject | B/{contentrepository,ocr-output,manifests,needs-review,unscanned,quarantine,av-scan,output,person_photos,award_sources,artifacts,find-pages,link-lists,corpus-links}/*, B/dedup/review_status.json (find-pages, link-lists, corpus-links added 2026-12-11: `av_scan._copy_verified` reads a promoted copy back) | `trigger_handler._read_manifest`, `_parse_key`/get_object (l.239,255), `_dedup_review_complete` (l.2030), `_queue_parsed` head_object on output/content (l.3516), `av_scan` head/get (l.151, 959), `book_metadata.existing` |
| s3:ListBucket | B | `av_scan._list_unscanned_keys` (l.743), 404 semantics above |
| s3:PutObject | contentrepository, ocr-output, manifests, needs-review, unscanned, quarantine, av-scan/{blocked,held,held-claim,oversize,infected}/* and av-scan/last_verdict.json (round 6: no longer all of av-scan/*; not results/, not released/); **UNCERTAIN breadth** output/*, person_photos, award_sources, artifacts | `.structured` marker (l.1247), `manifests/pending.json` (l.2433), `review_reject.reject_to_review` (needs-review), `av_scan._quarantine/_move_key/_ensure_prefix/.scan-lock`; promote copies unscanned/<prod> to its production key (any binary landing zone) |
| s3:DeleteObject | contentrepository, ocr-output, needs-review, unscanned, av-scan/{blocked,held,held-claim}/*, output/{photos,maps,images}, person_photos, award_sources, artifacts | `av_scan._quarantine` / `_move_key` (copy then delete), `_delete_infected` (FETCHED_PREFIXES), `clear_metadata_gap`, `ocr_chunk_manifest` conditional delete, `.scan-lock` release |
| (no object tagging) | - | review round 1 (2026-12): the blocked-upload state is a marker object `av-scan/blocked/<key>.json` naming the blocked object's ETag, under the `av-scan/*` Get/Put/Delete grants above (`av_scan._block_in_place`, `refuse_blocked`, `retry_blocked_uploads`); the held-upload retry markers are `av-scan/held/<key>.json` (`hold_for_retry`, `take_held`). PutObjectTagging replaced the whole tag set and wiped other writers' tags (e.g. archive=cold), so the tag grants were removed |
| dynamodb Get/Put/Update/DeleteItem, Scan on T (Deny rounds#,reclock#,pull#,pullscan#,copynote# writes) | T | locks/claims (l.158-430, 693, 1137-1288), stop reports (l.1490-1669), pending queue (`pending_queue`, `ddb_scan.scan_prefix`), spot ladder, credit holds (`credit_hold`), `job_queue`, `task_marker`, `doc_lifecycle` |
| secretsmanager:GetSecretValue | secret `<env>-wwii-pipeline/grok-api-key-??????` | `_grok_api_key` (l.264-272), env SECRETS_ID |
| sns:Publish | phase2-complete | `_alert_anomaly` (l.954), `_notify_launch` (l.3385,3440), `review_reject`, `av_scan` freeze alert, `observe` |
| iam:PassRole (AvScanTaskRole) | the ClamAV scan task's own role, `iam:PassedToService` = ecs-tasks | `_ecs_run` of AV_SCAN_TASK_DEF: the scan task no longer runs under the shared ECS task role |
| ecs:RunTask | task-definition/<env>-wwii-{phase0-convert,phase0-video,phase1-parse,phase2-extract,phase3-enrich,av-scan}:*; condition ecs:cluster = pipeline | `_ecs_run` (l.3225); env PHASE*_TASK_DEF, AV_SCAN_TASK_DEF |
| ecs:ListTasks | *(region) (API takes no resource) | l.2220, 2318, 2799, 3421, 3578 |
| iam:PassRole | ECSTaskRole, ECSTaskExecutionRole; PassedToService ecs-tasks | RunTask of the task defs |
| batch:SubmitJob | job-queue/<env>-wwii-chandra-gpu, -ondemand; job-definition/<env>-wwii-chandra* | `_submit_ocr` (l.1280) |
| batch:ListJobs | *(region) | `_ocr_demand`/l.974 over every OCR queue |
| lambda:InvokeFunction | nat-manager, credit-check, trigger (itself) | l.1060, 3122 (NAT), `credit_hold.lambda_client`, l.2138 (async AV drain) |
| states:StartExecution, ListExecutions | stateMachine/<env>-wwii-dispatcher | l.1348-1360 |
| scheduler:DeleteSchedule | schedule/default/<env>-wwii-delayed-teardown | `_cancel_delayed_teardown` (l.2548; exception swallowed) |
| sqs:ReceiveMessage, DeleteMessage, GetQueueAttributes | <env>-wwii-trigger-queue | event source mapping `events.yaml TriggerEventSourceMapping` polls with this role |
| sqs:SendMessage | <env>-wwii-trigger-dlq | `DeadLetterConfig` of the function |

### openserp-manager (OpenSerpManagerRole)
ecs:DescribeServices, UpdateService on service/<env>-wwii-pipeline/<env>-wwii-openserp (`_teardown`, l.110/268);
ecs:DescribeTasks on task/<env>-wwii-pipeline/* (`_get_last_task_time`); ecs:ListTasks `*(region)`;
ec2:DescribeNatGateways `*(region)` (`_nat_too_old` etc.); dynamodb:Scan on T (`_any_lock_held`, table name
hard-coded `<env>-wwii-api-cache`). No SNS (never publishes), no Lambda.

### nat-manager (NatManagerRole)
| Actions | Resources | Evidence |
|---|---|---|
| ec2: CreateNatGateway, DeleteNatGateway, DescribeNatGateways, DescribeRouteTables, DescribeAddresses, AllocateAddress, ReleaseAddress, CreateRoute, ReplaceRoute, CreateVpcEndpoint, DeleteVpcEndpoints, DescribeVpcEndpoints | *(region): ids are created at run time | `nat_manager._create_*`, `_delete_*`, `_verify_ready` |
| ec2:CreateTags | *(region), only when ec2:CreateAction in CreateNatGateway/CreateVpcEndpoint/AllocateAddress | TagSpecifications l.896, 1100 (**UNCERTAIN**: the condition is the documented pattern; an unconditioned CreateTags would be the fallback if create fails with UnauthorizedOperation) |
| ecs:DescribeTasks (task/<env>-wwii-pipeline/*), ecs:ListTasks `*(region)`, batch:ListJobs `*(region)` | | `_nat_pipeline_task_present`, `_ocr_jobs_in_flight` |
| dynamodb Get/Put/Update/DeleteItem | T, LeadingKeys lock#nat-manager, nat#lease#*, nat#azstate | l.377-395, 451, 744-806 |
| dynamodb:Scan | T | `_nat_live_lease_present`, `_grok_batch_pending` (`scan_prefix`) |
| sns:Publish | phase2-complete | `_notify` (l.1138) |

### openserp-worker-autoscaler
sqs:GetQueueUrl, GetQueueAttributes on <env>-wwii-openserp-work (l.38,45); ecs:DescribeServices, UpdateService on
service/.../<env>-wwii-openserp-worker (l.244,267); dynamodb Get/Put/UpdateItem on T with LeadingKeys
`openserp_drain*` (`openserp_drain.*`: openserp_drain#<book>, openserp_drain_active; `alert_window.claim`:
openserp_drain_alerted#<book>); lambda:InvokeFunction nat-manager (l.82,98), trigger (l.121); sns:Publish
phase2-complete (`publish_alert`, `observe_error`).

### idle-backstop-reaper
s3:ListBucket B (`_output_object_count`, prefix output/); ec2:DescribeNatGateways `*(region)`; dynamodb:Scan T
(`_any_lock_present`, `_any_live_lease_present`); dynamodb Get/PutItem T key `reaper#state` only
(`_load_state`/`_save_state`); ecs:UpdateService service/.../<env>-wwii-openserp (`_force_teardown`);
lambda:InvokeFunction nat-manager; sns:Publish phase2-complete (`_alert`).

### nat-teardown (VPC)
ec2:DescribeNatGateways `*(region)`; ecs:DescribeTasks task/.../*, ecs:ListTasks `*(region)`
(`_running_pipeline_task_ips`, `_nat_pipeline_task_present`); batch:ListJobs `*(region)`; dynamodb:Scan T
(`_ddb_networking_signal`, `_nat_live_lease_present`, `_grok_batch_pending`); lambda:InvokeFunction nat-manager
(`_teardown`); scheduler:CreateSchedule, UpdateSchedule on schedule/default/<env>-wwii-nat-teardown-recheck
(`_schedule_recheck`); iam:PassRole scheduler role `<env>-wwii-scheduler-role`, PassedToService scheduler.
All calls egress through the running NAT / interface endpoints as before.

### metrics
dynamodb:Scan on T only (`scripts/view_metrics.get_metrics_from_dynamodb`). Writes nothing.

### batch-poller
| Actions | Resources | Evidence |
|---|---|---|
| dynamodb Get/Put/Update/DeleteItem, Scan on T (Deny rounds#... writes) | T | batch_job# scan/update (l.225-263,438-465), retrieve# claims (l.497-553), batch_stats# (`batch_stats`), credit holds (`credit_hold.launch_allowed/alert_held`) |
| secretsmanager:GetSecretValue | grok-api-key-?????? | `_api_key` (l.216-220) |
| ecs:RunTask | task-definition/<env>-wwii-{phase2-extract,phase3-enrich}:*, cluster condition | l.135, 614 |
| iam:PassRole | ECSTaskRole, ECSTaskExecutionRole | RunTask |
| ec2:DescribeNatGateways | *(region) | `_wait_for_nat` (l.673) |
| lambda:InvokeFunction | nat-manager, credit-check | l.115, 591, `credit_hold.lambda_client` |
| sns:Publish phase2-complete | `_notify` / `publish_alert` (the function now has NOTIFICATION_TOPIC_ARN) | l.783 |

### ocr-merge
s3:GetObject B/{ocr-output,contentrepository,needs-review}/* ; ListBucket B; PutObject ocr-output, contentrepository,
needs-review; DeleteObject ocr-output, needs-review (`ocr_chunk_manifest`, `ocr_promote`, `review_reject`,
`book_metadata`, `_route_to_oob` l.61); dynamodb Get/Put/Update/DeleteItem on T, no Scan (Grok answer cache:
translation + metadata fill, `GrokClient` item-by-item, `DynamoCacheBackend.pop`); secretsmanager grok-api-key
(`book_metadata._secret_key`); ecs:RunTask task-definition/<env>-wwii-{phase0-ingest,phase0-crosscheck}:* +
PassRole ECS roles (`_run_task` l.150); sns:Publish phase2-complete.

### slack-formatter
sns:Publish on topic `<env>-wwii-slack` only (`slack_formatter` l.223). `events.yaml SlackTopicPublishPolicy` now
names `SlackFormatterRole` as the only principal (was the shared role).

### dedup-ui (internet-facing)
| Actions | Resources | Evidence |
|---|---|---|
| s3:GetObject | B/output/*, B/dedup/* | `storage.read_json` throughout; reports `output/<type>/duplicate_report.json`; status `dedup/review_status.json` |
| s3:ListBucket | B | `storage.list_files`, `storage.exists` |
| s3:PutObject | B/output/{people,places,people_groups,equipment,content}/*, B/dedup/* | merges/renames/reclassify (`write_json`), event ref repoint (`_rebase_event_refs_storage`, output/content), snapshots `dedup/history/`, `dedup/review_status.json` |
| s3:DeleteObject | B/output/{people,places,people_groups,equipment}/* only | `storage.delete` after merge/rename/reclassify |
| dynamodb Get/Put/Update/BatchWriteItem | T, LeadingKeys exclusion#*, name_exclusion#*, reviewed#*, book_manifest#*, manifest#phase2 | `src/dedup/exclusions`, `_record_reviewed` batch_writer, `book_manifest`, `_append_to_manifest` |
| dynamodb:Scan | T | `ExclusionStore` loaders, `load_reviewed_pairs`, `book_manifest` |
| dynamodb Get/PutItem | table `<env>-wwii-id-aliases` | `id_aliases.record/lookup` via `merge.store_merge_pointer` |
| sns:Publish | `<env>-wwii-dedup-complete` | `_mark_complete` (l.1453) |
Cannot: RunTask, NAT, secrets, Lambda invoke, PassRole, any other table.

### mdreview-ui (internet-facing)
s3:GetObject B/ocr-output/*; ListBucket B; PutObject B/ocr-output/*/reviewed/* only (`save` l.206). No delete, no DynamoDB.

### urlreview-ui (internet-facing)
| Actions | Resources | Evidence |
|---|---|---|
| s3:GetObject | B/find-pages/*, B/source/exact/* | `find_pages.load`, `exact_download.submit` copy source |
| s3:ListBucket | B | |
| s3:PutObject | B/contentrepository/_system/*, B/contentrepository/org-exact-downloads/* | `fetch_review._submit_one_find`, `exact_download.submit` (copy_object dest) |
| dynamodb Get/Put/Update/DeleteItem | T, LeadingKeys fetchevent#*, contenthash#*, url#*, fetchgate#*, excludedomain#* | `fetch_review`, `fetch_provenance`, `url_registry` |
| dynamodb:Scan | T | `fetch_review._load_events` |
**Not granted**: any secret. `urlreview._grok_client` builds `GrokClient` with no key (no SECRETS_ID on this function),
which raises, so "exclude" falls back to the URL-only scope. That is the behaviour today as well (the shared role's
secret read was never used here). If a Grok-decided site scope is wanted in the UI, give this function its own
SECRETS_ID plus a role grant on grok-api-key; the owner's rule was that the UI must not read the Grok key.

### dedup-gate
s3:GetObject B/dedup/review_status.json; ListBucket B; lambda:InvokeFunction `<env>-wwii-phase3-enrich` (**UNCERTAIN**:
that name is an ECS task family, not a function; the invoke runs only when config `aws.enabled`).

### dedup-auth (authorizer)
Logs only (AWSLambdaBasicExecutionRole). `AUTH_TOKEN` is `{{resolve:secretsmanager:...dedup-auth}}`, resolved by
CloudFormation at deploy time with the deployer's credentials, so the function needs no secret grant.

## What each role lost vs the shared role

The shared role gave every function: bucket-wide S3 Get/Put/Delete, every `<env>-wwii-*` table, every
`<env>-wwii-*` secret except the xAI key, SNS publish to every `<env>-wwii-*` topic, Step Functions, Batch
submit, ECS Run/Stop/UpdateService on every `<env>-wwii-*` cluster/service, ecs:ListTasks, EC2 NAT create/delete,
CloudWatch GetMetricStatistics, `lambda:InvokeFunction` on every `<env>-wwii-*` function, EventBridge Scheduler
manage, CloudFormation Create/DeleteStack on `<env>-wwii-networking*`, SSM Get/PutParameter, PassRole for both
ECS roles and the scheduler role, SQS trigger queue, DLQ send, OpenSERP queue read.
Dropped for everyone (no code in any Lambda path or ECS entrypoint uses them): `cloudwatch:GetMetricStatistics`,
`cloudformation:*`, `ssm:GetParameter/PutParameter`, `ecs:StopTask`, `ec2:DeleteRoute`, `states` for
anything but trigger, `scheduler:GetSchedule`.
Per role the kept subset is the tables above; any other grant is gone. In particular the UIs, authorizer
and metrics lost every ECS/EC2/Lambda/secret/SNS-wildcard grant; only trigger, batch-poller and ocr-merge keep
RunTask; only nat-manager keeps NAT create/delete; only trigger, batch-poller, ocr-merge keep the Grok secret.

## ECS task role (iam.yaml `ECSTaskRole`)

Secrets: narrowed from `<env>-wwii-*` to exactly
`<env>-wwii-pipeline/{grok-api-key,xai-management-key,nara-api-key,safe-browsing-api-key,noaa-api-key}-??????`
(`ecs_entrypoint._load_secrets` l.1067-1132, `_load_optional_secret` l.1080-1093, `phase0_video` l.74,
`book_metadata._secret_key`). Anything else under `<env>-wwii-*` (e.g. `dedup-auth`) is no longer readable by tasks.
The credit-check Lambda keeps its own role for the two keys it reads.

ECS task role (2026-12-02 follow-up): `sns:Publish` is only `<env>-wwii-phase2-complete` (every task definition's NOTIFICATION_TOPIC_ARN), `lambda:InvokeFunction` only nat-manager, trigger and credit-check (ecs_entrypoint.py:1470, :3308, credit_hold.credit_check_function). Deny `dedup/history/*` writes and `sns:Publish` to `dedup-complete` (no task code touches either). `dedup/review_status.json` is NOT denied: `_prepare_phase1` (ecs_entrypoint.py:2168) resets it on each Phase 1 start.

S3 data-bucket write left as is (bucket-wide Get/Put/List/Delete + the NoPinnedWeatherWrites Deny and the
archive=cold tagging grant). For a later decision, top-level prefixes the ECS task code writes (grep of
`src/`, `ecs_entrypoint.py`, `phase*.py`):
`output/**` (content, bibliography, people, people_groups, places, equipment, dates, maps, external_maps,
map_features, photos, images, metrics, manifests, weather, oob, review, logistics, casualties, `_find_pages`,
`_fetch_events`, `_corpus_links`, `_id_aliases.jsonl`), `ocr-output/`, `contentrepository/` (incl. `_system/`,
`org-exact-downloads/`, `nara-scans/`), `source/exact/`, `find-pages/`, `manifests/` (reconcile_complete,
schema_upgrade, merged_delete_left, pending.json), `needs-review/` (incl. metadata/), `unscanned/` + `quarantine/`
(+ `quarantine/frozen`), `av-scan/` (results, infected), `diagnostics/cache/`, `person_photos/`, `award_sources/`,
`artifacts/`, and `cache/*` (sync of the local cache dirs). Read-only by design: `reference/noaa-ghcnd/`.

## UNCERTAIN grants (kept on purpose)
1. trigger: s3 Put on exactly `av_scan.STAGED_PREFIXES` (`output/`, `artifacts/`, `person_photos/`, `award_sources/`, `find-pages/`, `link-lists/`, `corpus-links/`): every prefix code stages binaries for (`ecs_entrypoint.s3_sync_up`/`_sync_changed` for output/ and artifacts/; `S3Storage.write_bytes` callers for the rest). `output/*` stays whole because s3_sync_up stages any binary under it. Pinned by `test_the_staged_prefixes_match_what_the_code_stages` and `test_the_trigger_role_can_promote_every_staged_prefix_and_no_other`.
2. nat-manager: `ec2:CreateTags` limited by `ec2:CreateAction`; `DeleteNatGateway` (tag `Name=<env>-nat`) and `DeleteVpcEndpoints` (tag `ManagedBy=<env>-wwii-pipeline`) are tag-limited; `ReleaseAddress`, `CreateRoute`, `ReplaceRoute` stay `*(region)` (the EIP is created untagged, the route table is the VPC stack's).
3. (resolved) batch-poller now has NOTIFICATION_TOPIC_ARN, so its `sns:Publish` is used.
4. dedup-gate: invoke of `<env>-wwii-phase3-enrich`.
5. dedup-ui: Get on all of `output/*` and `dedup/*` (reads many report/index files).
6. ocr-merge: DynamoDB Get/Put/Update/DeleteItem on every cache key (Grok answer cache uses hash keys).
7. trigger: `s3:GetObject` on `output/*` (head of event files) and DynamoDB on every key.

## Findings outside the IAM change
- Alerts (resolved 2026-12-02): every function now has `NOTIFICATION_TOPIC_ARN` = the `<env>-wwii-phase2-complete` ARN and an
  `sns:Publish` on exactly that ARN: batch-poller, dedup-ui, urlreview-ui, nat-teardown, openserp-manager, metrics,
  mdreview-ui, dedup-gate (env and/or grant added), plus enumerate-pending and human-gate. Enumerate-pending's
  `_notify_large_dispatch` was previously skipped silently. Pinned by `test_every_function_alerts_to_the_phase2_complete_topic`.
  Exceptions (no publish to phase2-complete): slack-formatter (subscribed to the topic, publishing back would loop; it
  publishes to the slack topic only), dedup-auth (authorizer: token check only, no observe_* calls), s3-notif-setup
  (inline CloudFormation custom resource, reports through cfnresponse).
  Note: nat-teardown, openserp-manager, metrics, mdreview-ui, dedup-gate, human-gate and the dedup-auth path have no direct
  `observe_*` call in their handler module today; the env and grant make a later alert work instead of failing silently.
- `dedup-gate` is not wired to any event or API in the templates reviewed.
