"""Check the AWS error codes the resource classes handle against botocore's service models.

AWS returns, in ``err.response["Error"]["Code"]``, the code that the service model gives
the exception, which is not always the exception's name: for query-protocol services
(ELBv2, SNS, ...) ``ListenerNotFoundException`` comes back as ``ListenerNotFound``.
Comparing with the exception's name then never matches. This test reads every module
under ``infrahouse_core.aws``, collects the string codes compared with
``...["Error"]["Code"]`` (directly or through a variable assigned from it) and fails when
a code is the name of an exception whose modeled code differs.
"""

import ast
from pathlib import Path
from typing import Callable, Dict, List, Set

import botocore.session
import pytest

import infrahouse_core.aws

AWS_PACKAGE_DIR = Path(infrahouse_core.aws.__file__).parent
MODULES = sorted(AWS_PACKAGE_DIR.rglob("*.py"))


class HandledErrorCodes(ast.NodeVisitor):
    """Collect, from one module, the AWS services it calls and the error codes it compares with.

    A service is the first string argument of a ``get_client(...)`` or ``*.client(...)`` call,
    or the second string argument of ``super().__init__(...)`` (the ``AWSResource`` contract).
    """

    def __init__(self, source: str):
        self.services: Set[str] = set()
        self.codes: Set[str] = set()
        self._code_names: Set[str] = set()
        self.visit(ast.parse(source))

    def visit_Assign(self, node: ast.Assign) -> None:  # pylint: disable=invalid-name
        """Remember variables that hold an error code, e.g. ``code = err.response["Error"]["Code"]``."""
        if self._is_code_subscript(node.value):
            self._code_names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:  # pylint: disable=invalid-name
        """Record the service a client is created for."""
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in ("client", "get_client"):
            self._add_service(node.args, 0)
        elif (
            name == "__init__" and isinstance(func.value, ast.Call) and getattr(func.value.func, "id", None) == "super"
        ):
            self._add_service(node.args, 1)
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:  # pylint: disable=invalid-name
        """Record string codes compared with an error code (``==``, ``!=``, ``in``, ``not in``)."""
        operands = [node.left, *node.comparators]
        if any(self._is_code_expression(operand) for operand in operands):
            for operand in operands:
                self.codes.update(self._strings(operand))
        self.generic_visit(node)

    def _add_service(self, args: List[ast.expr], index: int) -> None:
        if len(args) > index and isinstance(args[index], ast.Constant) and isinstance(args[index].value, str):
            self.services.add(args[index].value)

    def _is_code_expression(self, node: ast.expr) -> bool:
        return self._is_code_subscript(node) or (isinstance(node, ast.Name) and node.id in self._code_names)

    @staticmethod
    def _is_code_subscript(node: ast.expr) -> bool:
        return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "Code"

    @staticmethod
    def _strings(node: ast.expr) -> Set[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return {elt.value for elt in node.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)}
        return set()


@pytest.fixture(scope="module")
def modeled_codes() -> Callable[[str], Dict[str, str]]:
    """Return a lookup: service name -> ``{exception shape name: modeled error code}``, cached per service."""
    cache: Dict[str, Dict[str, str]] = {}

    def _lookup(service: str) -> Dict[str, str]:
        if service not in cache:
            model = botocore.session.get_session().get_service_model(service)
            cache[service] = {
                shape.name: shape.metadata.get("error", {}).get("code", shape.name)
                for shape in (model.shape_for(name) for name in model.shape_names)
                if shape.metadata.get("exception")
            }
        return cache[service]

    return _lookup


def test_visitor_finds_codes_and_services():
    """The visitor sees direct and indirect code comparisons, and the services a module uses."""
    source = """
class Thing(AWSResource):
    def __init__(self, thing_id):
        super().__init__(thing_id, "elbv2")

    def delete(self):
        try:
            get_client("sns").delete_topic(TopicArn="x")
        except ClientError as err:
            if err.response["Error"]["Code"] == "ListenerNotFoundException":
                return
            code = err.response["Error"]["Code"]
            if code in ("RuleNotFound", "NotFoundException"):
                return
            if self.state == "deleted":
                return
            raise
"""
    found = HandledErrorCodes(source)
    assert found.services == {"elbv2", "sns"}
    assert found.codes == {"ListenerNotFoundException", "RuleNotFound", "NotFoundException"}


@pytest.mark.parametrize("module", MODULES, ids=[str(m.relative_to(AWS_PACKAGE_DIR)) for m in MODULES])
def test_handled_error_codes_match_service_models(module, modeled_codes):  # pylint: disable=redefined-outer-name
    """A handled code that names a modeled exception must be that exception's modeled code."""
    found = HandledErrorCodes(module.read_text())
    wrong = []
    for service in sorted(found.services):
        codes = modeled_codes(service)
        for code in sorted(found.codes):
            if code in codes and codes[code] != code:
                wrong.append(f"{service}: compares with {code!r}, but AWS returns {codes[code]!r}")
    assert not wrong, "\n".join(wrong)
