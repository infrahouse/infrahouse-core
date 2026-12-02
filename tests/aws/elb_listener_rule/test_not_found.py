"""Tests for a listener rule that ELBv2 doesn't know (issue #177).

``DescribeRules`` says so with ``RuleNotFoundException`` (code ``RuleNotFound``). Should it ever return an empty
``Rules`` list instead, the wrapper treats that the same way rather than raising ``IndexError``.
"""

import logging
import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.elb_listener_rule import ELBListenerRule
from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHELBException,
    IHELBListenerRuleNotFound,
)

RULE_ARN = (
    "arn:aws:elasticloadbalancing:us-east-1:123456789012:"
    "listener-rule/app/my-lb/50dc6c495c0c9188/f2f7dc8efc522ab2/9683b2d02a6cabee"
)
LOGGER = "infrahouse_core.aws.elb_listener_rule"
NO_RULES = {"Rules": []}


def _rule(*responses, method="describe_rules"):
    """A rule whose client ``method`` returns (or raises) ``responses`` in turn."""
    client = mock.MagicMock()
    getattr(client, method).side_effect = list(responses)
    rule = ELBListenerRule(RULE_ARN, region="us-east-1")
    rule._client_instance = client
    return rule, client


# -- is_default ---------------------------------------------------------------------


def test_is_default_raises_not_found_for_no_rules():
    """No rule in the response: the error names the rule and the operation, never IndexError."""
    rule, _ = _rule(NO_RULES)
    with pytest.raises(IHELBListenerRuleNotFound) as exc_info:
        _ = rule.is_default
    error = exc_info.value
    assert error.rule_arn == RULE_ARN
    assert error.original_error is None
    assert error.response["Error"]["Code"] == "RuleNotFound"
    assert error.operation_name == "DescribeRules"
    assert RULE_ARN in str(error)


def test_is_default_raises_not_found_for_rule_not_found(elbv2_error):
    """ELBv2's own not-found error becomes the named one, chained to it, with its code and operation kept."""
    aws_error = elbv2_error("RuleNotFoundException")
    rule, _ = _rule(aws_error)
    with pytest.raises(IHELBListenerRuleNotFound) as exc_info:
        _ = rule.is_default
    error = exc_info.value
    assert error.__cause__ is aws_error
    assert error.original_error is aws_error
    assert error.response["Error"]["Code"] == "RuleNotFound"
    assert error.operation_name == aws_error.operation_name


@pytest.mark.parametrize("is_default", [False, True])
def test_is_default_of_a_described_rule(is_default):
    """A described rule reports whether it is the default one."""
    rule, _ = _rule({"Rules": [{"RuleArn": RULE_ARN, "IsDefault": is_default}]})
    assert rule.is_default is is_default


def test_is_default_passes_other_errors_through():
    """An AWS error other than not-found reaches the caller unchanged."""
    error = ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "DescribeRules")
    rule, _ = _rule(error)
    with pytest.raises(ClientError) as exc_info:
        _ = rule.is_default
    assert exc_info.value is error


# -- exists / delete ------------------------------------------------------------------


def test_exists_is_false_for_no_rules():
    """No rule in the response: the rule doesn't exist."""
    rule, _ = _rule(NO_RULES)
    assert rule.exists is False


def test_delete_after_operation_not_permitted_and_no_rules(elbv2_error, caplog):
    """delete() stays idempotent: a rule gone by the time it is described is logged as not existing."""
    rule, client = _rule(elbv2_error("OperationNotPermittedException"), method="delete_rule")
    client.describe_rules.return_value = NO_RULES
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rule.delete()
    assert "does not exist" in caplog.text


# -- the exception --------------------------------------------------------------------


def test_not_found_error_hierarchy():
    """An ELB error, and the ClientError callers that handle RuleNotFound already catch."""
    error = IHELBListenerRuleNotFound(RULE_ARN)
    assert isinstance(error, IHELBException)
    assert isinstance(error, IHAWSException)
    assert isinstance(error, ClientError)


@pytest.mark.parametrize("with_aws_error", [False, True], ids=["no-rules", "rule-not-found"])
def test_not_found_error_pickles(with_aws_error):
    """The error pickles as itself, not as a plain ClientError."""
    # A plain ClientError: the classes botocore generates per service don't pickle on their own.
    original = (
        ClientError({"Error": {"Code": "RuleNotFound", "Message": "One or more rules not found"}}, "DescribeRules")
        if with_aws_error
        else None
    )
    error = IHELBListenerRuleNotFound(RULE_ARN, original)
    copy = pickle.loads(pickle.dumps(error))
    assert isinstance(copy, IHELBListenerRuleNotFound)
    assert copy.rule_arn == RULE_ARN
    assert copy.response == error.response
    assert copy.operation_name == error.operation_name
    assert str(copy) == str(error)
