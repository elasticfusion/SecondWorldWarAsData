# Monitoring & Alerting

CloudWatch alarms, dashboard, notifications, and cost controls.

**Last Updated:** 2026-11-16

---

## CloudWatch Dashboard

Two dashboards exist:

- `dev-wwii-pipeline-logs` (`compute.yaml` `PipelineDashboard`): Logs Insights widgets over the pipeline log group: Pipeline Run Summary, Batch Submissions, Failed Batch Results, Token Usage (hourly), Rate Limiting Events, Errors (last 24h).
- `dev-wwii-pipeline` (`events.yaml` `PipelineDashboard`): metric widgets for Lambda Invocations, Errors and Duration plus DLQ Messages. Its metrics point at Lambdas `dev-wwii-phase1-parse` / `dev-wwii-phase2-extract` and queues `dev-wwii-phase1-dlq` / `dev-wwii-phase2-dlq`. No template creates them (those names are now ECS lock suffixes), so the widgets show no data.

Container Insights metrics (CPU, memory, network I/O) are enabled on the ECS cluster (see below).

**Access:**
```bash
# Open in browser
echo "https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#dashboards:name=dev-wwii-pipeline-logs"
```

---

## CloudWatch Alarms

All alarms publish to the SNS topic `dev-wwii-alarms`. Email subscribes directly and the Slack Chatbot configuration (`chatbot.yaml`) watches the topic, so alarms reach both.

| Alarm | Metric | Threshold | Period | Description |
|-------|--------|-----------|--------|-------------|
| Trigger Lambda Errors | Errors | ≥ 3 | 5 min | Pipeline orchestrator failing |
| Batch Poller Errors | Errors | ≥ 3 | 5 min | Batch job polling failing |
| NAT Manager Errors | Errors | ≥ 3 | 5 min | Networking lifecycle failing |
| Phase 2 Duration | Duration | ≥ 840000 ms | 5 min | Watches Lambda `{env}-wwii-phase2-extract`, which no template creates (Phase 2 runs on ECS), so it cannot fire (`phase2-duration`) |
| Lambda Throttles | Throttles | ≥ 1 | 5 min | A Lambda was throttled |
| DLQ Messages | ApproximateNumberOfMessagesVisible | ≥ 1 | 5 min | Watches queue `{env}-wwii-phase2-dlq`, which no template creates, so it cannot fire. The OpenSERP work DLQ has its own alarm below |
| Credit Hold | CreditHolds | ≥ 1 | 5 min | Credit gate is holding work: top up credit / raise budget |
| Spend Alert | SpendAlerts | ≥ 1 | 5 min | Accrued Grok spend crossed a $10 multiple (heads-up) |
| Batch Submission Error | BatchSubmissionErrors | ≥ 1 | 5 min | xAI rejected/cancelled a batch |
| NAT Lease Failures | NatLeaseFailures | ≥ 5 | 5 min | NAT lease accounting may drift |
| Dispatcher / enumerate-pending / clamp-pool / human-gate | ExecutionsFailed, TimedOut, Lambda Errors | see `cloudformation/events.yaml` | 5 min | Step Functions dispatcher failures |
| OpenSERP work DLQ | queue depth | ≥ 1 | — | OpenSERP worker message dead-lettered |
| ECS task failure rule | EventBridge `{env}-wwii-task-failure` | non-zero container exit | — | Invokes the trigger Lambda with `check_locks` (lock reconciliation); the operator alert comes from `ecs_entrypoint._notify_failure` via `phase2-complete` |

Alarm names are listed in `cloudformation/events.yaml`; `tests/unit/test_metric_filter_emitters.py` fails when a log-metric filter matches text no code emits. A shared-record upload that kept conflicting (`record_lock.conflict_retries`, the old Merge Retry Exhausted alarm, whose filter matched text no code wrote) alerts through `observe_error`. Pipeline alerts that are not CloudWatch alarms (for example `batch.rounds_over_cap`, `ocr_merge.crosscheck_died`, `ocr_merge.claim_stale`) publish to `dev-wwii-phase2-complete`, which fans out to email and, via the slack-formatter Lambda, to Slack.

### Check Alarm State

```bash
aws cloudwatch describe-alarms \
  --alarm-name-prefix "dev-wwii" \
  --query 'MetricAlarms[].[AlarmName,StateValue,StateReason]' \
  --region us-east-1 --output table
```

### Silence an Alarm Temporarily

```bash
# Disable alarm actions (stops email notifications)
aws cloudwatch disable-alarm-actions \
  --alarm-names "dev-wwii-trigger-errors" --region us-east-1

# Re-enable
aws cloudwatch enable-alarm-actions \
  --alarm-names "dev-wwii-trigger-errors" --region us-east-1
```

---

## Email Notifications (SNS)

### Topics

| Topic | Subscribers | Triggers |
|-------|-------------|----------|
| `dev-wwii-alarms` | Email, Slack (Chatbot) | CloudWatch alarms and the AWS Budget notification |
| `dev-wwii-phase2-complete` | Email, slack-formatter Lambda (→ `dev-wwii-slack` → Chatbot), nat-manager Lambda (no-op) | Every operator alert (phase completion, errors, pipeline alerts) |
| `dev-wwii-dedup-complete` | Trigger Lambda | Dedup review marked complete in UI |

### Notification Events

| Event | Content | Source |
|-------|---------|--------|
| Pipeline phase completion | Phase name, duration, entity counts | ECS entrypoint `_notify_complete()` |
| Content queued | File list, "pipeline busy" message | Trigger Lambda |
| Dedup review ready | Duplicate count, review URL | Phase 2 post-process |
| Phase error | Error message, task ID, log stream | ECS entrypoint error handler |
| Batch job failure | Batch ID, failure reason | Batch poller Lambda |
| Alarm triggered | Alarm name, metric, threshold | CloudWatch → SNS |

### Verify Email Subscription

```bash
# List subscriptions
aws sns list-subscriptions-by-topic \
  --topic-arn arn:aws:sns:us-east-1:340339225515:dev-wwii-alarms \
  --region us-east-1

# Add new subscriber
aws sns subscribe \
  --topic-arn arn:aws:sns:us-east-1:340339225515:dev-wwii-alarms \
  --protocol email --notification-endpoint you@example.com \
  --region us-east-1
```

---

## Container Insights

Enabled on the ECS cluster. Provides:
- Per-task CPU and memory utilization
- Network I/O (useful for detecting high NAT data transfer costs)
- Task lifecycle events
- Container-level metrics

**View:**
```bash
echo "https://us-east-1.console.aws.amazon.com/ecs/v2/clusters/dev-wwii-pipeline/metrics?region=us-east-1"
```

---

## Cost Monitoring

### AWS Budget

- **Monthly budget:** $75 (`PipelineBudget` in `cloudformation/storage.yaml`)
- **Alert threshold:** 80% actual spend ($60)
- **Notification:** SNS topic `dev-wwii-alarms` (email + Slack)

### Key Cost Drivers

| Service | Risk | Mitigation |
|---------|------|-----------|
| NAT Gateway | $0.045/hr if left running | `nat-teardown` (4 h cron), 2h max-age guardrail in openserp_manager, hourly `idle-backstop-reaper` |
| ECS Fargate | Spot interruption → relaunch → double cost | SIGTERM handler saves progress |
| Grok API | Large books = many API calls | Batch API (50% discount), DynamoDB cache, `batch.max_rounds: 8` cap per run |
| S3 data transfer | Phase 2/3 downloads | Incremental processing, manifest-scoped downloads |

### Check Current Month Spend

```bash
# Quick cost check (requires Cost Explorer API access)
aws ce get-cost-and-usage \
  --time-period Start=$(date -d "$(date +%Y-%m-01)" +%Y-%m-%d),End=$(date +%Y-%m-%d) \
  --granularity MONTHLY \
  --metrics BlendedCost \
  --region us-east-1 \
  --query 'ResultsByTime[0].Total.BlendedCost'
```

### Cost Runaway Detection

Signs of cost runaway:
1. NAT Gateway running for hours with no pipeline tasks
2. ECS tasks stuck in RUNNING (infinite loop or hung API call)
3. Repeated Spot interruptions causing relaunch loops

**Emergency cost stop:**
```bash
# Stop all tasks + tear down networking (force needs ALLOW_FORCE_DELETE=1 on nat-manager:
# RUNBOOK.md "Break-glass: force-delete the NAT")
bash scripts/stop_all_tasks.sh

aws lambda invoke --function-name dev-wwii-nat-manager \
  --payload '{"action": "delete", "force": true}' \
  --cli-binary-format raw-in-base64-out --region us-east-1 /tmp/out.json
```

---

## Log Analysis

### Log Groups

| Log Group | Source |
|-----------|--------|
| `/ecs/dev-wwii-pipeline` | Pipeline ECS tasks (Phase 0/1/2/3, import) |
| `/aws/batch/dev-wwii-chandra` | Chandra OCR jobs |
| `/aws/lambda/dev-wwii-ocr-merge` | OCR merge / promote Lambda |
| `/ecs/dev-wwii-openserp` | OpenSERP service |
| `/aws/lambda/dev-wwii-trigger` | Trigger Lambda |
| `/aws/lambda/dev-wwii-batch-poller` | Batch poller Lambda |
| `/aws/lambda/dev-wwii-nat-manager` | NAT manager Lambda |
| `/aws/lambda/dev-wwii-openserp-manager` | OpenSERP idle monitor |
| `/aws/lambda/dev-wwii-dedup-ui` | Dedup UI Lambda |
| `/aws/lambda/dev-wwii-mdreview-ui`, `/aws/lambda/dev-wwii-urlreview-ui` | OCR markdown-review and URL-review UI Lambdas |
| `/aws/lambda/dev-wwii-dedup-gate`, `/aws/lambda/dev-wwii-dedup-auth`, `/aws/lambda/dev-wwii-metrics` | Dedup gate, API authorizer, metrics Lambdas |
| `/ecs/dev-wwii-openserp-worker` | OpenSERP SQS worker service |
| `/ecs/dev-wwii-av-scan` | ClamAV scan task |
| `/aws/batch/dev-wwii-paddle` | Paddle OCR jobs |

### Common Log Queries

```bash
# Tail pipeline logs (last 5 min)
aws logs tail /ecs/dev-wwii-pipeline --follow --since 5m --region us-east-1

# Find errors in last hour
aws logs filter-log-events \
  --log-group-name /ecs/dev-wwii-pipeline \
  --start-time $(date -d '1 hour ago' +%s)000 \
  --filter-pattern "ERROR" \
  --region us-east-1 \
  --query 'events[].[timestamp,message]' --output text

# Check NAT lifecycle events
aws logs filter-log-events \
  --log-group-name /aws/lambda/dev-wwii-nat-manager \
  --start-time $(date -d '24 hours ago' +%s)000 \
  --filter-pattern "?create ?delete ?NAT" \
  --region us-east-1
```

### CloudWatch Insights Query

```
# Find long-running phases
fields @timestamp, @message
| filter @message like /phase.*complete/
| parse @message "* complete in *s" as phase, duration
| sort duration desc
| limit 20
```

---

## Metrics API

**Endpoint:** `GET https://{api-id}.execute-api.us-east-1.amazonaws.com/prod/metrics`  
**Auth:** Basic auth (same credentials as dedup UI)

Returns pipeline run history, entity counts, batch job metrics, and cost estimates.

```bash
# Get metrics URL
aws cloudformation describe-stacks --stack-name wwii-pipeline-dev --region us-east-1 \
  --query "Stacks[0].Outputs[?contains(OutputKey,'MetricsApi')].OutputValue" --output text
```

---

## S3 Lifecycle Rules (Cost Optimization)

| Rule | Prefix | Transition/Expiration |
|------|--------|----------------------|
| Temp cleanup | `tmp/` | Delete after 7 days |
| Cache expiry | `cache/` | Delete after 90 days |
| Output tiering | `output/` | → Standard-IA at 30 days → Glacier IR at 90 days |
| Version expiry | `tmp/`, `cache/`, `relocated/` rules | Noncurrent versions expire after 7-30 days (see `cloudformation/storage.yaml`) |
| Source PDFs | `source/`, `contentrepository/NARA/` | → Glacier IR at 30 days / 1 day |

---

## Health Checks

### Quick Pipeline Health

```bash
# 1. Any tasks running?
aws ecs list-tasks --cluster dev-wwii-pipeline --desired-status RUNNING --region us-east-1

# 2. NAT Gateway active?
aws ec2 describe-nat-gateways --filter "Name=tag:Name,Values=dev-nat" \
  --query 'NatGateways[?State!=`deleted`].[State,CreateTime]' --region us-east-1

# 3. Any stale locks?
aws dynamodb scan --table-name dev-wwii-api-cache \
  --filter-expression "begins_with(cache_key, :p)" \
  --expression-attribute-values '{":p":{"S":"lock#"}}' \
  --projection-expression "cache_key" --region us-east-1

# 4. Pending batch jobs?
aws dynamodb scan --table-name dev-wwii-api-cache \
  --filter-expression "begins_with(cache_key, :p) AND #s = :s" \
  --expression-attribute-values '{":p":{"S":"batch_job#"}, ":s":{"S":"pending"}}' \
  --expression-attribute-names '{"#s":"status"}' \
  --projection-expression "cache_key,batch_id" --region us-east-1

# 5. Alarms in ALARM state?
aws cloudwatch describe-alarms --state-value ALARM \
  --alarm-name-prefix "dev-wwii" --region us-east-1 \
  --query 'MetricAlarms[].AlarmName'
```

---

## Related

- [RUNBOOK.md](RUNBOOK.md) — Operational procedures
- [NETWORKING_LIFECYCLE.md](NETWORKING_LIFECYCLE.md) — NAT/VPC endpoint management
- [LAMBDA_FUNCTIONS.md](LAMBDA_FUNCTIONS.md) — EventBridge schedules and SNS topics
