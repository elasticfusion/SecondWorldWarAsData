"""Every billed xAI call goes through the credit gate in src/grok_client.py (owner 2026-12-03:
"why isn't all cost gating going through the src/grok_client.py?").

GrokClient's live calls and batches were gated; four billed calls were not: the start-up credit
probe (ecs_entrypoint), the per-model preflight probe (grok_models), speech-to-text (web_video)
and the trigger Lambda's title-sameness question. They now use ``grok_client.one_shot_chat`` /
``billed_post``. The guard below fails on a billed xAI endpoint called from anywhere else.
"""

from __future__ import annotations

import ast
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import requests

from src import grok_client as gc
from src.utils import credit_gate, grok_models

ROOT = Path(__file__).resolve().parents[2]

# --- the guard ------------------------------------------------------------------------------------

# A billed xAI endpoint named anywhere but these is a call that skips the gate.
_BILLED_PATHS = (
    "chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/embeddings",
    "/v1/stt",
    "/v1/tts",
    "/v1/videos",
    "images/generations",
    "images/edits",
)
# A module naming one of these builds an xAI URL without the literal: it is checked like one
# that names x.ai.
_XAI_URL_NAMES = (
    "chat_url",
    "DEFAULT_CHAT_URL",
    "GROK_API_BASE_URL",
    "GROK_STT_URL",
    "API_BASE",
    "api_root",
)
_MAY_NAME_A_BILLED_PATH = {
    "src/grok_client.py": "the gate itself (GrokClient, one_shot_chat, billed_post)",
    "src/utils/xai_host.py": "the default chat URL (a host setting, sends nothing)",
    "src/utils/batch_api.py": "the batch JSONL's per-request url; the batch is reserved in "
    "GrokClient.submit_batch before it is uploaded",
    "src/ingestion/web_video.py": "the speech-to-text URL, sent through grok_client.billed_post",
}
# Raw HTTP sends allowed in a module that talks to xAI: none is billed per call.
_MAY_SEND_TO_XAI = {
    "src/grok_client.py": "the gate itself",
    "src/utils/batch_api.py": "batch transport (file upload, create, poll, retrieve); the "
    "batch's cost is reserved in GrokClient.submit_batch",
    "scripts/utils/batch_metrics.py": "GET /batches listing (free)",
}
_SENDS = {"post", "put", "request", "urlopen"}


_NOT_SHIPPED = ("tests", ".venv", "tmp", "node_modules", ".git", "__pycache__")


def _python_files():
    """Every Python file of the repo but the tests and tooling (ecs_modules, lambda_handlers, the
    root entrypoints, scripts, src, ...)."""
    for path in ROOT.rglob("*.py"):
        if not set(path.relative_to(ROOT).parts) & set(_NOT_SHIPPED):
            yield path


def _strings(tree):
    return [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def _sends(tree):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name in _SENDS:
                out.append(n.lineno)
    return out


def test_no_module_but_the_gate_names_a_billed_xai_endpoint():
    found = []
    for path in _python_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in _MAY_NAME_A_BILLED_PATH or "__pycache__" in rel:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # docstrings and comments may describe an endpoint; only code strings count
        docs = {
            ast.get_docstring(n, clean=False)
            for n in ast.walk(tree)
            if isinstance(
                n, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)
            )
        }
        for text in _strings(tree):
            if text not in docs and any(p in text for p in _BILLED_PATHS):
                found.append(f"{rel}: {text[:60]!r}")
    assert not found, (
        "a billed xAI endpoint is called outside src/grok_client.py, so cost.credit_gating does "
        f"not hold it; use grok_client.one_shot_chat / billed_post: {found}"
    )


def test_no_module_that_talks_to_xai_sends_raw_http_but_the_known_free_ones():
    found = []
    for path in _python_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in _MAY_SEND_TO_XAI or "__pycache__" in rel:
            continue
        text = path.read_text(encoding="utf-8")
        if "x.ai" not in text and not any(n in text for n in _XAI_URL_NAMES):
            continue
        lines = _sends(ast.parse(text))
        if lines:
            found.append(f"{rel}: lines {lines}")
    assert not found, (
        "a module that talks to xAI sends raw HTTP: route a billed call through "
        f"grok_client.billed_post, or list a free one in _MAY_SEND_TO_XAI with why: {found}"
    )


# --- the gate around one billed call -------------------------------------------------------------

_ON = {"cost": {"credit_gating": True, "budget_usd": 10}}


@pytest.fixture
def ledger(monkeypatch):
    """The credit gate's counter, recorded (no DynamoDB)."""
    calls = {"reserved": [], "released": [], "admit": True}

    def reserve(est, config=None):
        calls["reserved"].append(est)
        return calls["admit"]

    monkeypatch.setattr(credit_gate, "reserve", reserve)
    monkeypatch.setattr(
        credit_gate, "release", lambda amt, config=None: calls["released"].append(amt)
    )
    return calls


def _ok(status=200):
    return SimpleNamespace(status_code=status, text="", json=lambda: {"model": "m"})


def _chat(**kw):
    return gc.one_shot_chat(
        "k",
        "grok-4.3",
        [{"role": "user", "content": "hi"}],
        max_tokens=1,
        what="t",
        **kw,
    )


def test_a_billed_call_is_reserved_before_it_is_sent(ledger):
    with mock.patch("requests.post", return_value=_ok()) as post:
        _chat(config=_ON)
    assert len(ledger["reserved"]) == 1 and ledger["reserved"][0] > 0
    assert post.call_args.args[0] == gc.DEFAULT_CHAT_URL
    assert post.call_args.kwargs["json"]["max_tokens"] == 1
    assert ledger["released"] == []  # answered: billed


def test_a_held_call_stops_the_run_and_is_never_sent(ledger):
    ledger["admit"] = False
    with mock.patch("requests.post") as post:
        with pytest.raises(grok_models.GrokFundsExhausted):
            _chat(config=_ON)
    post.assert_not_called()


@pytest.mark.parametrize("status", [400, 402, 429, 500])
def test_an_error_answer_gives_the_reservation_back(ledger, status):
    with mock.patch("requests.post", return_value=_ok(status)):
        _chat(config=_ON)
    assert ledger["released"] == ledger["reserved"]


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectTimeout("slow to connect"),
        requests.exceptions.SSLError("tls"),
        requests.exceptions.InvalidURL("bad"),
        requests.exceptions.InvalidHeader("bad"),
    ],
)
def test_a_call_that_never_left_gives_it_back(ledger, error):
    with mock.patch("requests.post", side_effect=error):
        with pytest.raises(type(error)):
            _chat(config=_ON)
    assert ledger["released"] == ledger["reserved"]


def test_a_refused_connection_gives_it_back(ledger):
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    refused = requests.ConnectionError(
        MaxRetryError(None, "/", NewConnectionError(None, "refused"))
    )
    with mock.patch("requests.post", side_effect=refused):
        with pytest.raises(requests.ConnectionError):
            _chat(config=_ON)
    assert ledger["released"] == ledger["reserved"]


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("Connection aborted: RemoteDisconnected"),
        requests.exceptions.ChunkedEncodingError("cut"),
    ],
)
def test_a_connection_dropped_after_sending_keeps_it(ledger, error):
    """A large upload may have been processed and billed before the connection dropped."""
    with mock.patch("requests.post", side_effect=error):
        with pytest.raises(type(error)):
            _chat(config=_ON)
    assert ledger["released"] == []


def test_the_model_list_and_the_probes_use_one_host(monkeypatch):
    monkeypatch.setenv("GROK_API_BASE_URL", "https://proxy.example/v1/chat/completions")
    assert gc.api_root(None) == "https://proxy.example/v1"
    monkeypatch.delenv("GROK_API_BASE_URL")
    assert gc.api_root({}) == "https://api.x.ai/v1"


def test_ffprobe_is_never_given_an_option_or_a_url(monkeypatch, tmp_path):
    from src.ingestion import web_video as wv

    monkeypatch.chdir(tmp_path)
    (tmp_path / "-x.mp4").write_bytes(b"\0")
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return SimpleNamespace(stdout="3.5\n")

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffprobe")
    monkeypatch.setattr("subprocess.run", run)
    assert wv._ffprobe_seconds("-x.mp4") == 3.5
    argv = seen[0]
    assert argv[-2] == "-i" and argv[-1] == str(tmp_path / "-x.mp4")
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert wv._ffprobe_seconds("http://example.com/a.mp4") is None  # not a local file


def test_a_read_timeout_keeps_it(ledger):
    """The request may have been answered and billed."""
    with mock.patch("requests.post", side_effect=requests.ReadTimeout("slow")):
        with pytest.raises(requests.ReadTimeout):
            _chat(config=_ON)
    assert ledger["released"] == []


def test_gating_off_makes_no_reservation(ledger):
    with mock.patch("requests.post", return_value=_ok()):
        _chat(config={"cost": {"credit_gating": False}})
    assert ledger["reserved"] == []


def test_the_chat_url_follows_the_base_url_override(ledger, monkeypatch):
    monkeypatch.setenv("GROK_API_BASE_URL", "https://proxy.example/v1/chat/completions")
    with mock.patch("requests.post", return_value=_ok()) as post:
        _chat(config=_ON)
    assert post.call_args.args[0] == "https://proxy.example/v1/chat/completions"


def test_a_probe_is_estimated_with_its_own_max_tokens():
    small = gc.estimate_chat_usd(
        [{"role": "user", "content": "hi"}], "grok-4.3", {}, output_tokens=1
    )
    default = gc.estimate_chat_usd([{"role": "user", "content": "hi"}], "grok-4.3", {})
    assert 0 < small < default


# --- the four call sites -------------------------------------------------------------------------


def test_the_start_up_probe_is_gated(ledger, monkeypatch):
    monkeypatch.setenv(
        "S3_BUCKET", "test-bucket"
    )  # read when ecs_entrypoint is imported
    import ecs_entrypoint as ee

    monkeypatch.setenv("GROK_API_KEY", "k")
    sent = []
    monkeypatch.setattr(ee, "_alert_phase_stopped", lambda e, n, **k: sent.append(e))
    monkeypatch.setattr(ee, "_queue_followup", lambda cause, reason: cause)
    monkeypatch.setattr(gc, "_gate_config", lambda config: _ON)
    ledger["admit"] = False
    with mock.patch("requests.post") as post:
        with pytest.raises(SystemExit):
            ee._preflight_credit_check()
    post.assert_not_called()
    assert sent == ["grok_funding"]  # held like an xAI 402: the book waits for a top-up


def test_the_per_model_preflight_probe_is_gated(ledger, monkeypatch):
    monkeypatch.setattr(gc, "_gate_config", lambda config: _ON)
    listed = SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"models": [{"id": "grok-4.6"}]}
    )
    ledger["admit"] = False
    with (
        mock.patch("requests.get", return_value=listed),
        mock.patch("requests.post") as post,
    ):
        with pytest.raises(grok_models.GrokFundsExhausted):
            grok_models.preflight("k", {"grok-4.6"})
    post.assert_not_called()


def test_the_trigger_sameness_question_is_gated(ledger, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")  # boto3 clients at import
    import lambda_handlers.trigger_handler as th

    monkeypatch.setattr(gc, "_gate_config", lambda config: _ON)
    ledger["admit"] = False
    with mock.patch("requests.post") as post:
        with pytest.raises(grok_models.GrokFundsExhausted):
            th._sameness_call("k", "grok-4.3", [{"role": "user", "content": "x"}])
    post.assert_not_called()


def _wav(path: Path, seconds: float, rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(seconds * rate))
    return path


def test_speech_to_text_is_gated_by_its_audio_length(ledger, monkeypatch, tmp_path):
    from src.ingestion.web_video import GrokTranscriber

    monkeypatch.setenv("GROK_API_KEY", "k")
    clip = _wav(tmp_path / "a.wav", 36.0)  # 1% of an hour
    resp = SimpleNamespace(
        status_code=200, raise_for_status=lambda: None, json=lambda: {"words": []}
    )
    with mock.patch("requests.post", return_value=resp) as post:
        GrokTranscriber(config=_ON).transcribe(str(clip))
    assert ledger["reserved"] == [pytest.approx(credit_gate.STT_USD_PER_HOUR / 100)]
    assert post.call_args.kwargs["files"]["file"][0] == "a.wav"
    ledger["admit"] = False
    with mock.patch("requests.post") as post:
        with pytest.raises(grok_models.GrokFundsExhausted):
            GrokTranscriber(config=_ON).transcribe(str(clip))
    post.assert_not_called()


def test_a_wav_is_timed_exactly_and_an_unknown_file_by_its_size(
    monkeypatch, tmp_path, caplog
):
    from src.ingestion import web_video as wv

    assert wv.audio_seconds(str(_wav(tmp_path / "a.wav", 2.5))) == pytest.approx(2.5)
    mp3 = tmp_path / "b.mp3"
    mp3.write_bytes(b"\0" * 32_000)
    monkeypatch.setattr(wv, "_ffprobe_seconds", lambda p: None)
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()  # rate-limited per process: start this one fresh
    with caplog.at_level("WARNING"):
        assert wv.audio_seconds(str(mp3)) == pytest.approx(2.0)  # 128 kbit/s
    assert "stt.length_estimated" in caplog.text


def test_the_stt_price_and_its_override(caplog):
    assert credit_gate.estimate_stt_usd(3600) == pytest.approx(0.10)
    assert credit_gate.estimate_stt_usd(0) > 0  # at least one second
    cfg = {"api": {"grok": {"pricing": {"stt": {"usd_per_hour": 0.2}}}}}
    assert credit_gate.estimate_stt_usd(3600, cfg) == pytest.approx(0.2)
    bad = {"api": {"grok": {"pricing": {"stt": {"usd_per_hour": "lots"}}}}}
    with caplog.at_level("WARNING"):
        assert credit_gate.estimate_stt_usd(3600, bad) == pytest.approx(0.10)
    assert "bad_stt_price" in caplog.text


def test_a_non_https_url_is_refused_before_anything_is_reserved(ledger):
    with mock.patch("requests.post") as post:
        with pytest.raises(ValueError, match="non-https"):
            gc.billed_post(
                "http://api.x.ai/v1/chat/completions",
                api_key="k",
                estimate=lambda c: 1.0,
                what="t",
                config=_ON,
                json={},
            )
    post.assert_not_called()
    assert ledger["reserved"] == []


def test_each_billed_call_is_logged(ledger, caplog):
    with caplog.at_level("INFO"), mock.patch("requests.post", return_value=_ok(500)):
        _chat(config=_ON)
    assert (
        "credit_gate.billed_call status=ok http_status=500 what=t" in caplog.text
        and "released=True" in caplog.text
    )


def test_an_unreadable_config_is_said_and_nothing_is_sent(monkeypatch, caplog):
    import src.utils.config as cfg

    monkeypatch.setattr(gc, "_gate_config", gc._gate_config.real)  # conftest stubs it
    monkeypatch.setattr(
        cfg, "load_config", mock.Mock(side_effect=FileNotFoundError("x"))
    )
    with mock.patch("requests.post") as post, caplog.at_level("ERROR"):
        with pytest.raises(FileNotFoundError):
            _chat()
    post.assert_not_called()
    assert "credit_gate.config_unreadable" in caplog.text


def test_an_unknown_audio_length_is_held_not_cheapest():
    import math

    assert credit_gate.estimate_stt_usd(math.inf) == math.inf
    assert credit_gate.estimate_stt_usd(math.nan) == math.inf


def test_ffprobe_times_a_non_wav(monkeypatch, tmp_path):
    from src.ingestion import web_video as wv

    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"\0" * 100)
    monkeypatch.setattr(wv, "_ffprobe_seconds", lambda p: 42.0)
    assert wv.audio_seconds(str(clip)) == 42.0


def test_the_model_list_is_never_asked_in_clear(monkeypatch):
    monkeypatch.setenv("GROK_API_BASE_URL", "http://api.x.ai/v1/chat/completions")
    with mock.patch("requests.get") as get:
        with pytest.raises(ValueError, match="non-https"):
            grok_models.preflight("k", {"grok-4.3"})
    get.assert_not_called()


# --- one host for every xAI call -----------------------------------------------------------------

_MAY_NAME_THE_XAI_HOST = {"src/utils/xai_host.py": "DEFAULT_CHAT_URL, the one default"}


def test_no_module_but_the_gate_hard_codes_the_xai_inference_host():
    import re

    host = re.compile(r"//api\.x\.ai\b")
    found = []
    for path in _python_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in _MAY_NAME_THE_XAI_HOST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {
            ast.get_docstring(n, clean=False)
            for n in ast.walk(tree)
            if isinstance(
                n, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)
            )
        }
        found += [
            f"{rel}: {t[:60]!r}"
            for t in _strings(tree)
            if t not in docs and host.search(t)
        ]
    assert not found, (
        "the xAI host is hard-coded, so an api.grok.base_url / GROK_API_BASE_URL override would "
        f"split traffic across hosts; use grok_client.api_root(): {found}"
    )


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setenv("GROK_API_BASE_URL", "https://proxy.example/v1/chat/completions")
    return "https://proxy.example/v1"


def test_batch_calls_follow_the_host_setting(proxy):
    from src.utils import batch_api

    ok = SimpleNamespace(
        status_code=200, headers={}, text="", json=dict, raise_for_status=lambda: None
    )
    with mock.patch("requests.request", return_value=ok) as req:
        batch_api.xai_request("GET", "/batches/b1", "k", what="poll", timeout=5)
    assert req.call_args.args[1] == f"{proxy}/batches/b1"


def test_a_batch_call_is_never_sent_in_clear(monkeypatch):
    from src.utils import batch_api

    monkeypatch.setenv("GROK_API_BASE_URL", "http://api.x.ai/v1/chat/completions")
    with mock.patch("requests.request") as req:
        with pytest.raises(ValueError, match="non-https"):
            batch_api.xai_request("GET", "/batches/b1", "k", what="poll", timeout=5)
    req.assert_not_called()


def test_speech_to_text_and_the_key_lookup_follow_the_host_setting(proxy, monkeypatch):
    from src.ingestion.web_video import GrokTranscriber
    from src.utils import grok_balance

    monkeypatch.setenv("GROK_API_KEY", "k")
    monkeypatch.delenv("GROK_STT_URL", raising=False)
    assert GrokTranscriber().url == f"{proxy}/stt"
    assert grok_balance.api_key_url() == f"{proxy}/api-key"
    monkeypatch.setenv("GROK_STT_URL", "https://stt.example/v1/stt")
    assert (
        GrokTranscriber().url == "https://stt.example/v1/stt"
    )  # its own override still wins


def test_an_unreadable_config_falls_back_to_the_default_host(monkeypatch, caplog):
    import src.utils.config as cfg

    monkeypatch.delenv("GROK_API_BASE_URL", raising=False)
    from src.utils import xai_host

    monkeypatch.setattr(xai_host, "_URL_CONFIG", {})
    monkeypatch.setattr(cfg, "load_config", mock.Mock(side_effect=OSError("x")))
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    with caplog.at_level("WARNING"):
        assert gc.api_root() == "https://api.x.ai/v1"
    assert "grok.url_config_unreadable" in caplog.text


def test_the_batch_list_script_follows_the_host_setting(proxy):
    import json as _json

    from scripts.utils import batch_metrics as bm

    body = SimpleNamespace(read=lambda *a: _json.dumps({"batches": []}).encode())
    seen = []

    class _Resp:
        def __enter__(self):
            return body

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=30):
        seen.append(req.full_url)
        return _Resp()

    with mock.patch("urllib.request.urlopen", urlopen):
        bm.list_batches("k", max_pages=1)
    assert seen and seen[0].startswith(f"{proxy}/batches")


def test_the_host_comes_from_config_yaml_when_no_override(monkeypatch):
    import src.utils.config as cfg
    from src.utils import xai_host

    monkeypatch.delenv("GROK_API_BASE_URL", raising=False)
    monkeypatch.setattr(xai_host, "_URL_CONFIG", {})
    custom = {"api": {"grok": {"base_url": "https://us.example/v1/chat/completions"}}}
    load = mock.Mock(return_value=custom)
    monkeypatch.setattr(cfg, "load_config", load)
    assert xai_host.api_root() == "https://us.example/v1"
    assert xai_host.api_root() == "https://us.example/v1"
    assert load.call_count == 1  # read once per process


def test_a_failed_config_read_is_not_cached(monkeypatch):
    import src.utils.config as cfg
    from src.utils import xai_host

    monkeypatch.delenv("GROK_API_BASE_URL", raising=False)
    monkeypatch.setattr(xai_host, "_URL_CONFIG", {})
    load = mock.Mock(side_effect=OSError("x"))
    monkeypatch.setattr(cfg, "load_config", load)
    xai_host.api_root()
    xai_host.api_root()
    assert load.call_count == 2


def test_the_key_lookup_is_never_sent_in_clear(monkeypatch):
    from src.utils import grok_balance

    monkeypatch.setenv("GROK_API_BASE_URL", "http://api.x.ai/v1/chat/completions")
    with pytest.raises(ValueError, match="non-https"):
        grok_balance.api_key_url()


def test_the_batch_poller_path_does_not_import_grok_client():
    """The light host module keeps pydantic/tenacity out of the batch poller Lambda's poll."""
    import subprocess
    import sys

    code = (
        "import sys; from src.utils import batch_api, xai_host; xai_host.api_root({}); "
        "print('src.grok_client' in sys.modules)"
    )
    out = subprocess.run(  # nosec B603 - fixed argv
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.stdout.strip() == "False", out.stderr


def test_a_grok_client_never_sends_its_key_in_clear(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_BASE_URL", "http://api.x.ai/v1/chat/completions")
    with pytest.raises(ValueError, match="non-https"):
        gc.GrokClient(cache_dir=tmp_path, api_key="k")


def test_the_batch_list_script_runs_standalone():
    import subprocess
    import sys

    out = subprocess.run(  # nosec B603 - fixed argv
        [sys.executable, "scripts/utils/batch_metrics.py", "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
