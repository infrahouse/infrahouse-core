"""Fixtures shared by the AWS resource tests."""

from typing import Callable, Dict

import boto3
import pytest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError


@pytest.fixture(scope="session")
def aws_error() -> Callable[[str, str], ClientError]:
    """
    Build the ``ClientError`` that botocore raises for a modeled AWS error.

    The factory takes a service name and the exception's shape name from that
    service's model (e.g. ``("sns", "NotFoundException")``) and returns an
    instance of the exception class botocore generates for it. ``Error.Code``
    comes from the service model, not from the test, so a class comparing
    against a wrong code fails its test.
    """
    clients: Dict[str, BaseClient] = {}

    def _make(service_name: str, shape_name: str) -> ClientError:
        if service_name not in clients:
            clients[service_name] = boto3.client(
                service_name,
                region_name="us-east-1",
                aws_access_key_id="testing",
                aws_secret_access_key="testing",
            )
        client = clients[service_name]
        # ``error_code`` is the modeled code, or the shape name when the model gives none (EFS and other
        # rest-json services), the same code botocore maps the exception class from.
        code = client.meta.service_model.shape_for(shape_name).error_code
        exception_class = getattr(client.exceptions, shape_name)
        return exception_class({"Error": {"Code": code, "Message": "test"}}, "test_operation")

    return _make


@pytest.fixture(scope="session")
def elbv2_error(aws_error) -> Callable[[str], ClientError]:  # pylint: disable=redefined-outer-name
    """``aws_error`` for the ``elbv2`` service: takes only the exception's shape name."""

    def _make(shape_name: str) -> ClientError:
        return aws_error("elbv2", shape_name)

    return _make


@pytest.fixture
def no_aws_environment(monkeypatch, tmp_path):
    """
    Clear every AWS credential, profile and region setting a test could otherwise pick up, so that a missed mock
    can't reach a real account, and the SDK settings that change a client's timeouts and retries.
    """
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_DEFAULT_REGION",
        "AWS_REGION",
        "AWS_DEFAULTS_MODE",
        "AWS_MAX_ATTEMPTS",
        "AWS_RETRY_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def dummy_session(no_aws_environment) -> boto3.Session:  # pylint: disable=redefined-outer-name,unused-argument
    """A real boto3 session in us-west-2 with dummy credentials. Making a client from it calls nothing."""
    return boto3.Session(aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="secret", region_name="us-west-2")


@pytest.fixture
def bounded_config() -> Config:
    """A client config like the registration Lambda's (issue #185): short timeouts and a single attempt."""
    return Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 1})
