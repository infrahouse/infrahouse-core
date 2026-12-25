# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Project Overview

InfraHouse Core is a lightweight Python library providing AWS and general-purpose utility classes. It's published on PyPI as `infrahouse-core`.

## Platform Support

This library targets Linux and macOS (POSIX systems) only. Windows is not supported and Windows compatibility issues should not be flagged in reviews.

## Development Commands

```bash
# Create virtual environment and bootstrap
make venv
source .venv/bin/activate
make bootstrap         # Installs dev dependencies, sets up pre-commit hooks

# Run tests with coverage
make test              # Runs pytest with coverage report

# Run a single test
pytest -xvvs tests/path/to/test_file.py::test_function_name

# Linting and formatting
make lint              # All linting checks (yaml, black, isort, mdformat, pylint)
make black             # Reformat code
make isort             # Reformat imports

# Build documentation
make docs
```

## Code Style

- Line length: 120 characters (configured in pyproject.toml for black)
- Import sorting: isort with black profile
- Pre-commit hook runs `make lint` before commits

## Architecture

The library is organized into two main areas under `src/infrahouse_core/`:

### AWS Module (`aws/`)
- `__init__.py` - AWS session management, SSO login, role assumption, credential handling. `get_session()`,
  `get_client()`, `get_resource()` and `assume_role()` take `session=`: with `role_arn`, that session's credentials
  call `sts:AssumeRole` (role chaining; `region` defaults to the session's). Without `role_arn`, `get_session()`
  returns the session itself and raises `ValueError` for another region; `get_client()` / `get_resource()` honour
  `region`. `_RoleAssumption` makes the call for both and logs a refusal as one line
  (`Failed to assume role <ARN>: <code>: <message>`) before re-raising. `get_client(config=)` (keyword only) passes a
  botocore `Config` to the returned client only: the STS calls of role assumption keep botocore's defaults
- `asg.py` / `asg_instance.py` - AutoScaling Group and instance lifecycle management. Auto Scaling has no not-found
  error: for a group or instance it doesn't list it returns an empty list. `ASG.instances` / `tags` / `launch_tags`
  then raise `IHASGNotFound` (`exists` is `False`), and `ASGInstance.lifecycle_state` raises `IHASGInstanceNotFound`,
  never `None` or an invented state. Neither is a `ClientError`. `OrchestratorRaftCluster.nodes` skips (and logs) an
  instance whose `lifecycle_state` raises it; `RegistrationTokenSender` gives it no token.
  `ASG.complete_lifecycle_action()` / `record_lifecycle_action_heartbeat()` take `lifecycle_action_token` (keyword
  only, from the event's `detail.LifecycleActionToken`). With it, the call is for that action only: Auto Scaling
  refuses the token of an action that is over (`ValidationError`), even while the instance has a newer action pending
  on the hook, e.g. after leaving a warm pool (checked live, #185). `InstanceId` goes along only when `instance_id` is
  given, and the local instance isn't looked up. Without a token, `InstanceId` is `instance_id` or the local
  instance's, as before. `ASG(client_config=)` (keyword only) is a botocore `Config` for its Auto Scaling client, on
  both paths (`session.client()` and `get_client()`); not for STS, nor for the `ASGInstance`s of `instances`
- `ec2_instance.py` - EC2 instance wrapper with SSM command execution support. When EC2 doesn't know the instance
  (`InvalidInstanceID.NotFound`, or, for one purged after termination, `describe_instances` returning no
  reservation), the properties that read the description raise `IHEC2InstanceNotFound` and `exists` is `False`.
  `IHEC2InstanceNotFound` still is that `ClientError` (code `InvalidInstanceID.NotFound`), chained to EC2's error
  when there was one. It isn't cached: `cached_property_with_ttl` stores only returned values
- `instance_identity.py` - `InstanceIdentity(document, signature).verify(...)` verifies an EC2 instance identity
  document's RSA-2048 PKCS#7 signature against AWS's certificate for the region, from `InstanceIdentityCertificates`
  (`instance_identity_certificates.pem`, package data; a region not in it, or an expired certificate, fails closed)
- `cognito_user_pool.py` - `CognitoUserPool(user_pool_id)`, the ID after `userpool/` in the ARN (e.g.
  `us-east-1_CWbduwxZL`); without `region`, the client is made in the region the ID starts with. `delete()` describes
  the pool, raises `IHCognitoUserPoolDeletionProtected` (not a `ClientError`) when `DeletionProtection` is `ACTIVE`
  without touching anything (turning it off takes `UpdateUserPool`, which resets every setting it isn't given: the
  caller's decision), deletes the prefix `Domain` and the `CustomDomain` (`DeleteUserPool` fails while one exists),
  then the pool. A domain or pool already gone counts as deleted. Cognito returns the generic
  `InvalidParameterException` for a protected pool, so an `InvalidParameterException` from a delete is explained by
  describing the pool again (a failed lookup is logged and the original error raised). `deletion_protection` /
  `domains` raise `IHCognitoUserPoolNotFound` (a `ClientError`, code `ResourceNotFoundException`)
- `rds_db_subnet_group.py` - `RDSDBSubnetGroup(db_subnet_group_name)`, the name after `subgrp:` in the ARN. While a
  DB instance or cluster uses the group, `delete()` raises `IHRDSDBSubnetGroupInUse` (under `IHRDSException`), which
  still is RDS's `InvalidDBSubnetGroupStateFault` `ClientError`, chained to it: delete again once they are gone.
  `exists` is `False` on `DBSubnetGroupNotFoundFault` or an empty list, and `delete()` is a no-op then
- `dynamodb.py` - DynamoDB table wrapper with distributed lock support
- `s3_bucket.py` / `s3_lock.py` - `S3Bucket.lock(key, timeout=30, lease=60)`, a lock that needs only the bucket
  (SEC-94): a context manager that yields an `S3Lock`. `docs/locks.rst` is its page. **Using it:**
  - Which lock: the S3 lock when the callers have a bucket, or when nobody can say how long the work takes, since
    its holder renews it; `DynamoDBTable.lock()` when they have a table and the work is short, since its `ttl` is a
    fixed expiry that nobody renews.
  - Permissions: `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` on the key, and `s3:ListBucket` on the bucket.
    Without the last, S3 answers 403, not 404, for a lock that isn't there.
  - A lock protects only what checks it: work that must not be done twice needs a condition of its own, such as an
    upload with `If-None-Match`.
  - In a versioned bucket every renewal leaves a version and every release a delete marker: the locks' prefix
    needs a lifecycle rule.

  **How it works, and what a change has to keep.** S3's conditional requests hold it. Take: `PutObject` with
  `If-None-Match: *`. Renew: a daemon thread, four times in a lease, with `If-Match` on the holder's last version.
  Take over: `If-Match` on the version whose age was read. Release: after the thread was joined, a look, then
  `DeleteObject` with `If-Match` on the version it found. Every write has content no other write had (the holder's
  random ID and a counter, with host, PID and lease, as JSON), since an ETag can be the MD5 of the content. A look is
  one `GetObject`: its ETag, its content, and the age from that answer's `Date` minus `Last-Modified` (S3's clock,
  whole seconds). A taker takes over once `age - 1 >= lease`, where the lease is the holder's, from the lock's
  content, or the taker's own if that is longer. The content is whatever was written to the key, by anything that may
  write it, and is never trusted (`_Version`): content that can't be read raises nothing and is a lock that doesn't
  say its holder or its lease, judged by the taker's own; a lease above `MAX_LEASE`, a day, counts as none, so no
  single write keeps the key for longer; and a message or a log record names a holder by `host`, `pid` and `holder`,
  each checked (short printable ASCII, a number), or else by the `repr()` of the content's first 100 bytes, never by
  the content as it is. The holder counts on `HostClock` (`CLOCK_BOOTTIME` on Linux, `CLOCK_MONOTONIC_RAW` on macOS:
  both go on while the host is suspended, `time.monotonic()` doesn't) from before the first attempt of its last
  successful write was sent, and takes the lock for lost `max(2, 5% of the lease)` seconds before the lease is over,
  so always before a taker can have it; a renewal answered after that is too late, and once lost the lock stays lost.
  The next renewal is due a quarter of a lease after the last write was first sent, not after its answer. `lost` makes
  no call; `check()` raises `IHS3LockLost`; a block that ends normally after the loss raises it at its end, and the
  block's own exception is never replaced by any error of the release, which is then logged. The clock's last word is
  at the block's end, before the join: the time the release takes doesn't lose the lock, but a lock that is gone or
  another holder's at one of the release's looks was lost, if the lease still ran when that very look was answered;
  after the lease, as when the release had to wait or its delete was slow, it is logged and nothing is deleted. A
  write refused with 412 is followed by a look: when the content is the holder's latest write, S3 had taken it and the
  answer was lost, for taking, taking over and renewing. A 404 is final and gets no look, which could be slow or fail:
  a renewal answered with it has lost the lock at once, and a takeover answered with it starts over. A write whose
  outcome isn't known is sent again with the same content and start time. A delete that finds no lock, after the look
  found the holder's, succeeded (404, or 412 for a versioned bucket's delete marker). Only `PreconditionFailed`,
  `NoSuchKey` and `ConditionalRequestConflict` are answers about the lock: everything else, a 403 above all, is raised
  as it is, and `IHS3LockTimeout` means only a held lock. A 409 is sent again after 0.25 s: by a caller that waits,
  while its timeout leaves the time (no try starts after the timeout, also when a sleep returns late, and the last 409
  is raised); by the renewal thread; by the release five times. A renewal that fails for any reason but a refusal,
  whatever the exception, is logged and tried again after 1 s, and none is sent once the lock is lost; when the lease
  runs out the last error is the cause of `IHS3LockLost`. botocore's timeouts don't bound a call (name resolution, a
  server that answers a byte at a time), so each renewal is a `_Call` in a thread of its own, and the renewal thread
  waits for it an eighth of the lease, 10 s at most, then gives it up and tries again. A call that was given up can't
  be interrupted. While the lock is held its write is on a version that a later write replaced, so S3 refuses it, or
  it is what the next try finds. The call itself (`_try_renewal`) records the loss when S3 tells it that the lock is
  gone or another holder's, since nobody may be waiting for it; a refusal that finds a later write of this holder's
  (the same ID in the content, a higher `write`) is none, and an answer that comes after the lease records nothing,
  since another caller may have the lock by then. A refusal that finds an earlier write of this holder's is a loss:
  only a copy of a create that botocore sent twice can bring one back, after the lock was gone, and another caller
  could have had it in between. A copy of the create has the create's content and ETag, and with a copy of a later
  write on top of it any of the holder's versions, so the create must never have a copy: it goes through a client of
  its own with one attempt (`_create_client`), and `_create()` settles a missing answer (a `BotoCoreError`) with a
  look: the lock is taken only if that very write is the lock, and otherwise the error is raised and the block isn't
  entered. An answer of S3's to the create is never settled that way: only a 412 is about the lock, and a 5xx is
  raised as it is, also when S3 took the write. Never send a create through the client that retries. The release waits
  for every such call (`_Call.finish()`) before its look and delete: after a release that failed, the version would
  still be there and the call would write the lock after the block. So no thread is left and nothing writes the lock
  after the block, whether the release worked or not. Both errors are under `IHS3Exception`. The lock has its own two
  clients: timeouts of lease / 20 within 1 to 5 s, two attempts, or one for the create, with the bucket's `region`,
  `role_arn` and `session`. `MIN_LEASE` is 15 s and `MAX_LEASE` a day; a lease outside them, or a lease or a timeout
  that isn't a number, is a `ValueError` (compared, never converted: an integer can be too large for a float). Tests:
  `tests/aws/s3_bucket/fake_s3.py` has `FakeS3` (the conditions, MD5 ETags, its own clock) and `LockClock`, a timeline
  that runs the real renewal thread and its calls at their timers, one thread at a time; the `clock` fixture puts it
  in place of `s3_lock`'s `monotonic`, `sleep`, `Event` and `Thread`. `LockClock.suspend()` is a host that sleeps;
  `FakeS3.skip()` is time the host's clock didn't count. `LockClock` knows its threads by an attribute, not by
  `threading.get_ident()`: Linux gives a new thread the identifier of one that ended. No test waits in real time, and
  none calls AWS
- `efs_file_system.py` - `EFSFileSystem(file_system_id)`, the ID from a `file-system/fs-...` ARN. `delete()` goes in
  the order EFS requires: access points, then mount targets, then a poll (module-level `monotonic` / `sleep`, patched
  in tests) until no mount target is left, raising `IHEFSMountTargetsTimeout` with the ones still there, then the file
  system. `mount_targets` lists `EFSMountTarget`s with their network interface IDs, which hold security groups.
  `exists` is `False` for `deleting` / `deleted`, `True` for `error`
- `elb_load_balancer.py` / `elb_target_group.py` / `elb_listener.py` / `elb_listener_rule.py` - ELBv2 resources
  (`ELBLoadBalancer`, `ELBTargetGroup`, `ELBListener`, `ELBListenerRule`), each identified by its full ARN.
  A listener's default rule can't be deleted on its own, so `ELBListenerRule.delete()` logs that and does nothing;
  the rule goes with its listener, and `exists` reports `True` for it until then (`is_default` tells it apart).
  `is_default` raises `IHELBListenerRuleNotFound` (a `ClientError`, code `RuleNotFound`) for a rule that is gone
- `ecr_repository.py` - `ECRRepository` and `ECRImage`. `repository_uri` raises `IHECRRepositoryNotFound` (code
  `RepositoryNotFoundException`). `batch_get_image` has no not-found error: when it returns no image,
  `ECRImage.tag_image()` raises `IHECRImageNotFound` (not a `ClientError`; failure code `ImageNotFound` or none), or
  `IHECRException` naming the failures for another reason (e.g. `KmsError`). `ECRImage.tags` / `digest` return
  `[]` / `None` for a missing image, as before
- `security_group.py` - `SecurityGroup(group_id)`. `network_interfaces` lists the group's `NetworkInterface`s
  (`describe_network_interfaces`, filter `group-id`) and `referencing_group_ids` the other groups whose inbound or
  outbound rules name it. On `DependencyViolation`, `delete()` raises `IHSecurityGroupInUse`, which names both; it
  still is that `ClientError` (code `DependencyViolation`, `Message` replaced by the clearer one), chained to it.
  `delete(remove_orphaned_lambda_enis=True)` then deletes the interfaces deleted Lambda functions left behind
  (`available`, no attachment, description `AWS Lambda VPC ENI...`) and tries once more; `in-use` interfaces are
  never touched. EC2 is eventually consistent, so that try can still fail: the error then names the interfaces
  removed (`removed_network_interface_ids`); waiting and trying again is the caller's. A lookup that fails
  (`ClientError` or `BotoCoreError`) is named in the message, never raised in place of the in-use error.
  EC2 doesn't model its error codes in botocore: its codes come from the EC2 API reference
- `elastic_ip.py` - `ElasticIP(allocation_id)`. For an allocation ID EC2 doesn't know (e.g. already released),
  `DescribeAddresses` / `ReleaseAddress` fail with `InvalidAllocationID.NotFound` (checked live; EC2 doesn't model
  its codes): it and `InvalidAddressID.NotFound` make `exists` `False` and `delete()` a no-op
- `vpc_endpoint.py` - `VPCEndpoint(vpc_endpoint_id)`. `DeleteVpcEndpoints` is a batch call: it doesn't raise when it
  can't delete the endpoint, it lists it under `Unsuccessful`. `delete()` reads that list: not-found
  (`InvalidVpcEndpoint.NotFound`, as EC2 returned it live, or `InvalidVpcEndpointId.NotFound`) is a no-op; any other
  code raises `IHVPCEndpointDeletionRefused` (under `IHEC2Exception`), a `ClientError` carrying that code (operation
  `DeleteVpcEndpoints`, nothing to chain to) whose message names the endpoint, the code and EC2's message. `exists`
  is `False` for those not-found codes, an empty list or `State` `deleted` (the API returns it lowercase; botocore's
  enum says `Deleted`, so it is compared case-insensitively)
- `route53/zone.py` - Route53 zone and DNS record management. A records are round-robin: `add_record()` appends
  an IP and `delete_record()` removes one. Neither writes a value twice, and both drop duplicates older versions
  wrote; `delete_record()` removes every copy of the IP and DELETEs the record when none is left, with the values
  and TTL as Route53 holds them (one read), since Route53 rejects a DELETE that doesn't match
- `config.py` - AWS config file parsing

### General Utilities
- `github.py` - `GitHubActionsRunner` keeps the name, OS, labels and derived instance ID from the list entry or
  first successful GET by ID. Each list page seeds its runners before yielding any of them. An ID alone needs no
  GET until the first data-dependent read. `status` and `busy` share a 10-second cache timed with `monotonic()`
  from the response, so retries don't consume the TTL. `refresh()` bypasses the cache and restarts it on success.
  A GET or DELETE by runner ID that returns 404 raises `IHGitHubRunnerNotFound` without an ERROR log. It is both an
  `IHGitHubException` (under `IHCoreException`) and a `requests.HTTPError` with the original response and cause.
  Both deregistration methods try DELETE first. Only a 422 triggers a fresh GET by ID. A busy runner, even offline,
  raises `IHGitHubRunnerBusy`, an `IHGitHubException` and `requests.HTTPError` with the DELETE response and cause.
  Callers can catch it to retry under their own deadline. An idle runner leaves the 422 unchanged. Lookup errors
  propagate. `deregister_runners()` collects only runner IDs before deleting in order, so its own deletes cannot
  shift the remaining pages. It skips a 404 from the DELETE or follow-up GET and stops on any other failure.
  Listing and filtering errors propagate before any deletion.
  GitHub App installation tokens come from a `GitHubTokenSource`: `GitHubAppTokenSource` signs the
  App JWT with a `JWTSigner`, either `KMSSigner` (`kms:Sign`, the key stays in KMS) or `PEMSecretSigner` (PEM in
  Secrets Manager). `get_tmp_token()` is the PEM-signed source behind the original signature.
  `installation_token(repositories=[...])` asks for a token for those repositories only (names without the owner),
  through the module's own session (PyGithub can't). `None`, the default, changes nothing. Before anything is signed,
  `[]` (GitHub would take it for every repository), `owner/name` or another non-name raises `ValueError`, a string
  `TypeError`. GitHub's answer is checked, repositories by `full_name` (`<org>/<name>`) ignoring case, as GitHub does:
  a token for other repositories, or with other permissions than requested (`metadata: read` aside; with
  `permissions=None` only the repositories), is revoked as itself, where only GitHub's 204 counts, and
  `IHGitHubTokenScopeError` raised (`infrahouse_core.exceptions`, under `IHGitHubException`), its message saying whether
  the revoke worked. An answer without a usable token raises `RuntimeError`: none, or one that isn't all visible
  ASCII (`[!-~]+`), which can't be sent in a header and so is neither checked nor revoked (requests would refuse it
  with an error that quotes it). No message, repr or log holds the token. A `GitHubTokenSource` that can't limit a
  token to repositories raises `NotImplementedError` for them, never ignores them
- `github_app_kms/` - Package data, no code (SEC-46 slice 4): `import-key-material.sh` and `check-key.sh`, steps 3
  and 4 of the runbook `docs/github_app_kms.rst` ("GitHub App key in KMS"), which shows them with `literalinclude`.
  terraform-aws-actions-runner's `kms` test runs them from the installed package (`importlib.resources`), so a
  change to them is a change to that test: keep their file names and variables (`KEY_ARN`, `PEM_FILE`,
  `GITHUB_APP_ID`). `tests/github_app_kms/` checks the runbook includes them, has no copy of them, and that the built
  sdist and wheel carry them; the scripts need bash 4 or later (macOS's bash 3.2 exits 0 on an unset variable)
- `registration_token_delivery/` - Runner registration token delivery over SSM (SEC-46 slice 3). `protocol.py`
  holds the paths and the exit codes, and `DeliveryProtocol` builds the two commands the sender runs on the instance.
  The SSM agent runs `AWS-RunShellScript` with `sh` (dash on Ubuntu) and the scripts are bash, so each command is
  `exec /bin/bash -c '<script>'`; the tests run them the agent's way, with `sh` and with dash. `sender.py`'s
  `RegistrationTokenSender` is the registration Lambda's half (verify the identity document and the key, check the
  lifecycle state, encrypt with RSA-OAEP to the verified key only); `receiver.py`'s `RegistrationTokenReceiver` is
  the instance's half (ramfs check via `MountTable`, lock, decrypt, delete the key and ciphertext, marker)
- `logging.py` - Logging setup with stdout/stderr splitting by log level
- `timeout.py` - `timeout()`, a SIGALRM context manager, kept for the code outside this repo that imports it
  (Terraform module tests, Lambdas). It must not wrap I/O: an alarm that fires during a socket read is taken by
  urllib3 for a read timeout, botocore retries the call, and the one-shot alarm never fires again (#189). It works
  only in the main thread. Nothing in `src/` uses it. Six waits keep a deadline on `time.monotonic()`, checked
  after every call, and a result read before the check wins: `EC2Instance.execute_command()`'s two (send and
  execution), the CloudFront and EMR Serverless waits in `delete()`, `EC2Instance.wait_for_bootstrap()` and the
  EFS mount-target wait. The first four also cut each sleep to the time left and raise the builtin `TimeoutError`
  naming what timed out; their tests patch the module's `monotonic` / `sleep` with the `fake_clock` fixture
  (`tests/aws/conftest.py`). `wait_for_bootstrap()` and the EFS wait raise `IHBootstrapTimeout` /
  `IHEFSMountTargetsTimeout`
- `fs.py` - Filesystem utilities

### Key Patterns
- Classes accept optional `role_arn` parameter to assume IAM roles for cross-account access
- AWS clients are lazily created using `get_client()` helper with optional role assumption
- All AWS resource classes implement an `exists` property and idempotent `delete()` method (see `base.AWSResource` for the interface contract)
- `delete()` methods use try/except (EAFP), not check-then-act, to avoid TOCTOU race conditions
- Properties use `cached_property_with_ttl` for time-limited caching of API responses
- A lookup never raises `IndexError` on an empty AWS list: it raises a named not-found error from
  `aws/exceptions.py`, under a per-service base class (`IHEC2Exception`, `IHAutoScalingException`, `IHELBException`,
  `IHECRException`, ...). Where the service has its own not-found error for that API, the named error also is that
  `ClientError` (same code, chained to AWS's error when there was one; for an empty list, the code from botocore's
  model and the operation that returned it), so callers that handle AWS's code keep working. `exists` returns
  `False` and `delete()` stays a no-op for an empty list too
- Tests use `unittest.mock` to patch AWS API calls
- AWS error codes come from botocore's service model, not from exception class names: query-protocol services
  (ELBv2, SNS, ...) return `ListenerNotFound` / `NotFound`, not `ListenerNotFoundException` / `NotFoundException`.
  Tests build modeled errors with the `aws_error(service, shape)` fixture (`elbv2_error(shape)` for ELBv2) in
  `tests/aws/conftest.py`, which reads the code from the model. `tests/aws/test_error_codes.py` walks every module
  under `aws/` and fails when a compared code is an exception's name but the model gives it a different code. It
  resolves codes held in names bound to literals (e.g. a `frozenset` constant) and fails on a code it can't read
