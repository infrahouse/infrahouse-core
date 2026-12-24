============
Architecture
============

Module Overview
===============

InfraHouse Core is organized into three main areas:

- **aws** -- AWS service wrappers with consistent session, credential, and role-assumption handling.
- **github** -- GitHub Actions runner management via the GitHub API, and GitHub App installation tokens.
- **registration_token_delivery** -- Delivers a runner registration token to a new EC2 instance over SSM, encrypted
  to a key the instance makes for it, after verifying the instance's signed identity document.

Supporting modules provide logging, timeouts, filesystem helpers, and input validation.

::

    infrahouse_core/
    ├── aws/
    │   ├── __init__.py          # get_session, get_client, get_resource, SSO login
    │   ├── base.py              # AWSResource base class
    │   ├── ec2_instance.py      # EC2 + SSM command execution
    │   ├── dynamodb.py          # DynamoDB table + distributed locking
    │   ├── s3_bucket.py         # S3 bucket + lock() that needs only the bucket
    │   ├── s3_lock.py           # The S3 lock: take, renew, lose, take over, release
    │   ├── secretsmanager.py    # Secrets Manager wrapper
    │   ├── instance_identity.py # Verify signed EC2 instance identity documents
    │   ├── route53/zone.py      # DNS record management
    │   ├── config.py            # ~/.aws/config parser
    │   └── ...                  # ACM, CloudFront, ECS, IAM, S3, etc.
    ├── orchestrator/            # RAFT cluster coordination
    ├── registration_token_delivery/  # Runner registration token over SSM
    ├── github.py                # GitHub Actions runner management
    ├── logging.py               # stdout/stderr log routing
    ├── timeout.py               # SIGALRM timeout(); not for I/O (waits use deadlines)
    └── validation.py            # Input validation helpers


Session, Client, and Resource Functions
=======================================

The ``aws`` module provides three functions for obtaining boto3 objects.
All three accept optional ``role_arn``, ``region``, ``session_name`` and ``session`` parameters.

``get_session(role_arn=None, region=None, session_name=None, session=None)``
    Returns a ``boto3.Session``, optionally with assumed-role credentials.
    Use this when you need to create multiple clients or resources from
    the same set of credentials.

``get_client(service_name, role_arn=None, region=None, session_name=None, session=None)``
    Convenience wrapper -- creates a session and returns a single low-level
    client (e.g. ``get_client("ec2")``).

``get_resource(service_name, role_arn=None, region=None, session_name=None, session=None)``
    Convenience wrapper -- creates a session and returns a single high-level
    resource (e.g. ``get_resource("dynamodb")``).

**When to use which:**

- Use ``get_client`` (the most common case) when you need one service client.
- Use ``get_resource`` when you want the higher-level boto3 resource API
  (DynamoDB Table, S3 Bucket, etc.).
- Use ``get_session`` when you need to create multiple clients/resources
  sharing the same assumed-role credentials.

Example::

    from infrahouse_core.aws import get_client, get_resource, get_session

    # Single client
    ec2 = get_client("ec2", region="us-east-1")

    # Single resource
    table = get_resource("dynamodb").Table("my-table")

    # Shared session for cross-account access
    session = get_session(role_arn="arn:aws:iam::123456789012:role/MyRole")
    ec2 = session.client("ec2")
    ssm = session.client("ssm")


Role Assumption
===============

Cross-account (or cross-role) access is supported throughout the library
via an optional ``role_arn`` parameter.

**At the function level:**

::

    client = get_client("s3", role_arn="arn:aws:iam::123456789012:role/S3Reader")

**At the class level:**

Most resource classes (``EC2Instance``, ``DynamoDBTable``, ``Secret``, ``Zone``, etc.)
accept ``role_arn`` in their constructors.  The role is assumed lazily when the
first API call is made::

    from infrahouse_core.aws.secretsmanager import Secret

    # Read a secret from another account
    secret = Secret("my-secret", role_arn="arn:aws:iam::123456789012:role/SecretsReader")
    print(secret.value)

**Role chaining:** pass an existing ``boto3.Session`` as ``session`` and the role is
assumed with that session's credentials instead of the default ones. This is how to
reach a role that trusts only another role, e.g. a probe role that trusts only
``key-tester``::

    # boto3_session is key-tester; only key-tester can assume the probe role
    kms = get_client("kms", role_arn=probe_role_arn, region="us-west-2", session=boto3_session)

With ``role_arn``, ``region`` defaults to the given session's region. Without
``role_arn``, ``get_client`` and ``get_resource`` create the client or resource
from the given session in ``region``, and ``get_session`` returns the given
session itself: a session's region can't be changed, so ``get_session`` raises
``ValueError`` for any ``region`` other than the session's own. ``assume_role()``
takes the same ``session`` parameter.

When ``sts:AssumeRole`` fails, ``assume_role()``, ``get_session()`` and the
functions built on it log one line, ``Failed to assume role <ARN>: <code>: <message>``,
and re-raise the ``ClientError``.

**Session names** are auto-generated from the caller's module and function name
for CloudTrail auditing.  You can override this with the ``session_name`` parameter.


GitHub Runner Iteration
=======================

``GitHubActions.runners`` and ``find_runners_by_label()`` yield runners one
page at a time. They request 100 runners on the first page and follow
GitHub's next links as the iterator advances. ``find_runner_by_label()``
stops at the first match without fetching later pages. If you need to
iterate over the same results twice, ``list(gha.runners)`` keeps all
runner objects in memory.

Deregistering runners
---------------------

For one runner, ``gha.deregister_runner(runner)`` removes its registration.
A DELETE that returns 404 raises ``IHGitHubRunnerNotFound``, including when
GitHub removed the runner but the response was lost and a retry got 404.

Both deregistration methods try DELETE first. Only a 422 triggers a GET
by ID in the same organization, using the manager's credentials. This
lookup bypasses the 10-second cache and uses the usual transient retries.
GitHub's message and the runner's online or offline status play no part.

- If GitHub reports ``busy=True``, ``IHGitHubRunnerBusy`` carries the DELETE 422.
- If the runner is idle, the original DELETE error propagates unchanged.
- If the GET returns 404, ``IHGitHubRunnerNotFound`` carries that GET response.
- Any other lookup failure propagates to the caller.

Both named exceptions are ``requests.HTTPError`` subclasses and keep the
original HTTP error as their cause. Catch ``IHGitHubRunnerBusy`` from
``infrahouse_core.exceptions`` to retry under your own deadline. The caller
chooses the delay and what to do on timeout. The library never waits for
a runner to become idle or repeats a DELETE because of a 422.

Deleting inside a loop over a listing can skip runners. GitHub numbers its
pages, so a deletion on page one can move a runner from page two onto the
page just read. To remove several runners, pass a filtered generator to
``deregister_runners()`` instead.

.. code-block:: python

    retired = gha.find_runners_by_label("retired")
    gha.deregister_runners(runner for runner in retired if runner.status == "offline")

The sweep consumes the generator once and collects only the selected IDs.
It needs one page of runner metadata plus one ID per match. If listing or
filtering fails, the error propagates before any DELETE. Finishing the scan
first prevents this sweep's own deletes from shifting pages. Concurrent
changes by other processes can still cause the scan to miss runners.

The sweep deletes in input order and continues past a 404 from either
the DELETE or the follow-up GET. ``IHGitHubRunnerBusy`` and all other
failures stop the sweep immediately. Earlier deletions stand.


Caching Behaviour
=================

Several classes use ``cached_property_with_ttl`` to avoid redundant API calls.
The default TTL is **10 seconds** -- after that the property is re-fetched on
next access.

Properties that use TTL caching include:

- ``EC2Instance._describe_instance`` (instance metadata)
- ``ASGInstance._describe_auto_scaling_instance`` (lifecycle state)

This means rapid successive reads (e.g. checking ``instance.state`` twice in a
tight loop) hit the cache, but reads separated by more than 10 seconds always
get fresh data.

Only returned values are cached.  When the property raises, nothing is stored
and the next read calls the API again.  For example, ``EC2Instance`` raises
``IHEC2InstanceNotFound`` for an instance EC2 doesn't list (yet, or any more),
and the next read asks EC2 again rather than repeating that answer for 10 seconds.
``ASGInstance.lifecycle_state`` does the same with ``IHASGInstanceNotFound``.

``GitHubActionsRunner.status`` and ``busy`` share a 10-second cache. The runner
starts its timer when the list page or GET by ID succeeds, so time spent
retrying the request does not shorten the cache lifetime. ``refresh()`` updates
both fields immediately and keeps the original registration snapshot.


Client Lifecycle
================

Resource classes create their boto3 clients lazily on first use and reuse
them for the lifetime of the object.  This means:

1. Constructing a class is cheap -- no API calls are made.
2. The first property access or method call creates the client.
3. Subsequent calls reuse the same client.

If you need to refresh credentials (e.g. after a long-running process),
create a new instance of the class.


AWSResource Base Class
======================

All AWS resource wrapper classes follow the contract defined by ``AWSResource``:

- ``exists`` property -- returns ``True`` if the resource currently exists.
- ``delete()`` method -- idempotent deletion (no error if already absent).
- ``delete()`` uses EAFP (try/except), not check-then-act, to avoid TOCTOU
  race conditions.
