"""
AWS classes.

AWS Region Resolution Order
===========================

When ``region=None`` is passed (or omitted):

1. For ``EC2Instance``: Attempts to read from instance metadata (if running on EC2).
2. For other classes: Relies on AWS SDK default resolution:

   a. ``AWS_DEFAULT_REGION`` environment variable
   b. ``AWS_REGION`` environment variable
   c. ``~/.aws/config`` file ``[default]`` region
   d. ``us-east-1`` (AWS SDK fallback)
"""

import hashlib
import inspect
import json
import sys
from logging import getLogger
from os import environ
from typing import Optional

import boto3
import requests
from boto3 import Session
from boto3.resources.base import ServiceResource
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    NoCredentialsError,
    SSOError,
    TokenRetrievalError,
)

from infrahouse_core.aws.config import AWSConfig
from infrahouse_core.aws.exceptions import IHAWSException
from infrahouse_core.aws.sso_login import aws_sso_login

VALUE_MAP = {
    "AWS_ACCESS_KEY_ID": "AccessKeyId",
    "AWS_SECRET_ACCESS_KEY": "SecretAccessKey",
    "AWS_SESSION_TOKEN": "SessionToken",
    # These are old s3.fs options
    # Soon they will be deprecated
    # https://github.com/s3fs-fuse/s3fs-fuse/pull/1729
    "AWSACCESSKEYID": "AccessKeyId",
    "AWSSECRETACCESSKEY": "SecretAccessKey",
    "AWSSESSIONTOKEN": "SessionToken",
}

LOG = getLogger(__name__)

# What AWS answers when it rejects the credentials themselves: they expired, or it doesn't know them. STS models only
# ExpiredTokenException; the other three are AWS's common errors, which no service model lists.
_EXPIRED_CREDENTIALS_CODES = frozenset({"ExpiredToken", "ExpiredTokenException"})
_CREDENTIAL_ERROR_CODES = frozenset(
    {"ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId", "UnrecognizedClientException"}
)


class _CredentialErrorMessage:
    """
    The one line :func:`get_aws_session` logs when it has no usable AWS credentials: where they came from, and what
    to do about it.
    """

    @classmethod
    def missing(cls, aws_config: AWSConfig, aws_profile: Optional[str]) -> str:
        """
        The message for credentials that botocore can't find (``NoCredentialsError``).

        :param aws_config: AWS config, for the list of profiles.
        :param aws_profile: The profile the session was for, or None if none was.
        :return: The message.
        """
        if aws_profile:
            what = (
                f"Profile '{aws_profile}' has no AWS credentials. Configure them for the profile, or pass another"
                " --aws-profile."
            )
        else:
            what = (
                "No AWS credentials found: none in the environment, no --aws-profile, and no 'default' profile."
                " Pass --aws-profile, or set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY."
            )
        return f"{what} {cls._profiles(aws_config)}"

    @staticmethod
    def rejected(code: str, aws_profile: Optional[str]) -> str:
        """
        The message for credentials AWS rejected with one of ``_CREDENTIAL_ERROR_CODES``.

        The credentials' source follows botocore's order: a profile passed to the session disables the environment's
        credentials; without one, the environment's credentials come before ``AWS_PROFILE`` and the instance or
        container role.

        :param code: The error code AWS answered with.
        :param aws_profile: The profile the session was for, or None if none was.
        :return: The message.
        """
        problem = "have expired" if code in _EXPIRED_CREDENTIALS_CODES else "are not valid"
        if aws_profile:
            return (
                f"The AWS credentials of profile '{aws_profile}' {problem} ({code}). Refresh the profile's"
                " credentials, or pass another --aws-profile."
            )
        if _has_env_credentials():
            return (
                f"The AWS credentials in the environment (AWS_ACCESS_KEY_ID) {problem} ({code}). Refresh them,"
                " unset AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN, or pass --aws-profile."
            )
        if environ.get("AWS_PROFILE"):
            return (
                f"The AWS credentials of profile '{environ['AWS_PROFILE']}' (from AWS_PROFILE) {problem} ({code})."
                " Refresh the profile's credentials, or pass --aws-profile."
            )
        return (
            f"The AWS credentials botocore found (no profile, none in the environment) {problem} ({code})."
            " Pass --aws-profile."
        )

    @staticmethod
    def _profiles(aws_config: AWSConfig) -> str:
        """The profiles to choose from, for the end of the message."""
        if not aws_config.profiles:
            return "No AWS profiles are configured."
        return f"Available profiles: {', '.join(aws_config.profiles)}."


class _RoleAssumption:  # pylint: disable=too-few-public-methods
    """
    The ``sts:AssumeRole`` call behind :func:`assume_role` and :func:`get_session`, so that both make it the same
    way and log a failure the same way.
    """

    @staticmethod
    def credentials(role_arn: str, session_name: str, region: Optional[str], session: Optional[Session]) -> dict:
        """
        Assume a role and return the ``Credentials`` of STS's answer.

        :param role_arn: Role to be assumed.
        :param session_name: Session name for the assumed role.
        :param region: Region of the STS client. If None, the session's region, or botocore's resolution without a
            session.
        :param session: Session whose credentials call ``AssumeRole`` (role chaining). If None, the default
            credentials do.
        :return: The ``Credentials`` dictionary: ``AccessKeyId``, ``SecretAccessKey``, ``SessionToken``,
            ``Expiration``.
        :raise ClientError: If STS refuses. One line is logged first: the role ARN, the AWS error code and message.
        """
        LOG.debug("Assuming role %s with session name %s", role_arn, session_name)
        sts = (
            session.client("sts", region_name=region)
            if session is not None
            else boto3.client("sts", region_name=region)
        )
        try:
            response = sts.assume_role(RoleArn=role_arn, RoleSessionName=session_name)
        except ClientError as err:
            error = err.response.get("Error", {})
            LOG.error(
                "Failed to assume role %s: %s: %s",
                role_arn,
                error.get("Code", "Unknown"),
                error.get("Message") or "No details provided",
            )
            raise
        # AccessKeyId is not secret, log it for debugging
        LOG.debug("Successfully assumed role %s (AccessKeyId: %s)", role_arn, response["Credentials"]["AccessKeyId"])
        return response["Credentials"]


def assume_role(
    role_arn: str,
    region: Optional[str] = None,
    session_name: Optional[str] = None,
    session: Optional[Session] = None,
) -> dict:
    """
    Assume a given role and return a dictionary with credentials.

    :param role_arn: Role to be assumed.
    :type role_arn: str
    :param region: AWS region name.
    :type region: str
    :param session_name: Session name for the assumed role. If None, auto-generated from caller context.
    :type session_name: str
    :param session: A boto3 session whose credentials assume the role, for role chaining. If None, the default
        credentials do. See :func:`get_session`.
    :type session: boto3.Session
    :return: A dictionary with three keys: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, and AWS_SESSION_TOKEN
    :rtype: dict
    :raise ClientError: If STS refuses, after logging one line with the role ARN, the AWS error code and message.
    """
    if session_name is None:
        # Auto-generate from caller context
        frame = inspect.stack()[1]
        module = inspect.getmodule(frame[0])
        caller = frame.function
        mod_name = module.__name__ if module else "infrahouse_core"
        session_name = f"{mod_name}.{caller}"

    try:
        credentials = _RoleAssumption.credentials(role_arn, session_name, region, session)
    except ClientError:
        LOG.debug(
            "To revert environment:\n%s",
            "\n".join([f"unset {key}" for key in VALUE_MAP]),
        )
        raise
    return {var: credentials.get(key) for var, key in VALUE_MAP.items()}


def get_aws_client(service_name: str, profile: str, region: str, session=None):
    """
    Get a client instance for an AWS service.

    :param service_name: AWS service e.g. ``ec2``.
    :param profile: AWS profile for authentication.
    :param region: AWS region.
    :param session: if an AWS session is passed, use it to create a client.
    :type session: Session
    :return: A client instance.
    """
    session = session or Session(region_name=region, profile_name=profile)
    # boto3 stubs use Literal types for service names; str works fine at runtime
    return session.client(service_name)  # type: ignore[arg-type]


def _has_env_credentials() -> bool:
    """Return True if AWS credentials are present in environment variables."""
    return bool(environ.get("AWS_ACCESS_KEY_ID") and environ.get("AWS_SECRET_ACCESS_KEY"))


def get_aws_session(aws_config: AWSConfig, aws_profile: str, aws_region: str, use_device_code: bool = False) -> Session:
    """
    Get an AWS session for a profile, logging in with SSO only when boto3 can't connect on its own.

    The session is first tried as a plain boto3 ``Session(profile_name=aws_profile)``. For a profile with an
    ``sso_session``, botocore reads the SSO token from the AWS CLI's shared token cache,
    ``~/.aws/sso/cache/<sha1 of the sso-session name>.json``, exchanges it for the profile's role credentials, and
    refreshes the token when it can. ``aws sso login``, ``aws`` and terraform share that token, so after one login no
    profile of the same sso-session asks for another approval.

    If botocore can't use the cached token, because there is none, the file is corrupt (not JSON, ``null``, or an
    ``expiresAt`` it can't parse), it expired and can't be refreshed, or AWS rejects it (e.g. the SSO session ended),
    it raises an ``SSOError`` or ``TokenRetrievalError``. Then :func:`~infrahouse_core.aws.sso_login.aws_sso_login`
    logs in and saves a new token, which replaces the file, as ``aws sso login`` does. botocore 1.45 reports a corrupt
    file as ``SSOTokenLoadError``, as it does a missing one; older versions let a ``KeyError`` or ``TypeError`` out.

    When there are no credentials at all (``NoCredentialsError``), or AWS rejects them because they expired or it
    doesn't know them (``ExpiredToken``, ``ExpiredTokenException``, ``InvalidClientTokenId``,
    ``UnrecognizedClientException``), it logs one error that says where the credentials came from, the environment or
    a profile, and what to do, and exits with status 1. Any other error is raised as it is.

    The session's region is ``aws_region``. If that is None, botocore resolves it, ``AWS_DEFAULT_REGION`` before the
    profile's ``region``, whether or not a login ran.

    The login uses the authorization-code flow with PKCE in the local browser, or the device flow when no browser on
    this machine can finish that: in an SSH session, on Linux without a browser, or when the browser or the local
    callback server can't start. ``use_device_code=True`` asks for the device flow, e.g. to approve on another device.

    :param aws_config: AWS config with the profile's SSO settings.
    :type aws_config: AWSConfig
    :param aws_profile: AWS profile. If None, the ``default`` profile is used when it exists and no credentials are
        set in the environment.
    :type aws_profile: str
    :param aws_region: Region for the session. If None, botocore resolves it.
    :type aws_region: str
    :param use_device_code: If an SSO login is needed, use the device flow instead of the browser on this machine.
    :type use_device_code: bool
    :return: An authenticated AWS session.
    :rtype: Session
    :raise IHAWSException: If an SSO login is needed and fails.
    :raise SystemExit: With status 1, if there are no credentials, or AWS rejects them as expired or unknown.
    :raise ClientError: If STS answers with any other error, e.g. ``AccessDenied``.
    """
    if aws_profile is None and not _has_env_credentials() and "default" in aws_config.profiles:
        aws_profile = "default"

    try:
        response = get_aws_client("sts", aws_profile, aws_region).get_caller_identity()
        LOG.info("Connected to AWS as %s", response["Arn"])

    except (SSOError, TokenRetrievalError) as err:
        if not aws_profile:
            LOG.error("Try to run ih-aws with --aws-profile option.")
            LOG.error("Available profiles:\n\t%s", "\n\t".join(aws_config.profiles))
            sys.exit(1)
        LOG.info("No usable SSO token for profile %s (%s). Logging in.", aws_profile, err)
        aws_session = aws_sso_login(aws_config, aws_profile, region=aws_region, use_device_code=use_device_code)
        response = get_aws_client("sts", aws_profile, aws_region, session=aws_session).get_caller_identity()
        LOG.info("Connected to AWS as %s", response["Arn"])
        return aws_session

    except NoCredentialsError:
        LOG.error(_CredentialErrorMessage.missing(aws_config, aws_profile))
        sys.exit(1)

    except ClientError as err:
        code = err.response["Error"]["Code"]
        if code not in _CREDENTIAL_ERROR_CODES:
            raise
        LOG.error(_CredentialErrorMessage.rejected(code, aws_profile))
        sys.exit(1)

    return boto3.Session(region_name=aws_region, profile_name=aws_profile)


def get_session(
    role_arn: Optional[str] = None,
    region: Optional[str] = None,
    session_name: Optional[str] = None,
    session: Optional[Session] = None,
) -> Session:
    """
    Get a boto3 session, optionally with assumed role credentials.

    Use this function when you need to create multiple clients or resources
    with the same credentials. For single client/resource creation, prefer
    :func:`get_client` or :func:`get_resource` instead.

    With ``role_arn``, the role is assumed by ``session``'s credentials when a session is given (role chaining:
    the role only has to trust the identity of ``session``), and by the default credentials otherwise.

    Without ``role_arn``, a given ``session`` is returned as it is. A boto3 session's region can't be changed, so
    ``region`` must then be None or ``session``'s own region; any other region raises ``ValueError``. For a client
    or resource in another region from the same session, use :func:`get_client` or :func:`get_resource`, which
    honour ``region``.

    :param role_arn: IAM role ARN to assume. If None, returns ``session``, or a default session if none is given.
    :type role_arn: str
    :param region: AWS region name, for the STS call and the returned session. If None, ``session``'s region when a
        session is given; otherwise botocore resolves it.
    :type region: str
    :param session_name: Session name for CloudTrail auditing. If None, auto-generated
        from caller context (module.function format).
    :type session_name: str
    :param session: An existing boto3 session whose credentials assume ``role_arn``. If None, the default
        credentials do.
    :type session: boto3.Session
    :return: A boto3 Session object.
    :rtype: boto3.Session
    :raise ClientError: If STS refuses to assume the role, after logging one line with the role ARN, the AWS error
        code and message.
    :raise ValueError: If ``session`` is given without ``role_arn`` and ``region`` isn't the session's region.

    Example::

        # With role assumption
        session = get_session(role_arn="arn:aws:iam::123456789012:role/MyRole")
        ec2 = session.client("ec2")
        s3 = session.resource("s3")

        # Without role assumption (uses default credentials)
        session = get_session(region="us-west-2")

        # Role chaining: role-b trusts only role-a, so role-a's session assumes it
        role_a = get_session(role_arn="arn:aws:iam::123456789012:role/role-a", region="us-west-2")
        role_b = get_session(role_arn="arn:aws:iam::123456789012:role/role-b", session=role_a)
    """
    if role_arn:
        if session_name is None:
            # Auto-generate from caller context for CloudTrail auditing
            frame = inspect.stack()[1]
            module = inspect.getmodule(frame[0])
            caller = frame.function
            mod_name = module.__name__ if module else "unknown_module"
            session_name = f"{mod_name}.{caller}"

        if session is not None and region is None:
            region = session.region_name
        credentials = _RoleAssumption.credentials(role_arn, session_name, region, session)
        assumed_session = boto3.Session(
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            region_name=region,
        )
        # Verify the assumed identity
        sts = assumed_session.client("sts", region_name=region)
        response = sts.get_caller_identity()
        LOG.debug("Assumed role: %s", json.dumps(response, indent=4))
        return assumed_session

    if session is not None:
        if region is not None and region != session.region_name:
            raise ValueError(
                f"Can't return the given session for region {region}: it is for region {session.region_name}, and"
                " a session's region can't be changed. Create the session with that region, or use get_client() or"
                " get_resource() with region=..."
            )
        return session

    return boto3.Session(region_name=region)


def get_client(  # pylint: disable=too-many-arguments
    service_name: str,
    role_arn: Optional[str] = None,
    region: Optional[str] = None,
    session_name: Optional[str] = None,
    session: Optional[Session] = None,
    *,
    config: Optional[Config] = None,
) -> BaseClient:
    """
    Get an AWS service client, optionally assuming a role.

    This is a convenience wrapper around :func:`get_session` for creating
    a single boto3 client.

    :param service_name: AWS service name (e.g., "ec2", "s3", "dynamodb").
    :type service_name: str
    :param role_arn: IAM role ARN to assume. If None, uses ``session``, or the default credentials if no session is
        given.
    :type role_arn: str
    :param region: AWS region name of the client. If None, the session's region.
    :type region: str
    :param session_name: Session name for CloudTrail auditing. If None, auto-generated.
    :type session_name: str
    :param session: An existing boto3 session. With ``role_arn``, its credentials assume the role (role chaining);
        without, the client is made from it directly, in ``region``. See :func:`get_session`.
    :type session: boto3.Session
    :param config: A botocore config for the returned client, e.g. its retries and its socket timeouts. It applies to
        that client only: the STS calls :func:`get_session` makes to assume ``role_arn`` keep botocore's defaults. If
        None, botocore's defaults. Keyword only.
    :type config: botocore.config.Config
    :return: A boto3 client for the specified service.
    :raise ClientError: If STS refuses to assume the role, after logging one line with the role ARN, the AWS error
        code and message.

    Example::

        # Cross-account access
        ec2 = get_client("ec2", role_arn="arn:aws:iam::123456789012:role/MyRole")

        # Same account, specific region
        s3 = get_client("s3", region="eu-west-1")

        # Role chaining: boto3_session is key-tester, and only key-tester can assume the probe role
        kms = get_client("kms", role_arn=probe_role_arn, region="us-west-2", session=boto3_session)

        # One attempt per call, and socket timeouts that fail a stalled connect or read. They don't bound a
        # call's total time: DNS resolution isn't under connect_timeout, and read_timeout is per wait for data.
        autoscaling = get_client(
            "autoscaling", config=Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 1})
        )
    """
    if role_arn or session is None:
        session = get_session(role_arn=role_arn, region=region, session_name=session_name, session=session)
    LOG.debug("Returning %s client in %s region", service_name, region or session.region_name)
    # boto3 stubs use Literal types for service names; str works fine at runtime
    return session.client(service_name, region_name=region, config=config)  # type: ignore[arg-type]


def get_resource(
    service_name: str,
    role_arn: Optional[str] = None,
    region: Optional[str] = None,
    session_name: Optional[str] = None,
    session: Optional[Session] = None,
) -> ServiceResource:
    """
    Get an AWS service resource, optionally assuming a role.

    This is a convenience wrapper around :func:`get_session` for creating
    a single boto3 resource. Use this for high-level AWS interfaces like
    DynamoDB Table or S3 Bucket objects.

    :param service_name: AWS service name (e.g., "dynamodb", "s3").
    :type service_name: str
    :param role_arn: IAM role ARN to assume. If None, uses ``session``, or the default credentials if no session is
        given.
    :type role_arn: str
    :param region: AWS region name of the resource. If None, the session's region.
    :type region: str
    :param session_name: Session name for CloudTrail auditing. If None, auto-generated.
    :type session_name: str
    :param session: An existing boto3 session. With ``role_arn``, its credentials assume the role (role chaining);
        without, the resource is made from it directly, in ``region``. See :func:`get_session`.
    :type session: boto3.Session
    :return: A boto3 resource for the specified service.
    :raise ClientError: If STS refuses to assume the role, after logging one line with the role ARN, the AWS error
        code and message.

    Example::

        # DynamoDB with cross-account access
        dynamodb = get_resource("dynamodb", role_arn="arn:aws:iam::123456789012:role/MyRole")
        table = dynamodb.Table("my-table")

        # S3 in specific region
        s3 = get_resource("s3", region="us-east-1")
        bucket = s3.Bucket("my-bucket")

        # Role chaining through an existing session
        dynamodb = get_resource("dynamodb", role_arn=probe_role_arn, session=boto3_session)
    """
    if role_arn or session is None:
        session = get_session(role_arn=role_arn, region=region, session_name=session_name, session=session)
    LOG.debug("Returning %s resource in %s region", service_name, region or session.region_name)
    # boto3 stubs use Literal types for service names; str works fine at runtime
    return session.resource(service_name, region_name=region)  # type: ignore[arg-type]


def get_credentials_from_profile() -> dict:
    """
    Another way to get AWS credentials is from EC2 instance metadata.

    :return: A dictionary with AWS_* variables.
    """
    LOG.debug("Using AWS credentials from instance metadata")
    url = "http://169.254.169.254/latest/meta-data/iam/security-credentials/"
    profile_name = requests.get(url, timeout=10).text
    LOG.debug("Profile name %s", profile_name)
    profile_data = requests.get(f"{url}/{profile_name}", timeout=10).json()
    profile_data["SessionToken"] = profile_data["Token"]

    return {var: profile_data.get(key) for var, key in VALUE_MAP.items()}


def get_credentials_from_environ() -> dict:
    """Yet another way to get credentials.

    If environment is already configured for AWS access, simply get the credential from the environment.
    This is a situation when a user configures AWS_* in their env.
    Or when a role has been assumed and AWS_* are configured.

    :return: A dictionary with AWS_* variables.
    """
    LOG.debug("Using AWS credentials from environment")
    return {
        "AWS_ACCESS_KEY_ID": environ.get("AWS_ACCESS_KEY_ID"),
        "AWS_SECRET_ACCESS_KEY": environ.get("AWS_SECRET_ACCESS_KEY"),
        "AWS_SESSION_TOKEN": environ.get("AWS_SESSION_TOKEN"),
        "AWSACCESSKEYID": environ.get("AWS_ACCESS_KEY_ID"),
        "AWSSECRETACCESSKEY": environ.get("AWS_SECRET_ACCESS_KEY"),
        "AWSSESSIONTOKEN": environ.get("AWS_SESSION_TOKEN"),
    }


def get_secret(secretsmanager_client, secret_name: str) -> str:
    """
    Retrieve a value of a secret by its name.
    """
    response = secretsmanager_client.get_secret_value(
        SecretId=secret_name,
    )
    # Log hash of secret value for verification without exposing the actual secret
    secret_value = response["SecretString"]
    secret_hash = hashlib.sha256(secret_value.encode()).hexdigest()[:16]
    LOG.debug("Successfully retrieved secret '%s' (value hash: %s)", secret_name, secret_hash)
    return secret_value


# Re-export resource classes for convenient access via ``from infrahouse_core.aws import ...``.
# These imports MUST stay at the bottom of the module to avoid circular-import errors
# (several submodules do ``from infrahouse_core.aws import get_client``).
# pylint: disable=wrong-import-position,cyclic-import
from infrahouse_core.aws.acm_certificate import ACMCertificate  # noqa: E402
from infrahouse_core.aws.asg import ASG  # noqa: E402
from infrahouse_core.aws.asg_instance import ASGInstance  # noqa: E402
from infrahouse_core.aws.cloudfront_cache_policy import (  # noqa: E402
    CloudFrontCachePolicy,
)
from infrahouse_core.aws.cloudfront_distribution import (  # noqa: E402
    CloudFrontDistribution,
)
from infrahouse_core.aws.cloudfront_function import CloudFrontFunction  # noqa: E402
from infrahouse_core.aws.cloudfront_response_headers_policy import (  # noqa: E402
    CloudFrontResponseHeadersPolicy,
)
from infrahouse_core.aws.cloudwatch_alarm import CloudWatchAlarm  # noqa: E402
from infrahouse_core.aws.cloudwatch_log_group import CloudWatchLogGroup  # noqa: E402
from infrahouse_core.aws.cognito_user_pool import CognitoUserPool  # noqa: E402
from infrahouse_core.aws.dynamodb import DynamoDBTable  # noqa: E402
from infrahouse_core.aws.ec2_instance import EC2Instance  # noqa: E402
from infrahouse_core.aws.ecr_repository import ECRImage, ECRRepository  # noqa: E402
from infrahouse_core.aws.ecs_service import ECSService  # noqa: E402
from infrahouse_core.aws.ecs_task_definition import ECSTaskDefinition  # noqa: E402
from infrahouse_core.aws.efs_file_system import EFSFileSystem  # noqa: E402
from infrahouse_core.aws.elastic_ip import ElasticIP  # noqa: E402
from infrahouse_core.aws.elasticache_cluster import ElastiCacheCluster  # noqa: E402
from infrahouse_core.aws.elb_listener import ELBListener  # noqa: E402
from infrahouse_core.aws.elb_listener_rule import ELBListenerRule  # noqa: E402
from infrahouse_core.aws.elb_load_balancer import ELBLoadBalancer  # noqa: E402
from infrahouse_core.aws.elb_target_group import ELBTargetGroup  # noqa: E402
from infrahouse_core.aws.emr_serverless_application import (  # noqa: E402
    EMRServerlessApplication,
)
from infrahouse_core.aws.eventbridge_rule import EventBridgeRule  # noqa: E402
from infrahouse_core.aws.iam_group import IAMGroup  # noqa: E402
from infrahouse_core.aws.iam_instance_profile import IAMInstanceProfile  # noqa: E402
from infrahouse_core.aws.iam_policy import IAMPolicy  # noqa: E402
from infrahouse_core.aws.iam_role import IAMRole  # noqa: E402
from infrahouse_core.aws.iam_user import IAMUser  # noqa: E402
from infrahouse_core.aws.internet_gateway import InternetGateway  # noqa: E402
from infrahouse_core.aws.kms_key import KMSKey  # noqa: E402
from infrahouse_core.aws.lambda_function import LambdaFunction  # noqa: E402
from infrahouse_core.aws.nat_gateway import NATGateway  # noqa: E402
from infrahouse_core.aws.opensearch_domain import OpenSearchDomain  # noqa: E402
from infrahouse_core.aws.rds_cluster import RDSCluster  # noqa: E402
from infrahouse_core.aws.rds_db_subnet_group import RDSDBSubnetGroup  # noqa: E402
from infrahouse_core.aws.rds_instance import RDSInstance  # noqa: E402
from infrahouse_core.aws.route53.zone import Zone  # noqa: E402
from infrahouse_core.aws.route_table import RouteTable  # noqa: E402
from infrahouse_core.aws.s3_bucket import S3Bucket  # noqa: E402
from infrahouse_core.aws.secretsmanager import Secret  # noqa: E402
from infrahouse_core.aws.security_group import SecurityGroup  # noqa: E402
from infrahouse_core.aws.sns_topic import SNSTopic  # noqa: E402
from infrahouse_core.aws.sqs_queue import SQSQueue  # noqa: E402
from infrahouse_core.aws.subnet import Subnet  # noqa: E402
from infrahouse_core.aws.vpc import VPC  # noqa: E402
from infrahouse_core.aws.vpc_endpoint import VPCEndpoint  # noqa: E402
from infrahouse_core.aws.vpc_flow_log import VPCFlowLog  # noqa: E402

__all__ = [
    "ACMCertificate",
    "ASG",
    "ASGInstance",
    "AWSConfig",
    "CloudFrontCachePolicy",
    "CloudFrontDistribution",
    "CloudFrontFunction",
    "CloudFrontResponseHeadersPolicy",
    "CloudWatchAlarm",
    "CloudWatchLogGroup",
    "CognitoUserPool",
    "DynamoDBTable",
    "EC2Instance",
    "ECRImage",
    "ECRRepository",
    "ECSService",
    "ECSTaskDefinition",
    "EFSFileSystem",
    "ElasticIP",
    "ElastiCacheCluster",
    "ELBListener",
    "ELBListenerRule",
    "ELBLoadBalancer",
    "ELBTargetGroup",
    "EMRServerlessApplication",
    "EventBridgeRule",
    "IAMGroup",
    "IAMInstanceProfile",
    "IAMPolicy",
    "IAMRole",
    "IAMUser",
    "IHAWSException",
    "InternetGateway",
    "KMSKey",
    "LambdaFunction",
    "NATGateway",
    "OpenSearchDomain",
    "RDSCluster",
    "RDSDBSubnetGroup",
    "RDSInstance",
    "RouteTable",
    "S3Bucket",
    "Secret",
    "SecurityGroup",
    "SNSTopic",
    "SQSQueue",
    "Subnet",
    "VPC",
    "VPCEndpoint",
    "VPCFlowLog",
    "Zone",
]
