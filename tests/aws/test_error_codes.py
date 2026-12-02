"""Check the AWS error codes the resource classes handle against botocore's service models.

AWS returns, in ``err.response["Error"]["Code"]``, the code that the service model gives
the exception, which is not always the exception's name: for query-protocol services
(ELBv2, SNS, ...) ``ListenerNotFoundException`` comes back as ``ListenerNotFound``.
Comparing with the exception's name then never matches. This test reads every module
under ``infrahouse_core.aws``, collects the codes compared with ``...["Error"]["Code"]``
and fails when a code is the name of an exception whose modeled code differs.

A module the walker can't fully read fails too, so a code can't go unchecked: a comparison
whose codes can't be resolved to literals, a module that reads ``["Code"]`` but compares
it with nothing found, or one with codes but no service.
"""

import ast
from pathlib import Path
from typing import Callable, Dict, List, Set, Union

import botocore.session
import pytest

import infrahouse_core.aws

AWS_PACKAGE_DIR = Path(infrahouse_core.aws.__file__).parent
MODULES = sorted(AWS_PACKAGE_DIR.rglob("*.py"))

Code = Union[str, int]


class HandledErrorCodes(ast.NodeVisitor):
    """Collect, from one module, the AWS services it calls and the error codes it compares with.

    - A service is the first string argument of a ``get_client(...)`` or ``*.client(...)`` call,
      or the second string argument of ``super().__init__(...)`` (the ``AWSResource`` contract).
    - An error-code expression is a ``[...]["Code"]`` subscript, a call that wraps one
      (``int(err.response["Error"]["Code"])``), or a variable assigned from either.
    - A code is a ``str`` or ``int`` literal compared with an error-code expression (``==``, ``!=``,
      ``in``, ``not in``), either in the comparison itself or through a name bound, anywhere in the
      module, to a literal: a string, number, tuple, list or set, or ``frozenset(...)`` / ``set(...)``
      / ``tuple(...)`` / ``list(...)`` of one.
    """

    _CONTAINER_CALLS = ("frozenset", "set", "tuple", "list")

    def __init__(self, source: str):
        self.services: Set[str] = set()
        self.codes: Set[Code] = set()
        self.reads_code = False
        self.unresolved: List[str] = []
        self._code_names: Set[str] = set()
        tree = ast.parse(source)
        self._bindings = self._literal_bindings(tree)
        self.visit(tree)

    # --- Public properties ---

    @property
    def coverage_problems(self) -> List[str]:
        """Reasons the module's codes can't all be checked; empty when they can."""
        problems = list(self.unresolved)
        if self.reads_code and not self.codes:
            problems.append('reads ["Code"] but no code compared with it was found')
        if self.codes and not self.services:
            problems.append(f"compares with codes {sorted(map(str, self.codes))} but no AWS service was found")
        return problems

    # --- Public methods ---

    def visit_Assign(self, node: ast.Assign) -> None:  # pylint: disable=invalid-name
        """Remember variables that hold an error code, e.g. ``code = err.response["Error"]["Code"]``."""
        if self._is_code_source(node.value):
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
        """Record codes compared with an error code; record the comparison as unresolved if none are found."""
        operands = [node.left, *node.comparators]
        if any(self._is_code_expression(operand) for operand in operands):
            found: Set[Code] = set()
            for operand in operands:
                if not self._is_code_expression(operand):
                    found |= self._literals(operand)
            if found:
                self.codes |= found
            else:
                self.unresolved.append(
                    f"line {node.lineno}: can't resolve the codes in {ast.unparse(node)!r} to literals"
                )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:  # pylint: disable=invalid-name
        """Note that the module reads an error code."""
        if self._is_code_subscript(node):
            self.reads_code = True
        self.generic_visit(node)

    # --- Private methods ---

    def _add_service(self, args: List[ast.expr], index: int) -> None:
        if len(args) > index and isinstance(args[index], ast.Constant) and isinstance(args[index].value, str):
            self.services.add(args[index].value)

    def _is_code_expression(self, node: ast.expr) -> bool:
        return self._is_code_source(node) or (isinstance(node, ast.Name) and node.id in self._code_names)

    def _is_code_source(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Call):
            return any(self._is_code_subscript(arg) for arg in node.args)
        return self._is_code_subscript(node)

    def _literals(self, node: ast.expr) -> Set[Code]:
        """The literal codes ``node`` stands for: inline, or bound to a name; empty if neither."""
        if isinstance(node, ast.Name):
            return set(self._bindings.get(node.id, set()))
        return self._literal_value(node)

    @staticmethod
    def _is_code_subscript(node: ast.expr) -> bool:
        return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "Code"

    @classmethod
    def _literal_bindings(cls, tree: ast.AST) -> Dict[str, Set[Code]]:
        """Map each name bound to a literal (module-level or local, plain or annotated) to its values."""
        bindings: Dict[str, Set[Code]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            values = cls._literal_value(value)
            if values:
                for target in targets:
                    if isinstance(target, ast.Name):
                        bindings.setdefault(target.id, set()).update(values)
        return bindings

    @classmethod
    def _literal_value(cls, node: ast.expr) -> Set[Code]:
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int)) and not isinstance(node.value, bool):
            return {node.value}
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return set().union(*(cls._literal_value(elt) for elt in node.elts))
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", None) in cls._CONTAINER_CALLS
            and len(node.args) == 1
            and not node.keywords
        ):
            return cls._literal_value(node.args[0])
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
    """The visitor sees direct, indirect and named-constant code comparisons, and the services a module uses."""
    source = """
_NOT_FOUND_CODES = frozenset({"NotFoundException", "QueueDoesNotExist"})


class Thing(AWSResource):
    def __init__(self, thing_id):
        super().__init__(thing_id, "elbv2")

    def delete(self):
        gone = ("TargetGroupNotFoundException",)
        try:
            get_client("sns").delete_topic(TopicArn="x")
        except ClientError as err:
            if err.response["Error"]["Code"] == "ListenerNotFoundException":
                return
            if err.response["Error"]["Code"] in _NOT_FOUND_CODES:
                return
            code = err.response["Error"]["Code"]
            if code in ("RuleNotFound", "LoadBalancerNotFoundException") or code in gone:
                return
            if int(err.response["Error"]["Code"]) == 404:
                return
            if self.state == "deleted":
                return
            raise
"""
    found = HandledErrorCodes(source)
    assert found.services == {"elbv2", "sns"}
    assert found.codes == {
        "ListenerNotFoundException",
        "NotFoundException",
        "QueueDoesNotExist",
        "RuleNotFound",
        "LoadBalancerNotFoundException",
        "TargetGroupNotFoundException",
        404,
    }
    assert not found.coverage_problems


def test_visitor_reports_unresolved_codes():
    """A comparison whose codes aren't literals in the module (e.g. an imported constant) is a problem."""
    source = """
from elsewhere import NOT_FOUND_CODES


class Thing(AWSResource):
    def __init__(self, thing_id):
        super().__init__(thing_id, "sns")

    @property
    def exists(self):
        try:
            self._client.get_topic_attributes(TopicArn="x")
        except ClientError as err:
            if err.response["Error"]["Code"] in NOT_FOUND_CODES:
                return False
            raise
        return True
"""
    problems = HandledErrorCodes(source).coverage_problems
    assert len(problems) == 2
    assert "can't resolve the codes" in problems[0] and "NOT_FOUND_CODES" in problems[0]
    assert problems[1] == 'reads ["Code"] but no code compared with it was found'


def test_visitor_reports_code_read_without_comparison():
    """A module that reads ["Code"] but never compares it with a code is a problem."""
    source = """
def code_of(err):
    return err.response["Error"]["Code"]
"""
    assert HandledErrorCodes(source).coverage_problems == ['reads ["Code"] but no code compared with it was found']


def test_visitor_reports_codes_without_service():
    """Codes without a service the walker can find can't be checked against a model: a problem."""
    source = """
def is_gone(err, client):
    return err.response["Error"]["Code"] == "NotFoundException"
"""
    assert HandledErrorCodes(source).coverage_problems == [
        "compares with codes ['NotFoundException'] but no AWS service was found"
    ]


@pytest.mark.parametrize("module", MODULES, ids=[str(m.relative_to(AWS_PACKAGE_DIR)) for m in MODULES])
def test_handled_error_codes_match_service_models(module, modeled_codes):  # pylint: disable=redefined-outer-name
    """Every code a module compares with is found, and one that names a modeled exception is its modeled code."""
    found = HandledErrorCodes(module.read_text())
    assert not found.coverage_problems, "\n".join(found.coverage_problems)
    wrong = []
    for service in sorted(found.services):
        codes = modeled_codes(service)
        for code in sorted(c for c in found.codes if isinstance(c, str)):
            if code in codes and codes[code] != code:
                wrong.append(f"{service}: compares with {code!r}, but AWS returns {codes[code]!r}")
    assert not wrong, "\n".join(wrong)
