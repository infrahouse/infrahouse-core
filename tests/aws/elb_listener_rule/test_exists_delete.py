"""Tests for ELBListenerRule.exists, ELBListenerRule.is_default and ELBListenerRule.delete()."""

import logging
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws import ELBListenerRule
from infrahouse_core.aws.elb_listener_rule import (
    ELBListenerRule as ELBListenerRuleFromModule,
)

RULE_ARN = (
    "arn:aws:elasticloadbalancing:us-east-1:123456789012:"
    "listener-rule/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2/9683b2d02a6cabee"
)
LOGGER = "infrahouse_core.aws.elb_listener_rule"


def _make_client_error(code, message="test"):
    """Helper to create a ClientError with a specific error code."""
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def _describe_rules_response(is_default):
    """A describe_rules response with the one rule this test module works with."""
    return {"Rules": [{"RuleArn": RULE_ARN, "IsDefault": is_default, "Priority": "default" if is_default else "1"}]}


def test_exported_from_aws_package():
    """ELBListenerRule is exported from infrahouse_core.aws."""
    assert ELBListenerRule is ELBListenerRuleFromModule


# -- rule_arn property --------------------------------------------------------


def test_rule_arn():
    """rule_arn returns the ARN passed to the constructor."""
    rule = ELBListenerRule(RULE_ARN)
    assert rule.rule_arn == RULE_ARN


# -- exists -------------------------------------------------------------------


@pytest.mark.parametrize("is_default", [False, True], ids=["non-default", "default"])
def test_exists_true(is_default):
    """exists returns True when the rule is found, default rule or not."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_rules.return_value = _describe_rules_response(is_default)

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert rule.exists is True
        mock_client.describe_rules.assert_called_once_with(RuleArns=[RULE_ARN])


def test_exists_not_found(elbv2_error):
    """exists returns False when RuleNotFoundException is raised."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_rules.side_effect = elbv2_error("RuleNotFoundException")

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert rule.exists is False


def test_exists_unexpected_error():
    """Unexpected errors from describe_rules are re-raised."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_rules.side_effect = _make_client_error("AccessDenied")

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            _ = rule.exists
        assert exc_info.value.response["Error"]["Code"] == "AccessDenied"


# -- is_default ---------------------------------------------------------------


@pytest.mark.parametrize("is_default", [False, True], ids=["non-default", "default"])
def test_is_default(is_default):
    """is_default returns the rule's IsDefault flag."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_rules.return_value = _describe_rules_response(is_default)

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert rule.is_default is is_default
        mock_client.describe_rules.assert_called_once_with(RuleArns=[RULE_ARN])


def test_is_default_not_found(elbv2_error):
    """is_default raises when the rule does not exist: there is no flag to report."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_rules.side_effect = elbv2_error("RuleNotFoundException")

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            _ = rule.is_default
        assert exc_info.value.response["Error"]["Code"] == "RuleNotFound"


# -- delete -------------------------------------------------------------------


def test_delete(caplog):
    """delete() calls delete_rule with the correct ARN and logs it."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            rule.delete()

    mock_client.delete_rule.assert_called_once_with(RuleArn=RULE_ARN)
    mock_client.describe_rules.assert_not_called()
    assert f"Deleted listener rule {RULE_ARN}" in caplog.text


def test_delete_not_found(elbv2_error, caplog):
    """delete() on a non-existent rule is a no-op."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_rule.side_effect = elbv2_error("RuleNotFoundException")

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            rule.delete()  # Should not raise

    assert f"Listener rule {RULE_ARN} does not exist." in caplog.text


def test_delete_default_rule(elbv2_error, caplog):
    """delete() on a default rule is a no-op that says so: the rule goes with its listener."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_rule.side_effect = elbv2_error("OperationNotPermittedException")
    mock_client.describe_rules.return_value = _describe_rules_response(is_default=True)

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            rule.delete()  # Should not raise

    mock_client.delete_rule.assert_called_once_with(RuleArn=RULE_ARN)
    mock_client.describe_rules.assert_called_once_with(RuleArns=[RULE_ARN])
    assert f"Listener rule {RULE_ARN} is the default rule of its listener" in caplog.text
    assert "deleted with the listener" in caplog.text


def test_delete_operation_not_permitted_non_default_rule(elbv2_error):
    """delete() re-raises OperationNotPermitted for a rule that is not the default rule."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_rule.side_effect = elbv2_error("OperationNotPermittedException")
    mock_client.describe_rules.return_value = _describe_rules_response(is_default=False)

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            rule.delete()
        assert exc_info.value.response["Error"]["Code"] == "OperationNotPermitted"


def test_delete_operation_not_permitted_rule_gone(elbv2_error, caplog):
    """delete() is a no-op when the rule is gone by the time OperationNotPermitted is checked."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_rule.side_effect = elbv2_error("OperationNotPermittedException")
    mock_client.describe_rules.side_effect = elbv2_error("RuleNotFoundException")

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            rule.delete()  # Should not raise

    assert f"Listener rule {RULE_ARN} does not exist." in caplog.text


def test_delete_unexpected_error():
    """delete() re-raises unexpected errors without describing the rule."""
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_rule.side_effect = _make_client_error("AccessDenied")

    with mock.patch.object(ELBListenerRule, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            rule.delete()
        assert exc_info.value.response["Error"]["Code"] == "AccessDenied"
    mock_client.describe_rules.assert_not_called()
