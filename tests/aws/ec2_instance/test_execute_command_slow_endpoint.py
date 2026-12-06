"""
Regression tests for issue #189: ``execute_command()``'s timeouts hold when the time runs out during an SSM call.

The SSM client is a real boto3 client talking to a local HTTP server, because the bug was in botocore's socket read.
The SIGALRM-based ``timeout()`` raised ``TimeoutError`` from inside that read; since Python 3.10 ``socket.timeout`` is
``TimeoutError``, so urllib3 took it for a read timeout and botocore retried the request. The alarm is one-shot, so
the wait then ran on with no limit. A MagicMock has no socket to read from and can't show this.

The server answers as if the command had been sent and had finished once ``FINAL_ANSWER_AFTER`` seconds have passed.
Code that loses its timeout then returns, and the test fails with "DID NOT RAISE" instead of hanging.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator, List, Optional, Tuple
from unittest.mock import MagicMock

import boto3
import pytest

from infrahouse_core.aws.ec2_instance import EC2Instance

INSTANCE_ID = "i-0123456789abcdef0"
COMMAND_ID = "11111111-2222-3333-4444-555555555555"

# The server holds the first request of the slow operation this long; the tests give execute_command() a shorter
# timeout, so the time runs out while that request is in flight.
SLOW_SECONDS = 3
TIMEOUT_SECONDS = 1

# Once this long has passed since the server started, SendCommand returns a command ID and GetCommandInvocation
# reports Success. Before that, SendCommand (on an instance that isn't ready) answers InvalidInstanceId and
# GetCommandInvocation InProgress.
FINAL_ANSWER_AFTER = 6

# A finished command is done by then, and the deadline code raises well before it. Code that loses its timeout
# can't raise at all, so this limit is only a guard against a wait that runs on too long.
JOIN_SECONDS = 30


class FakeSSM:
    """
    The SSM side of the local endpoint: what each request gets, and which requests came.

    :param slow_operation: The operation whose first request is held ``SLOW_SECONDS``, or ``None``.
    :param instance_ready: Whether ``SendCommand`` returns a command ID right away. If not, it answers
        ``InvalidInstanceId`` until ``final_answer_after`` seconds have passed.
    :param final_answer_after: Seconds after which the command is sent and finished.
    """

    def __init__(self, slow_operation: Optional[str], instance_ready: bool, final_answer_after: float):
        self._slow_operation = slow_operation
        self._instance_ready = instance_ready
        self._final_answer_after = final_answer_after
        self._started = time.monotonic()
        self._lock = threading.Lock()
        # The error code comes from botocore's model, as the client parses it.
        self._invalid_instance_code = (
            boto3.client("ssm", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
            .meta.service_model.shape_for("InvalidInstanceId")
            .error_code
        )
        self.requests: List[str] = []

    def answer(self, operation: str) -> Tuple[int, dict]:
        """
        Answer one request.

        :param operation: The operation, from the request's ``X-Amz-Target``.
        :return: The HTTP status and the JSON body.
        """
        with self._lock:
            first = operation not in self.requests
            self.requests.append(operation)
        if first and operation == self._slow_operation:
            time.sleep(SLOW_SECONDS)
        final = time.monotonic() - self._started >= self._final_answer_after

        if operation == "SendCommand":
            if self._instance_ready or final:
                return 200, {"Command": {"CommandId": COMMAND_ID, "InstanceIds": [INSTANCE_ID]}}
            return 400, {"__type": self._invalid_instance_code, "message": "Instances not in a valid state"}

        if operation == "GetCommandInvocation":
            invocation = {"CommandId": COMMAND_ID, "InstanceId": INSTANCE_ID}
            if final:
                invocation.update(
                    Status="Success", ResponseCode=0, StandardOutputContent="done\n", StandardErrorContent=""
                )
            else:
                invocation.update(
                    Status="InProgress", ResponseCode=-1, StandardOutputContent="", StandardErrorContent=""
                )
            return 200, invocation

        return 400, {"__type": "UnknownOperationException", "message": operation}


class _Handler(BaseHTTPRequestHandler):
    """Hands each request to the server's ``FakeSSM`` and sends its answer."""

    def do_POST(self):  # pylint: disable=invalid-name
        """Answer an SSM request (the JSON protocol: every operation is a POST)."""
        self.rfile.read(int(self.headers["Content-Length"]))
        operation = self.headers["X-Amz-Target"].rsplit(".", 1)[-1]
        status, body = self.server.fake_ssm.answer(operation)
        payload = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/x-amz-json-1.1")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # The client gave up on this request: what botocore does when an alarm cuts its read.
            pass

    def log_message(self, *args):  # pylint: disable=arguments-differ
        """Keep the server quiet."""


@pytest.fixture(name="ssm_endpoint")
def fixture_ssm_endpoint(no_aws_environment) -> Iterator:  # pylint: disable=unused-argument
    """
    Start a local SSM endpoint on 127.0.0.1; yield a function that sets it up and returns an instance using it.

    ``no_aws_environment`` clears the SDK settings (``AWS_MAX_ATTEMPTS``, ``AWS_RETRY_MODE``, ...) that would change
    the client's retries, which the bug depends on.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def _start(
        slow_operation: Optional[str], instance_ready: bool, final_answer_after: float = FINAL_ANSWER_AFTER
    ) -> Tuple[EC2Instance, FakeSSM]:
        server.fake_ssm = FakeSSM(slow_operation, instance_ready, final_answer_after)
        instance = EC2Instance(instance_id=INSTANCE_ID, region="us-east-1")
        instance._ssm_client = boto3.client(  # pylint: disable=protected-access
            "ssm",
            region_name="us-east-1",
            endpoint_url=f"http://127.0.0.1:{server.server_port}",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        # The instance is starting, so _send_command() keeps trying on InvalidInstanceId.
        ec2_client = MagicMock()
        ec2_client.describe_instances.return_value = {"Reservations": [{"Instances": [{"State": {"Name": "pending"}}]}]}
        instance._ec2_client = ec2_client  # pylint: disable=protected-access
        return instance, server.fake_ssm

    yield _start
    server.shutdown()
    server.server_close()


def test_execution_timeout_runs_out_during_get_command_invocation(ssm_endpoint):
    """
    The first GetCommandInvocation answers after 3 seconds; execution_timeout is 1 second.

    execute_command() raises TimeoutError once that call returns, and the slow request is not sent again.
    """
    instance, fake_ssm = ssm_endpoint(slow_operation="GetCommandInvocation", instance_ready=True)

    start = time.monotonic()
    with pytest.raises(TimeoutError) as exc_info:
        instance.execute_command("echo hello", execution_timeout=TIMEOUT_SECONDS)
    elapsed = time.monotonic() - start

    assert fake_ssm.requests == ["SendCommand", "GetCommandInvocation"]
    assert elapsed < FINAL_ANSWER_AFTER
    message = str(exc_info.value)
    assert COMMAND_ID in message
    assert INSTANCE_ID in message
    assert f"{TIMEOUT_SECONDS} seconds" in message


def test_send_timeout_runs_out_during_send_command(ssm_endpoint):
    """
    SendCommand answers InvalidInstanceId, the first time after 3 seconds; send_timeout is 1 second.

    execute_command() raises TimeoutError once that call returns, and the slow request is not sent again.
    """
    instance, fake_ssm = ssm_endpoint(slow_operation="SendCommand", instance_ready=False)

    start = time.monotonic()
    with pytest.raises(TimeoutError) as exc_info:
        instance.execute_command("echo hello", send_timeout=TIMEOUT_SECONDS)
    elapsed = time.monotonic() - start

    assert fake_ssm.requests == ["SendCommand"]
    assert elapsed < FINAL_ANSWER_AFTER
    message = str(exc_info.value)
    assert INSTANCE_ID in message
    assert f"{TIMEOUT_SECONDS} seconds" in message


def test_execute_command_in_a_worker_thread(ssm_endpoint):
    """execute_command() works outside the main thread, where signal.signal() raises ValueError."""
    instance, fake_ssm = ssm_endpoint(slow_operation=None, instance_ready=True, final_answer_after=0)

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(instance.execute_command, "echo hello").result(timeout=JOIN_SECONDS)

    assert result == (0, "done\n", "")
    assert fake_ssm.requests == ["SendCommand", "GetCommandInvocation"]


def test_execution_timeout_in_a_worker_thread(ssm_endpoint):
    """execution_timeout holds outside the main thread: the command is still InProgress after 1 second."""
    instance, _ = ssm_endpoint(slow_operation=None, instance_ready=True)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(instance.execute_command, "echo hello", execution_timeout=TIMEOUT_SECONDS)
        with pytest.raises(TimeoutError, match=COMMAND_ID):
            future.result(timeout=JOIN_SECONDS)
