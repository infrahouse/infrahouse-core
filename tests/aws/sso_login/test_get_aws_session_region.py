"""
get_aws_session returns a session with the same region whether or not it had to log in (issue #162).

Against real botocore, with only the HTTP layer faked: the first call finds no SSO token and logs in, the second finds
the token the login saved. botocore resolves a region of None, AWS_DEFAULT_REGION before the profile's region, and
both sessions must agree with it.
"""

import pytest

from infrahouse_core.aws import aws_sso_login, get_aws_session

from .conftest import PROFILE_A

# The test config gives PROFILE_A this region.
PROFILE_REGION = "us-east-2"
ENVIRONMENT_REGION = "eu-central-1"


def regions_with_and_without_login(aws_config, oidc, fake_aws, aws_region):
    """The region of the session after a login, then of the one from the saved token, and the STS hosts called."""
    oidc.expect_pkce_login()
    after_login = get_aws_session(aws_config, PROFILE_A, aws_region)
    assert oidc.operations == ["RegisterClient", "CreateToken"], "the first call must log in"

    warm = get_aws_session(aws_config, PROFILE_A, aws_region)
    assert oidc.operations == ["RegisterClient", "CreateToken"], "the second call must not log in"

    return after_login.region_name, warm.region_name, fake_aws.sts_hosts


def test_aws_default_region_wins_with_and_without_login(aws_config, oidc, browser, fake_aws, monkeypatch):
    """The case from the issue: AWS_DEFAULT_REGION differs from the profile's region, and no region is passed."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", ENVIRONMENT_REGION)

    after_login, warm, sts_hosts = regions_with_and_without_login(aws_config, oidc, fake_aws, None)

    assert after_login == warm == ENVIRONMENT_REGION
    # The call after the login and the warm call each checked the identity in that region. The first try failed
    # while botocore resolved credentials (no SSO token yet), so it sent nothing to STS.
    assert sts_hosts == [f"sts.{ENVIRONMENT_REGION}.amazonaws.com"] * 2


def test_profile_region_without_aws_default_region(aws_config, oidc, browser, fake_aws):
    after_login, warm, _ = regions_with_and_without_login(aws_config, oidc, fake_aws, None)

    assert after_login == warm == PROFILE_REGION


@pytest.mark.parametrize("environment_region", [None, ENVIRONMENT_REGION])
def test_explicit_region_wins_with_and_without_login(
    aws_config, oidc, browser, fake_aws, monkeypatch, environment_region
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    if environment_region:
        monkeypatch.setenv("AWS_DEFAULT_REGION", environment_region)

    after_login, warm, _ = regions_with_and_without_login(aws_config, oidc, fake_aws, "ap-south-1")

    assert after_login == warm == "ap-south-1"


def test_aws_sso_login_leaves_the_region_to_botocore(aws_config, oidc, browser, monkeypatch):
    """aws_sso_login() itself no longer falls back to the profile's region before AWS_DEFAULT_REGION."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", ENVIRONMENT_REGION)
    oidc.expect_pkce_login()

    assert aws_sso_login(aws_config, PROFILE_A).region_name == ENVIRONMENT_REGION
