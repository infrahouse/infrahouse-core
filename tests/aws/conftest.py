"""Fixtures shared by the AWS resource tests."""

from typing import Callable

import boto3
import pytest
from botocore.exceptions import ClientError


@pytest.fixture(scope="session")
def elbv2_error() -> Callable[[str], ClientError]:
    """
    Build the ``ClientError`` that botocore raises for a modeled ELBv2 error.

    The factory takes the exception's shape name from the ``elbv2`` service model
    (e.g. ``"ListenerNotFoundException"``) and returns an instance of the exception
    class botocore generates for it. ``Error.Code`` comes from the service model,
    not from the test, so a class comparing against a wrong code fails its test.
    """
    client = boto3.client(
        "elbv2",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )

    def _make(shape_name: str) -> ClientError:
        code = client.meta.service_model.shape_for(shape_name).metadata["error"]["code"]
        exception_class = getattr(client.exceptions, shape_name)
        return exception_class({"Error": {"Code": code, "Message": "test"}}, "test_operation")

    return _make
