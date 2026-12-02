"""Tests for an ECR repository or image that ECR doesn't return (issue #177).

``DescribeRepositories`` and ``DescribeImages`` say so with ``RepositoryNotFoundException`` /
``ImageNotFoundException``; should they return an empty list instead, the wrappers treat that the same way.
``BatchGetImage`` doesn't raise for a missing image: it returns no image and lists the reason in ``failures``.
"""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.ecr_repository import ECRImage, ECRRepository
from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHECRException,
    IHECRImageNotFound,
    IHECRRepositoryNotFound,
)

REPO_NAME = "my-service"
TAG = "latest"
REPO_URI = "123456789012.dkr.ecr.us-west-2.amazonaws.com/my-service"
THROTTLED = ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "test_operation")


def _repository(*responses):
    """A repository whose ``describe_repositories`` returns (or raises) ``responses`` in turn."""
    client = mock.MagicMock()
    client.describe_repositories.side_effect = list(responses)
    repository = ECRRepository(REPO_NAME, region="us-west-2")
    repository._client_instance = client
    return repository


def _failure(code: str, reason: str) -> dict:
    return {"imageId": {"imageTag": TAG}, "failureCode": code, "failureReason": reason}


# -- ECRRepository.repository_uri / exists ------------------------------------------------


def test_repository_uri_raises_not_found_for_no_repositories():
    """No repository in the response: the error names the repository and the operation, never IndexError."""
    with pytest.raises(IHECRRepositoryNotFound) as exc_info:
        _ = _repository({"repositories": []}).repository_uri
    error = exc_info.value
    assert error.repository_name == REPO_NAME
    assert error.original_error is None
    assert error.response["Error"]["Code"] == "RepositoryNotFoundException"
    assert error.operation_name == "DescribeRepositories"
    assert REPO_NAME in str(error)


def test_repository_uri_raises_not_found_for_repository_not_found(aws_error):
    """ECR's own not-found error becomes the named one, chained to it, with its code and operation kept."""
    original = aws_error("ecr", "RepositoryNotFoundException")
    with pytest.raises(IHECRRepositoryNotFound) as exc_info:
        _ = _repository(original).repository_uri
    error = exc_info.value
    assert error.__cause__ is original
    assert error.original_error is original
    assert error.response["Error"]["Code"] == "RepositoryNotFoundException"
    assert error.operation_name == original.operation_name


def test_repository_uri_of_a_described_repository():
    """A described repository reports its URI."""
    assert _repository({"repositories": [{"repositoryUri": REPO_URI}]}).repository_uri == REPO_URI


def test_repository_uri_passes_other_errors_through():
    """An AWS error other than not-found reaches the caller unchanged."""
    with pytest.raises(ClientError) as exc_info:
        _ = _repository(THROTTLED).repository_uri
    assert exc_info.value is THROTTLED


def test_exists_is_false_for_no_repositories():
    """No repository in the response: the repository doesn't exist."""
    assert _repository({"repositories": []}).exists is False


def test_exists_is_true_for_a_described_repository():
    """A described repository exists."""
    assert _repository({"repositories": [{"repositoryUri": REPO_URI}]}).exists is True


# -- ECRImage.tag_image ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "failures, failure_code",
    [([], None), ([_failure("ImageNotFound", "Requested image not found")], "ImageNotFound")],
    ids=["no-failures", "image-not-found"],
)
def test_tag_image_raises_not_found_for_no_images(failures, failure_code):
    """No image in the response: the error names the image, the repository, the operation and the failure code."""
    client = mock.MagicMock()
    client.batch_get_image.return_value = {"images": [], "failures": failures}
    with pytest.raises(IHECRImageNotFound) as exc_info:
        ECRImage(client, REPO_NAME, tag=TAG).tag_image("v1.0")
    error = exc_info.value
    assert error.repository_name == REPO_NAME
    assert error.image_id == {"imageTag": TAG}
    assert error.failure_code == failure_code
    message = str(error)
    assert REPO_NAME in message and TAG in message
    assert "BatchGetImage returned no image" in message
    if failure_code:
        assert message.endswith(f": {failure_code}")
    client.put_image.assert_not_called()


def test_tag_image_reports_other_failures():
    """No image because of another failure (here KMS): not reported as a missing image, and the reason is given."""
    client = mock.MagicMock()
    client.batch_get_image.return_value = {"images": [], "failures": [_failure("KmsError", "KMS is unavailable")]}
    with pytest.raises(IHECRException) as exc_info:
        ECRImage(client, REPO_NAME, tag=TAG).tag_image("v1.0")
    assert not isinstance(exc_info.value, IHECRImageNotFound)
    assert not isinstance(exc_info.value, ClientError)
    assert "KmsError" in str(exc_info.value) and "KMS is unavailable" in str(exc_info.value)
    client.put_image.assert_not_called()


def test_tag_image_passes_other_errors_through():
    """An error from batch_get_image reaches the caller unchanged."""
    client = mock.MagicMock()
    client.batch_get_image.side_effect = THROTTLED
    with pytest.raises(ClientError) as exc_info:
        ECRImage(client, REPO_NAME, tag=TAG).tag_image("v1.0")
    assert exc_info.value is THROTTLED


# -- ECRImage.tags / digest: an empty list means what ImageNotFoundException means -------------


def test_tags_and_digest_for_no_image_details():
    """No image in the response: tags is empty and digest is None, as for ImageNotFoundException."""
    client = mock.MagicMock()
    client.describe_images.return_value = {"imageDetails": []}
    image = ECRImage(client, REPO_NAME, tag=TAG)
    assert image.tags == []
    assert image.digest is None
    assert image.exists is False


@pytest.mark.parametrize("attribute", ["tags", "digest"])
def test_tags_and_digest_pass_other_errors_through(attribute):
    """An AWS error other than not-found reaches the caller unchanged."""
    client = mock.MagicMock()
    client.describe_images.side_effect = THROTTLED
    with pytest.raises(ClientError) as exc_info:
        getattr(ECRImage(client, REPO_NAME, tag=TAG), attribute)
    assert exc_info.value is THROTTLED


# -- the exceptions ----------------------------------------------------------------------------


def test_repository_not_found_error_hierarchy():
    """An ECR error, and the ClientError callers that handle RepositoryNotFoundException already catch."""
    error = IHECRRepositoryNotFound(REPO_NAME)
    assert isinstance(error, IHECRException)
    assert isinstance(error, IHAWSException)
    assert isinstance(error, ClientError)


def test_image_not_found_error_hierarchy():
    """An ECR error, not a ClientError: BatchGetImage has no not-found error for callers to handle."""
    error = IHECRImageNotFound(REPO_NAME, {"imageTag": TAG}, "ImageNotFound")
    assert isinstance(error, IHECRException)
    assert isinstance(error, IHAWSException)
    assert not isinstance(error, ClientError)


@pytest.mark.parametrize(
    "error",
    [
        IHECRRepositoryNotFound(REPO_NAME),
        IHECRRepositoryNotFound(
            REPO_NAME,
            ClientError(
                {"Error": {"Code": "RepositoryNotFoundException", "Message": "not found"}}, "DescribeRepositories"
            ),
        ),
    ],
    ids=["empty-list", "repository-not-found"],
)
def test_repository_not_found_error_pickles(error):
    """The error pickles as itself, not as a plain ClientError."""
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert copy.repository_name == REPO_NAME
    assert copy.response == error.response
    assert copy.operation_name == error.operation_name
    assert str(copy) == str(error)


@pytest.mark.parametrize("failure_code", [None, "ImageNotFound"])
def test_image_not_found_error_pickles(failure_code):
    """The error pickles as itself, with the constructor's arguments."""
    error = IHECRImageNotFound(REPO_NAME, {"imageDigest": "sha256:abc"}, failure_code)
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is IHECRImageNotFound
    assert copy.repository_name == REPO_NAME
    assert copy.image_id == {"imageDigest": "sha256:abc"}
    assert copy.failure_code == failure_code
    assert str(copy) == str(error)
