"""Fixtures shared by the AWS resource tests."""

from typing import Callable, Dict

import boto3
import pytest
from botocore.client import BaseClient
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
