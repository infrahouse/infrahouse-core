"""
The commands of the runbook "GitHub App key in KMS" (``docs/github_app_kms.rst``), as files.

* ``import-key-material.sh`` imports a GitHub App's private key into a KMS key (step 3).
* ``check-key.sh`` checks that the KMS key holds the App's key and signs as the App (step 4).

The documentation shows these files as they are, and terraform-aws-actions-runner's ``kms`` test runs them from the
installed package, so the documented commands are the tested ones. They are bash scripts that read their input from
the environment: ``KEY_ARN``, ``PEM_FILE`` and, for ``check-key.sh``, ``GITHUB_APP_ID``. Find them with
``importlib.resources``::

    from importlib.resources import files

    import_key_material = files("infrahouse_core.github_app_kms") / "import-key-material.sh"
"""
