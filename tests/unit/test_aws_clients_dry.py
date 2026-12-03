"""The shared AWS helpers (src/utils/aws_clients.py, record_lock.condition_failed, config region)."""

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from src.utils import aws_clients
from src.utils.record_lock import condition_failed

_ENV = (
    "CACHE_TABLE",
    "ENV_NAME",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_LAMBDA_FUNCTION_NAME",
    "S3_BUCKET",
    "ECS_CONTAINER_METADATA_URI_V4",
    "ECS_CONTAINER_METADATA_URI",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(aws_clients, "_warned_no_table", [False])
    monkeypatch.setattr(aws_clients, "_logged_region", [False])


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "m"}}, "PutItem")


class TestCacheTableName:
    def test_default_uses_env_name(self, monkeypatch):
        assert aws_clients.cache_table_name() == "dev-wwii-api-cache"
        monkeypatch.setenv("ENV_NAME", "prod")
        assert aws_clients.cache_table_name() == "prod-wwii-api-cache"

    def test_config_beats_default(self):
        cfg = {"aws": {"cache_table": "from-config"}}
        assert aws_clients.cache_table_name(cfg) == "from-config"

    def test_env_beats_config(self, monkeypatch):
        monkeypatch.setenv("CACHE_TABLE", " from-env ")
        assert aws_clients.cache_table_name({"aws": {"cache_table": "c"}}) == "from-env"

    def test_blank_env_falls_through(self, monkeypatch):
        monkeypatch.setenv("CACHE_TABLE", "  ")
        assert aws_clients.cache_table_name() == "dev-wwii-api-cache"


class TestRegion:
    def test_default(self):
        assert aws_clients.get_aws_region() == "us-east-1"

    def test_aws_region_beats_default_region(self, monkeypatch):
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        assert aws_clients.get_aws_region() == "eu-west-1"
        monkeypatch.setenv("AWS_REGION", "ap-south-1")
        assert aws_clients.get_aws_region() == "ap-south-1"

    def test_config_only_when_no_env(self, monkeypatch):
        cfg = {"aws": {"region": "us-west-2"}}
        assert aws_clients.get_aws_region(cfg) == "us-west-2"
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        assert aws_clients.get_aws_region(cfg) == "eu-west-1"


class TestGetDynamoTable:
    def test_region_and_name_resolution(self, monkeypatch):
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        with mock.patch("boto3.resource") as res:
            aws_clients.get_dynamo_table()
        res.assert_called_once_with("dynamodb", region_name="eu-west-1")
        res.return_value.Table.assert_called_once_with("dev-wwii-api-cache")

    def test_explicit_args_and_client_config(self):
        sentinel = object()
        with mock.patch("boto3.resource") as res:
            aws_clients.get_dynamo_table(
                "t", region="us-west-1", client_config=sentinel
            )
        res.assert_called_once_with(
            "dynamodb", region_name="us-west-1", config=sentinel
        )
        res.return_value.Table.assert_called_once_with("t")


class TestAwsMode:
    def test_local_is_not_aws_mode(self):
        assert aws_clients.aws_mode({"aws": {"enabled": False}}) is False
        assert aws_clients.cache_table_or_none({"aws": {"enabled": False}}) is None

    def test_cache_table_alone_does_not_switch_modes(self, monkeypatch):
        monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
        assert aws_clients.aws_mode({}) is False
        with mock.patch("boto3.resource") as res:
            assert aws_clients.cache_table_or_none({"aws": {"enabled": False}}) is None
        res.assert_not_called()

    @pytest.mark.parametrize(
        "marker",
        [
            "AWS_LAMBDA_FUNCTION_NAME",
            "ECS_CONTAINER_METADATA_URI_V4",
            "ECS_CONTAINER_METADATA_URI",
        ],
    )
    def test_each_runtime_marker_alone_enables(self, monkeypatch, marker):
        monkeypatch.delenv("ECS_CONTAINER_METADATA_URI_V4", raising=False)
        monkeypatch.delenv("ECS_CONTAINER_METADATA_URI", raising=False)
        assert aws_clients.aws_mode({"aws": {"enabled": True}}) is True
        assert aws_clients.aws_mode({}) is False
        monkeypatch.setenv(marker, "x")
        assert aws_clients.aws_mode({}) is True

    def test_lambda_with_aws_enabled_false_gets_the_named_table(self, monkeypatch):
        monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
        monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
        with mock.patch("boto3.resource") as res:
            table = aws_clients.cache_table_or_none({"aws": {"enabled": False}})
        assert table is res.return_value.Table.return_value
        res.return_value.Table.assert_called_once_with("dev-wwii-api-cache")

    def test_ecs_task_gets_the_table_without_the_env_var(self, monkeypatch):
        monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", "http://169.254.170.2/v4/x")
        with mock.patch("boto3.resource") as res:
            table = aws_clients.cache_table_or_none({})
        assert table is res.return_value.Table.return_value

    def test_lambda_without_cache_table_returns_none_and_warns_once(self, monkeypatch):
        monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
        with (
            mock.patch("boto3.resource") as res,
            mock.patch("src.utils.observe.observe_warn") as warn,
        ):
            assert aws_clients.cache_table_or_none({}) is None
            assert aws_clients.cache_table_or_none({}) is None
        res.assert_not_called()
        warn.assert_called_once()
        assert "CACHE_TABLE" in warn.call_args.kwargs["note"]

    def test_url_registry_and_fetch_provenance_follow_the_one_predicate(
        self, monkeypatch
    ):
        from src.utils import fetch_provenance, url_registry

        monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
        monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
        with mock.patch("boto3.resource") as res:
            assert url_registry._table() is res.return_value.Table.return_value
            assert fetch_provenance._table() is res.return_value.Table.return_value


class TestRegionLog:
    def test_logged_once_in_aws_mode_only(self, monkeypatch, caplog):
        caplog.set_level("INFO", logger="src.utils.aws_clients")
        with mock.patch("boto3.resource"):
            aws_clients.get_dynamo_table("t")  # local: not logged
            assert "region resolved" not in caplog.text
            monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
            monkeypatch.setenv("AWS_REGION", "eu-west-1")
            aws_clients.get_dynamo_table("t")
            aws_clients.get_dynamo_table("t")
        with mock.patch("boto3.client"):
            aws_clients.get_s3()
        assert caplog.text.count("AWS region resolved to eu-west-1") == 1


class TestS3:
    def test_data_bucket_strips(self, monkeypatch):
        assert aws_clients.data_bucket() == ""
        monkeypatch.setenv("S3_BUCKET", "  my-bucket \n")
        assert aws_clients.data_bucket() == "my-bucket"

    def test_get_s3_region_and_retries(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        with mock.patch("boto3.client") as cl:
            aws_clients.get_s3()
        args, kwargs = cl.call_args
        assert args == ("s3",)
        assert kwargs["region_name"] == "eu-west-1"
        cfg = kwargs["config"]
        assert cfg.retries["mode"] == "adaptive"
        assert cfg.retries["max_attempts"] == 10
        assert (cfg.connect_timeout, cfg.read_timeout) == (10, 60)

    def test_get_s3_in_lambda_uses_the_small_budget(self, monkeypatch):
        monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
        with mock.patch("boto3.client") as cl:
            aws_clients.get_s3()
        cfg = cl.call_args.kwargs["config"]
        assert cfg.retries["max_attempts"] == 3
        assert (cfg.connect_timeout, cfg.read_timeout) == (5, 20)

    def test_get_s3_in_ecs_keeps_the_default_budget(self, monkeypatch):
        monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", "x")
        with mock.patch("boto3.client") as cl:
            aws_clients.get_s3()
        cfg = cl.call_args.kwargs["config"]
        assert cfg.retries["max_attempts"] == 10 and cfg.read_timeout == 60

    def test_s3_and_bucket(self, monkeypatch):
        assert aws_clients.s3_and_bucket() == (None, "")
        monkeypatch.setenv("S3_BUCKET", " b ")
        with mock.patch("boto3.client") as cl:
            client, bucket = aws_clients.s3_and_bucket()
        assert bucket == "b" and client is cl.return_value


class TestIsS3NotFound:
    @pytest.mark.parametrize("code", ["NoSuchKey", "404", "NotFound"])
    def test_not_found_codes(self, code):
        assert aws_clients.is_s3_not_found(_client_error(code)) is True

    @pytest.mark.parametrize("code", ["AccessDenied", "NoSuchBucket", "SlowDown", ""])
    def test_other_codes(self, code):
        assert aws_clients.is_s3_not_found(_client_error(code)) is False

    def test_no_response(self):
        assert aws_clients.is_s3_not_found(ValueError("x")) is False

    def test_response_none_does_not_raise(self):
        e = Exception("x")
        e.response = None  # type: ignore[attr-defined]
        assert aws_clients.is_s3_not_found(e) is False

    def test_class_name_double(self):
        class NoSuchKey(Exception):
            pass

        assert aws_clients.is_s3_not_found(NoSuchKey()) is True


class TestScanAny:
    def test_finds_on_a_later_page(self):
        table = mock.Mock()
        table.scan.side_effect = [
            {"Items": [], "LastEvaluatedKey": {"k": 1}},
            {"Items": [{"cache_key": "x"}]},
        ]
        assert aws_clients.scan_any(table, FilterExpression="f") is True
        assert table.scan.call_args_list[1].kwargs == {
            "FilterExpression": "f",
            "ExclusiveStartKey": {"k": 1},
        }

    def test_none_found(self):
        table = mock.Mock()
        table.scan.side_effect = [
            {"Items": [], "LastEvaluatedKey": {"k": 1}},
            {"Items": []},
        ]
        assert aws_clients.scan_any(table) is False
        assert table.scan.call_count == 2


class TestConditionFailed:
    def test_client_error_code(self):
        assert condition_failed(_client_error("ConditionalCheckFailedException"))

    def test_other_client_error(self):
        assert not condition_failed(_client_error("ProvisionedThroughputExceeded"))

    def test_class_name_double(self):
        class ConditionalCheckFailedException(Exception):
            pass

        assert condition_failed(ConditionalCheckFailedException("x"))

    def test_message_is_never_searched(self):
        assert not condition_failed(RuntimeError("ConditionalCheckFailedException"))

        class Boom(Exception):
            pass

        assert not condition_failed(Boom("ConditionalCheckFailed in the message"))

    def test_malformed_response(self):
        e = Exception("x")
        e.response = None  # type: ignore[attr-defined]
        assert not condition_failed(e)
        e.response = {"Error": None}  # type: ignore[attr-defined]
        assert not condition_failed(e)


class TestMovedCopies:
    def test_head_etag_survives_a_response_of_none(self):
        from src.utils import shared_record_upload as sru

        err = RuntimeError("boom")
        err.response = None  # type: ignore[attr-defined]
        s3 = mock.Mock()
        s3.head_object.side_effect = err
        with pytest.raises(RuntimeError):
            sru._head_etag(s3, "b", "k")
        s3.head_object.side_effect = _client_error("NotFound")
        assert sru._head_etag(s3, "b", "k") is None

    def test_put_retries_on_changed_or_removed_only(self):
        from src.utils import shared_record_upload as sru

        s3 = mock.Mock()
        for code in ("PreconditionFailed", "412", "NoSuchKey", "404"):
            s3.put_object.side_effect = _client_error(code)
            assert sru._put(s3, "b", "k", b"x", "e") is None
        s3.put_object.side_effect = _client_error("AccessDenied")
        with pytest.raises(ClientError):
            sru._put(s3, "b", "k", b"x", None)

    def test_upgrade_state_treats_notfound_as_absent(self):
        from src.schemas import upgrade_state

        assert upgrade_state._absent(_client_error("NotFound")) is True
        assert upgrade_state._absent(_client_error("AccessDenied")) is False

    def test_alert_window_and_outage_clear_use_condition_failed(self):
        from src.utils import source_outages

        table = mock.Mock()
        table.delete_item.side_effect = _client_error("ConditionalCheckFailedException")
        source_outages._clear(table, {"cache_key": "k"})  # already gone: no raise
        table.delete_item.side_effect = _client_error(
            "ProvisionedThroughputExceededException"
        )
        with pytest.raises(ClientError):
            source_outages._clear(table, {"cache_key": "k"})

    def test_observe_publish_uses_the_one_region_rule(self, monkeypatch):
        from src.utils import observe

        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        with mock.patch.object(observe, "_sns_client") as sns:
            assert observe.publish_alert("s", "m", topic_arn="arn") is True
        assert sns.call_args.args[0] == "eu-west-1"
