"""
InfraHouse timeout module.

:func:`timeout` is kept for the code that already uses it. Nothing in infrahouse-core does. These waits, which call
AWS, keep a deadline on :func:`time.monotonic` instead: ``EC2Instance.execute_command()``'s two (send and execution),
the waits in ``CloudFrontDistribution.delete()`` and ``EMRServerlessApplication.delete()``,
``EC2Instance.wait_for_bootstrap()`` and the mount-target wait in ``EFSFileSystem.delete()``.
"""

import signal
from contextlib import contextmanager


@contextmanager
def timeout(seconds: int):
    """
    Timeout context manager, based on ``SIGALRM``.

    It must not wrap I/O, such as an AWS API call. The alarm raises :class:`TimeoutError` from inside whatever the
    main thread is running when it fires. Since Python 3.10 ``socket.timeout`` is an alias of ``TimeoutError``, so
    when the alarm fires during a socket read, urllib3 takes it for a read timeout and botocore retries the call: the
    exception never reaches the ``with`` block. The alarm is one-shot, so nothing fires again, and the code under
    the ``with`` runs on with no time limit (issue #189).

    It works only in the main thread: anywhere else ``signal.signal()`` raises :class:`ValueError`. There is one
    alarm per process, so an inner ``timeout()`` replaces the outer one's alarm and cancels it on exit.

    For a wait that polls, use a deadline on :func:`time.monotonic` instead, checked after every call. A result read
    before the check wins, and no sleep goes past the deadline::

        deadline = time.monotonic() + seconds
        while not done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"... did not finish in {seconds} seconds")
            time.sleep(min(poll_interval, remaining))

    :param seconds: Max execution time in seconds.
    :type seconds: int
    :raise TimeoutError: when the code under a ``with`` is running
        more than ``seconds``.
    """

    def handler(signum, frame):
        """
        Signal handler for SIGALRM.

        :param signum: The signal number sent by the OS.
        :type signum: int
        :param frame: The frame object from the signal handler.
        :type frame: frame

        :raise TimeoutError: when the signal is received.
        """
        if signum or frame:
            pass
        raise TimeoutError(f"Executing timed out after {seconds} seconds")

    original_handler = signal.signal(signal.SIGALRM, handler)
    try:
        signal.alarm(seconds)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, original_handler)
