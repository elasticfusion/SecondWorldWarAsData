"""The deploy updates every packaged Lambda, never a hand-kept list (2026-12-09: credit-check and
four others were left on their first package; the credit gate failed open)."""

import zipfile

from scripts import lambda_targets as lt


def _fn(name, handler, **kw):
    return {"FunctionName": name, "Handler": handler, "Runtime": "python3.12", **kw}


FNS = [
    _fn("dev-wwii-credit-check", "lambda_handlers.credit_check.handler"),
    _fn("dev-wwii-dedup-auth", "index.handler"),  # inline ZipFile
    _fn("dev-wwii-metrics", "scripts.view_metrics.handler"),
    _fn("prod-wwii-trigger", "lambda_handlers.trigger_handler.handler"),
    _fn("flumen-deploy", "lambda_handlers.x.handler"),
    _fn("dev-wwii-other-stack", "app.main.handler"),  # not this package's module
    {"FunctionName": "dev-wwii-image", "PackageType": "Image"},  # container image
    _fn("dev-wwii-node", "lambda_handlers.x.handler", Runtime="nodejs20.x"),
]


def test_targets_are_this_envs_packaged_functions_only():
    names = [f["FunctionName"] for f in lt.packaged_targets(FNS, "dev")]
    assert names == ["dev-wwii-credit-check", "dev-wwii-metrics"]


def test_a_handler_module_missing_from_the_package_is_named(tmp_path):
    (tmp_path / "lambda_handlers").mkdir()
    (tmp_path / "lambda_handlers" / "credit_check.py").write_text("")
    problems = lt.missing_handlers(lt.packaged_targets(FNS, "dev"), tmp_path)
    assert len(problems) == 1
    assert (
        "dev-wwii-metrics" in problems[0] and "scripts/view_metrics.py" in problems[0]
    )


def test_a_function_not_running_the_uploaded_package_is_named(tmp_path):
    z = tmp_path / "code.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("a.py", "x = 1\n")
    sha = lt.package_sha256(z)
    targets = [
        {"FunctionName": "dev-wwii-a", "CodeSha256": sha},
        {"FunctionName": "dev-wwii-b", "CodeSha256": "old"},
    ]
    problems = lt.stale_functions(targets, sha)
    assert len(problems) == 1 and problems[0].startswith("dev-wwii-b:")


def test_package_sha_matches_lambdas_code_sha256_format(tmp_path):
    import base64
    import hashlib

    z = tmp_path / "code.zip"
    z.write_bytes(b"abc")
    assert (
        lt.package_sha256(z)
        == base64.b64encode(hashlib.sha256(b"abc").digest()).decode()
    )


def test_no_function_found_is_an_error(monkeypatch, capsys):
    monkeypatch.setattr(lt, "_functions", lambda region: [])
    assert lt.main(["list", "--env", "dev"]) == 1
    assert "no dev-wwii-* Lambda" in capsys.readouterr().out


def test_the_update_script_has_no_hand_kept_function_list():
    text = open("scripts/update_lambdas.sh", encoding="utf-8").read()
    assert "lambda_targets.py list" in text
    assert "lambda_targets.py check-handlers" in text
    assert "lambda_targets.py verify" in text
    assert "for fn in dedup-gate" not in text
    assert "scripts/view_metrics.py" in text  # the metrics handler is packaged
