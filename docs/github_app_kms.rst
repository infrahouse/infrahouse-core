=====================
GitHub App key in KMS
=====================

A GitHub App's private key in a KMS key can't be copied. Whoever may call ``kms:Sign`` on the key can sign as the
App, but only while that grant, their AWS session and the key last, and CloudTrail records every signature with the
principal that asked for it. :class:`~infrahouse_core.github.KMSSigner` signs the App's JWT that way, and
:class:`~infrahouse_core.github.GitHubAppTokenSource` exchanges the JWT for an installation token with only the
permissions the caller asks for.

This page says which GitHub credential to use, then how to put a GitHub App's key in KMS.

Which credential to use
=======================

Whoever can sign a GitHub App's JWT has every permission of the App, on every repository the App is installed on. So
the App's key must not be copyable, and each caller must use no more of the App than it needs.

* **Prefer an App key in KMS**, through :class:`~infrahouse_core.github.KMSSigner` and
  :class:`~infrahouse_core.github.GitHubAppTokenSource`. Signing needs live AWS access, which ends when the grant, the
  session or the key goes. Disabling the key or removing the grant revokes a caller without touching GitHub.
* **An App key in Secrets Manager**, through :class:`~infrahouse_core.github.PEMSecretSigner` or
  :func:`~infrahouse_core.github.get_tmp_token`, is for existing callers. Whoever can read the secret can copy the
  key, and the copy works from anywhere until the key is deleted on GitHub.
* **A personal access token** is kept for existing callers, and is not for new work. It is long-lived, acts as a
  user, and can be copied like a PEM.
* **GITHUB_TOKEN** inside one repository: a workflow's own token is fine for work in the workflow's repository. It
  can't write to another repository, and the events it causes don't start workflows.
* **One App per purpose.** ``kms:Sign`` on an App's key is all of that App's power: the App's permissions and the
  repositories it is installed on are the only hard limit on a caller. Give each App the fewest permissions that
  work, and install it only where it writes.
* **One IAM role per caller.** The role that may sign is used by that caller only. A GitHub Actions workflow assumes
  it through GitHub OIDC, with a trust policy that pins the repository and the trigger that may use it, for example
  a release tag or an environment. Never grant ``kms:Sign`` to a runner's instance role: every job on the runner's
  pool can use that role, so it identifies the pool, not the job.
* **A down-scoped token per call.** Pass ``permissions``, and ``repositories`` where it applies, to
  :meth:`~infrahouse_core.github.GitHubAppTokenSource.installation_token`: what the call needs, nothing more. An
  installation token lasts an hour. Use it in the job that minted it. In GitHub Actions, mask it
  (``::add-mask::``) before any other step can see it, and never put it in a step output.
* **Nothing in Terraform state.** No App key and no token goes through Terraform: ``aws_kms_external_key`` takes the
  key material as an argument, and a secret value that Terraform writes is in its state. Terraform may create the KMS
  key, its key policy and the IAM grants.

Write callers against :class:`~infrahouse_core.github.GitHubTokenSource`, the interface. A token broker, if one is
built, becomes another source, and the callers don't change.

Put a GitHub App's key in KMS
=============================

Why the key is imported
-----------------------

GitHub generates the App's key and doesn't accept a public key made elsewhere, so the key is generated on GitHub and
imported into KMS, not created there. Import it with the commands below, not with Terraform: ``aws_kms_external_key``
takes the key material as an argument, so the App's private key would be stored in the Terraform state. Creating the
KMS key, its key policy and the IAM grants in Terraform is fine.

Prerequisites
-------------

The commands need the AWS CLI v2, ``curl`` and OpenSSL 3 or later. On macOS, the system ``openssl`` is LibreSSL, which
can't wrap the key: install OpenSSL 3 (for instance ``brew install openssl@3``) and put it first in ``PATH``. Run them
in bash 4 or later: macOS's ``/bin/bash`` is 3.2, which reports a variable that isn't set but then exits 0
(``brew install bash`` installs a later one). The AWS credentials must allow creating the key, importing into it and
using it (``kms:CreateKey``, ``kms:GetParametersForImport``, ``kms:ImportKeyMaterial``, ``kms:GetPublicKey`` and
``kms:Sign``).

The commands of steps 3 and 4 are files in this package, shown below as they are:
``infrahouse_core/github_app_kms/import-key-material.sh`` and ``check-key.sh``. Paste them into bash, or run the
installed files:

.. code-block:: bash

   scripts=$(python3 -c 'from importlib.resources import files; print(files("infrahouse_core.github_app_kms"))')
   bash "$scripts/import-key-material.sh"
   bash "$scripts/check-key.sh"

The ``kms`` test of `terraform-aws-actions-runner <https://github.com/infrahouse/terraform-aws-actions-runner>`_ runs
the same two files, from the installed package, on every run: the commands on this page are the tested ones.

Steps
-----

1. **Generate a private key** in the App's settings on GitHub (Private keys → Generate a private key). GitHub
   downloads it as a PEM file. Set ``PEM_FILE`` to the path of the PEM file, and ``GITHUB_APP_ID`` to the App ID,
   from the same page.

2. **Create the KMS key**, in the account and region where the caller will sign:

   .. code-block:: bash

      aws kms create-key \
        --key-spec RSA_2048 \
        --key-usage SIGN_VERIFY \
        --origin EXTERNAL \
        --description "Private key of GitHub App $GITHUB_APP_ID" \
        --query KeyMetadata.Arn \
        --output text

   It prints the key ARN. Set ``KEY_ARN`` to it. The key is in the ``PendingImport`` state until the next step.

3. **Import the App's key**, with ``KEY_ARN`` and ``PEM_FILE`` set:

   .. literalinclude:: ../src/infrahouse_core/github_app_kms/import-key-material.sh
      :language: bash

   The intermediate files, the PKCS#8 copy of the key among them, stay in a private temporary directory that is
   deleted at the end. The key is now ``Enabled``.

4. **Check the key**, with ``GITHUB_APP_ID``, ``KEY_ARN`` and ``PEM_FILE`` set:

   .. literalinclude:: ../src/infrahouse_core/github_app_kms/check-key.sh
      :language: bash

   It prints the App's slug. The JWT is passed to ``curl`` in a file, so it doesn't show up in the process list.

5. **Configure the caller.** Give the caller's own IAM role, and no other principal, ``kms:Sign`` on the key, for the
   one signing algorithm :class:`~infrahouse_core.github.KMSSigner` uses. That role is used by this caller only: for
   a GitHub Actions workflow, a role assumed through GitHub OIDC whose trust policy pins the repository and the
   trigger, and never a runner's instance role, which every job on the pool can use (see "One IAM role per caller"
   above).

   .. code-block:: terraform

      data "aws_iam_policy_document" "sign_as_github_app" {
        statement {
          actions   = ["kms:Sign"]
          resources = ["arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"]
          condition {
            test     = "StringEquals"
            variable = "kms:SigningAlgorithm"
            values   = ["RSASSA_PKCS1_V1_5_SHA_256"]
          }
        }
      }

   The key policy must let that grant take effect. The default key policy, which ``create-key`` attaches when it is
   given none, does: it delegates access to IAM. Then any principal in the account whose IAM policies allow
   ``kms:Sign`` on the key can sign as the App, an administrator for instance. To allow signing to the caller only, use
   a key policy that keeps key administration for the account and grants ``kms:Sign`` only to the caller's role, with
   the same condition.

   The caller gets its tokens with the key ARN, the key's region and the App ID:

   .. code-block:: python

      from infrahouse_core.github import GitHubAppTokenSource, KMSSigner

      source = GitHubAppTokenSource(
          123456,  # the GitHub App ID
          KMSSigner("arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab", region="us-west-2"),
      )
      token = source.installation_token("my-org", permissions={"organization_self_hosted_runners": "write"})

   The caller calls KMS in the key's region. From a private subnet, that takes a NAT gateway or a KMS VPC endpoint
   (``com.amazonaws.<region>.kms``).

   For the runner pools of terraform-aws-actions-runner, set ``github_app_kms_key_arn`` and ``github_app_id``: its
   README, `GitHub App key in KMS <https://github.com/infrahouse/terraform-aws-actions-runner#github-app-key-in-kms>`_,
   has the module block and the key policy for its Lambdas.

6. **Delete the PEM** once the caller works: the file GitHub downloaded, any copy of it, and any copy in Secrets
   Manager, once no caller reads it. The key in KMS is now the only copy. A copy that can't be deleted, in an old
   version of a Terraform state for instance, works until the key is deleted on GitHub: rotate the key to make it
   useless.

Rotation
--------

A GitHub App can have several keys at once, so a rotation has no downtime: generate a new key on GitHub, import it
into a new KMS key (steps 2 to 4), switch the caller to the new KMS key and check that it works, then delete the old
key on GitHub and schedule the old KMS key for deletion. A KMS key with imported asymmetric key material holds that key
for its whole life: KMS doesn't rotate it, and it can't take another key.

A lost key
----------

A KMS key scheduled for deletion can be restored with ``aws kms cancel-key-deletion`` until the pending window ends.
After that, the key is gone, and so is the App's key if the PEM was deleted. Deleting the imported key material
(``aws kms delete-imported-key-material``) loses it the same way, because the KMS key takes back only the same key
material. Either way, generate a new key on GitHub, import it into a new KMS key and switch the caller to it, as for
a rotation, and delete the lost key on GitHub.
