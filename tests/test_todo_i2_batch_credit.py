"""TODO review 2026-12-15 (partly done -> done), batch and credit: a server's Retry-After is capped
(item 1977), a batch row without a ttl stays live and a failed in_task update is an actionable
error (1979), and every spending launch watches the xAI balance with a funds-stop file (279).
"""

import os
import time
from unittest import mock

os.environ.setdefault("S3_BUCKET", "test-bucket")  # ecs_entrypoint reads it at import

import ecs_entrypoint as ee  # noqa: E402
from src.utils import http_pool, job_queue  # noqa: E402


def test_a_server_retry_after_is_capped():
    from urllib3.response import HTTPResponse

    retry = http_pool._CappedRetry(total=3, respect_retry_after_header=True)
    long_wait = HTTPResponse(body=b"", headers={"Retry-After": "3600"}, status=429)
    assert retry.get_retry_after(long_wait) == http_pool.MAX_RETRY_AFTER_S
    short_wait = HTTPResponse(body=b"", headers={"Retry-After": "5"}, status=429)
    assert retry.get_retry_after(short_wait) == 5.0


def test_the_rate_limit_session_uses_the_capped_retry():
    http_pool._sessions.clear()
    session = http_pool.get_session(retry_rate_limited=True)
    assert isinstance(
        session.get_adapter("https://x").max_retries, http_pool._CappedRetry
    )
    http_pool._sessions.clear()


def test_a_row_with_no_ttl_is_not_expired():
    now = time.time()
    for ttl in (None, 0, "", "nan-ish"):
        assert job_queue._expired(ttl, now) is False
    assert job_queue._expired(now - 10, now) is True
    assert job_queue._expired(now + 10, now) is False


def test_a_failed_in_task_update_is_an_actionable_error(monkeypatch):
    monkeypatch.setenv("ECS_TASK_ID", "t1")
    monkeypatch.setattr(job_queue, "_rounds_phase", lambda: "phase3")
    table = mock.Mock()
    table.update_item.side_effect = RuntimeError("throttled")
    monkeypatch.setattr(job_queue, "_get_table", lambda: table)
    said = []
    monkeypatch.setattr(job_queue, "observe_error", lambda *a, **k: said.append((a, k)))
    job_queue.mark_in_task("b1", "retrieved")
    ((args, kw),) = said
    assert args == ("batch", "in_task_update_failed") and "by hand" in kw["note"]


def test_every_spending_launch_watches_the_balance_with_a_stop_file(
    monkeypatch, tmp_path
):
    started, ran = [], []
    stop = tmp_path / "funds.stop"
    monkeypatch.setattr(ee, "_funds_stop_file", lambda: stop)

    class M:
        def stop(self):
            started.append("stopped")

    monkeypatch.setattr(
        ee, "_start_balance_monitor", lambda ph, f: started.append(f) or M()
    )
    monkeypatch.setattr(ee, "_run_child", lambda cmd, env: ran.append(env) or "r")
    env = {}
    assert ee._run_child_watched("phase3_enrich_data.py", ["x"], env) == "r"
    from src.utils import grok_models

    assert started == [stop, "stopped"] and ran[0][grok_models.FUNDS_STOP_ENV] == str(
        stop
    )


def test_run_submit_only_and_the_retrieve_rerun_use_the_watched_launch():
    src = ee.Path(ee.__file__).read_text()
    for fn in ("def run_submit_only(", "def run_retrieve_only("):
        i = src.index(fn)
        body = src[i : src.index("\ndef ", i + 10)]
        assert "_run_child_watched(" in body and "_run_child(cmd" not in body, fn
