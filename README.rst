===============
InfraHouse Core
===============

.. image:: https://img.shields.io/badge/Need%20Help%3F-Contact%20Us-0066CC
   :target: https://infrahouse.com/contact
   :alt: Need Help? Contact Us

.. image:: https://img.shields.io/pypi/v/infrahouse_core.svg
   :target: https://pypi.python.org/pypi/infrahouse_core
   :alt: PyPI Version

.. image:: https://readthedocs.org/projects/infrahouse-core/badge/?version=latest
   :target: https://infrahouse-core.readthedocs.io/en/latest/?version=latest
   :alt: Documentation Status

.. image:: https://img.shields.io/github/release/infrahouse/infrahouse-core.svg
   :target: https://github.com/infrahouse/infrahouse-core/releases/latest
   :alt: Latest Release

.. image:: https://img.shields.io/badge/AWS-EC2%20%7C%20DynamoDB%20%7C%20Route53%20%7C%20SSM-orange?logo=amazonaws
   :target: https://aws.amazon.com/
   :alt: AWS Services

.. image:: https://img.shields.io/pypi/pyversions/infrahouse-core
   :target: https://pypi.python.org/pypi/infrahouse_core
   :alt: Python Versions

.. image:: https://img.shields.io/badge/License-Apache_2.0-blue.svg
   :target: https://github.com/infrahouse/infrahouse-core/blob/main/LICENSE
   :alt: License

Lightweight Python library with AWS and other general purpose classes.


* Free software: Apache Software License 2.0
* Documentation: https://infrahouse-core.readthedocs.io.


Requirements
------------

* Python 3.11+
* Linux or macOS (Windows is not supported)

Installation
------------

.. code-block:: bash

    pip install infrahouse-core


Features
--------

AWS Classes
~~~~~~~~~~~

* **EC2Instance** - Manage EC2 instances with SSM command execution support
* **ASGInstance** - EC2 instance within an AutoScaling Group (lifecycle state, protection, health)
* **ASG** - AutoScaling Group lifecycle management (instance refresh, lifecycle hooks)
* **DynamoDBTable** - DynamoDB operations with distributed locking support
* **S3Bucket** - ``lock()``, a distributed lock that needs only an S3 bucket: S3's conditional requests hold it,
  its holder renews it, and a holder that died is replaced after a lease
* **Route53 Zone** - DNS record management (add/delete A records)
* **Secret** - AWS Secrets Manager operations (create, read, update, delete)
* **InstanceIdentity** - Verify an EC2 instance identity document with its RSA-2048 PKCS#7 signature and AWS's
  certificate for the region (**InstanceIdentityCertificates**, bundled), and check the instance, account and region
  it names
* **AWS Session Management** - SSO login, role assumption, credential handling via
  ``get_session()``, ``get_client()``, ``get_resource()`` helpers

GitHub Integration
~~~~~~~~~~~~~~~~~~

* **GitHubActions** - Manage self-hosted GitHub Actions runners. If deregistration raises
  ``IHGitHubRunnerBusy``, callers can retry under their own deadline.
* **GitHubActionsRunner** - Read registration metadata and poll status and busy state with a shared 10-second cache.
  Call ``refresh()`` for an immediate update.
* **GitHubAppTokenSource** - GitHub App installation tokens with only the permissions you ask for, with the App JWT
  signed in KMS (**KMSSigner**) or with a PEM key in AWS Secrets Manager (**PEMSecretSigner**)
* ``get_tmp_token()`` - Token generation from GitHub App credentials stored in AWS Secrets Manager
* GitHub REST API calls retry dropped connections, 429 and 5xx responses with exponential backoff
* **RegistrationTokenSender** / **RegistrationTokenReceiver** - Deliver a runner registration token to a new EC2
  instance over SSM, encrypted to a key the instance makes in a ramfs, after verifying its signed identity document

Orchestrator
~~~~~~~~~~~~~

* **OrchestratorRaftCluster** - Reconcile MySQL Orchestrator Raft membership against an ASG
* **OrchestratorRaftNode** - Interact with a single Orchestrator node's Raft API via SSM

Utilities
~~~~~~~~~

* **Input Validation** - Validators for AWS resource identifiers (instance IDs, ARNs, regions, DNS names)
* **Timeout** - Context manager for enforcing execution time limits (POSIX only)
* **Filesystem** - Secure permission management (``ensure_permissions()``)
* **Logging** - Configurable logging setup with stdout/stderr separation


Usage Examples
--------------

EC2 Instance with SSM Command Execution
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.aws.ec2_instance import EC2Instance

    # Connect to an instance (optionally assume a role for cross-account access)
    instance = EC2Instance(
        instance_id="i-0123456789abcdef0",
        region="us-east-1",
        role_arn="arn:aws:iam::123456789012:role/MyRole"  # optional
    )

    # Execute a command via SSM
    exit_code, stdout, stderr = instance.execute_command("hostname")

    # Access instance properties
    print(instance.private_ip)
    print(instance.hostname)
    print(instance.tags)

DynamoDB Distributed Lock
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.aws.dynamodb import DynamoDBTable

    table = DynamoDBTable("my-lock-table", region="us-east-1")

    with table.lock("my-resource", timeout=30):
        # Critical section - only one process can hold this lock
        do_exclusive_work()

S3 Distributed Lock
~~~~~~~~~~~~~~~~~~~

A lock that needs only an S3 bucket, no DynamoDB table. The holder renews it for as long as the block runs, and
another caller takes it over once its holder has died and a lease has passed.

.. code-block:: python

    from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
    from infrahouse_core.aws.s3_bucket import S3Bucket

    bucket = S3Bucket("my-bucket", region="us-east-1")

    try:
        with bucket.lock("locks/my-resource", timeout=30, lease=60) as lock:
            # Only one process holds this lock at a time
            build_image()
            lock.check()  # Raises IHS3LockLost if the lock was lost meanwhile
            publish_image()
    except IHS3LockTimeout:
        ...  # Another holder had the lock for the whole 30 seconds
    except IHS3LockLost:
        ...  # The lock was lost while the block ran

* **Which lock:** the S3 lock when the callers already have a bucket, or when the work can take longer than anybody
  wants to guess; the DynamoDB lock when they already have a table and the work is short. Its ``ttl`` is a fixed
  expiry that nobody renews.
* **Permissions:** ``s3:GetObject``, ``s3:PutObject`` and ``s3:DeleteObject`` on the lock's key, and
  ``s3:ListBucket`` on the bucket.
* **A lock protects only what checks it.** Work that must not be done twice also needs a condition of its own, such
  as an upload with ``If-None-Match``.
* **In a versioned bucket** every renewal leaves a version, so the locks' prefix needs a lifecycle rule.

`Distributed locks <https://infrahouse-core.readthedocs.io/en/stable/locks.html>`_ has the rest: how the lock works,
how a holder learns that it lost it, and the errors.

Route53 DNS Management
~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.aws.route53.zone import Zone

    zone = Zone(zone_name="example.com")

    # Add an A record; adding a second IP makes it round-robin, adding an IP it holds keeps one copy
    zone.add_record("myhost", "10.0.0.1", ttl=300)

    # Remove the IP from the A record; the record is deleted when no IP is left
    zone.delete_record("myhost", "10.0.0.1")

Secrets Manager
~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.aws.secretsmanager import Secret

    # Read a secret
    secret = Secret("my-app/api-key", region="us-east-1")
    print(secret.value)  # Returns dict if JSON, else string

    # Create or update a secret
    secret.ensure_present({"username": "admin", "password": "secret123"})

    # Cross-account access
    secret = Secret(
        "prod/database-creds",
        role_arn="arn:aws:iam::123456789012:role/SecretsReader"
    )

Cross-Account AWS Access
~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.aws import get_client, get_session

    # Get a client with assumed role
    ec2 = get_client(
        "ec2",
        role_arn="arn:aws:iam::123456789012:role/CrossAccountRole",
        region="us-west-2"
    )

    # Or get a session for multiple clients
    session = get_session(role_arn="arn:aws:iam::123456789012:role/MyRole")
    ec2 = session.client("ec2")
    s3 = session.client("s3")

    # Role chaining: assume RoleB with RoleA's session, for a role that trusts only RoleA
    role_a = get_session(role_arn="arn:aws:iam::123456789012:role/RoleA", region="us-west-2")
    kms = get_client("kms", role_arn="arn:aws:iam::123456789012:role/RoleB", session=role_a)

Orchestrator Raft Reconciliation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.orchestrator import OrchestratorRaftCluster

    cluster = OrchestratorRaftCluster(
        "my-orchestrator-asg",
        region="us-east-1",
        role_arn="arn:aws:iam::123456789012:role/OrchestratorRole",  # optional
    )

    # Reconcile Raft peers with live ASG instances
    # (removes stale peers, adds missing ones)
    cluster.reconcile()

    # Inspect current state
    for node in cluster.nodes:
        print(f"{node.hostname}: leader={node.is_leader}")

GitHub Actions Runner Management
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from infrahouse_core.github import GitHubActions, GitHubAuth

    github = GitHubAuth(token="ghp_...", org="my-org")
    actions = GitHubActions(github)

    # List all runners
    for runner in actions.runners:
        print(f"{runner.name}: {runner.status}")

    # Find runners by label
    runners = actions.find_runners_by_label("self-hosted")

GitHub App Installation Tokens
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``GitHubAppTokenSource`` gets an installation token for a GitHub App installed in an organization. It signs the App
JWT with a signer. ``KMSSigner`` signs with ``kms:Sign``, so the App's private key never leaves KMS.
``PEMSecretSigner`` reads the key from AWS Secrets Manager, as ``get_tmp_token()`` does.

.. code-block:: python

    from infrahouse_core.github import GitHubActions, GitHubAppTokenSource, GitHubAuth, KMSSigner

    # Create the source once per process, for example at module scope in a Lambda,
    # so that the KMS client is created once and reused.
    source = GitHubAppTokenSource(
        123456,  # the GitHub App ID
        KMSSigner("arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"),
    )

    # Ask only for the permissions you need. Without permissions, the token gets all of the App's permissions.
    token = source.installation_token("my-org", permissions={"organization_self_hosted_runners": "write"})
    actions = GitHubActions(GitHubAuth(token=token, org="my-org"))

For a token that reaches some repositories only, name them without the owner. GitHub's answer is checked: a token
that reaches other repositories, or has other permissions than requested, is revoked, and
``infrahouse_core.exceptions.IHGitHubTokenScopeError`` is raised.

.. code-block:: python

    token = source.installation_token(
        "my-org",
        permissions={"contents": "write", "pull_requests": "write"},
        repositories=["my-repo"],
    )

Without ``repositories`` the token reaches every repository of the installation. An empty list is refused rather than
taken for all of them, and so is a name with its owner (``my-org/my-repo``).

The KMS key must have key spec ``RSA_2048`` and key usage ``SIGN_VERIFY``, with its key material imported from the
App's private key (``Origin=EXTERNAL``). GitHub generates the App key and doesn't accept one made elsewhere, so the key
can't be generated in KMS. The runbook
`GitHub App key in KMS <https://infrahouse-core.readthedocs.io/en/stable/github_app_kms.html>`_ imports it, checks it
and says which credential to use where. Its commands ship in the package, in ``infrahouse_core/github_app_kms/``.

The caller needs ``kms:Sign`` on the key, limited to the signing algorithm that ``KMSSigner`` uses. The key policy
must allow it too, for example the default key policy, which delegates to IAM:

.. code-block:: json

    {
        "Effect": "Allow",
        "Action": "kms:Sign",
        "Resource": "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
        "Condition": {
            "StringEquals": {"kms:SigningAlgorithm": "RSASSA_PKCS1_V1_5_SHA_256"}
        }
    }

Code that takes a ``GitHubTokenSource``, the interface, works with any source, such as a token broker added later.


Runner Registration Token over SSM
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``infrahouse_core.registration_token_delivery`` gives a new runner instance its registration token without the token
being in an SSM parameter or output, a secret or a file. The sender (a registration Lambda) has the instance make an
RSA key in a ramfs at ``/run/gha-registration`` and accepts it only with an identity document that AWS signed for that
instance, account and region. It then writes the token encrypted with RSA-OAEP (SHA-256). The receiver, root on the
instance, decrypts it in memory, deletes the key and the ciphertext on every exit, and leaves a marker after a
successful registration so that no later delivery is accepted.

.. code-block:: python

    from infrahouse_core.aws.ec2_instance import EC2Instance
    from infrahouse_core.registration_token_delivery import RegistrationTokenSender

    # The sender, while the instance waits in its launch lifecycle hook.
    sender = RegistrationTokenSender(EC2Instance(instance_id), account_id, region)
    sender.request_key(send_timeout=240)
    # no job can have run on it yet; IHASGInstanceNotFound if Auto Scaling doesn't list it
    sender.ensure_pending_wait(asg_instance.lifecycle_state)
    # ... check that GitHub doesn't list the runner, then mint the registration token ...
    sender.deliver(registration_token)  # only to the key request_key() verified, once

.. code-block:: python

    from infrahouse_core.registration_token_delivery import RegistrationTokenReceiver

    # The receiver, as root on the instance. Pass the token in the environment, never in argv.
    with RegistrationTokenReceiver().registration_token() as token:
        subprocess.run(
            [config_sh, "--url", url, "--unattended", "--disableupdate"],
            env={"ACTIONS_RUNNER_INPUT_TOKEN": token, "PATH": "/usr/bin:/bin"},
            user="github-runner",
            umask=0o022,
            check=True,
        )


Contributing
------------

Contributions are welcome! Please see `CONTRIBUTING.rst`_ for guidelines.

.. _CONTRIBUTING.rst: https://github.com/infrahouse/infrahouse-core/blob/main/CONTRIBUTING.rst


License
-------

Apache Software License 2.0. See `LICENSE`_ for details.

.. _LICENSE: https://github.com/infrahouse/infrahouse-core/blob/main/LICENSE


Credits
-------

This package was created with Cookiecutter_ and the `audreyr/cookiecutter-pypackage`_ project template.

.. _Cookiecutter: https://github.com/audreyr/cookiecutter
.. _`audreyr/cookiecutter-pypackage`: https://github.com/audreyr/cookiecutter-pypackage
