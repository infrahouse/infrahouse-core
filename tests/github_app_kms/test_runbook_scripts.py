"""
Tests for the runbook "GitHub App key in KMS" and its two scripts (SEC-46 slice 4).

The runbook (``docs/github_app_kms.rst``) shows the package's scripts with ``literalinclude``, and
terraform-aws-actions-runner's ``kms`` test runs them from the installed package. These tests check the two ends of
that: the runbook includes the package's files, and the built sdist and wheel carry them byte for byte. The scripts
need AWS and GitHub, so only their failure without input runs here; the module's ``kms`` test runs them for real.
"""

import os
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_DIR / "src" / "infrahouse_core" / "github_app_kms"
RUNBOOK = REPO_DIR / "docs" / "github_app_kms.rst"
# In the runbook's order: step 3, then step 4.
SCRIPTS = ("import-key-material.sh", "check-key.sh")
LITERALINCLUDE = re.compile(r"^[ \t]*\.\. literalinclude::[ \t]+(?P<path>\S+)[ \t]*$", re.MULTILINE)


@pytest.fixture(scope="module")
def bash() -> str:
    """
    Return the first bash 4 or later in ``PATH``, the runbook's prerequisite.

    macOS's ``/bin/bash`` is 3.2. When a variable isn't set, it reports the error but exits 0 if an EXIT trap is set,
    as the scripts' traps are, so it can't show that a script fails.

    :return: The path of the bash.
    """
    for directory in os.environ["PATH"].split(os.pathsep):
        candidate = Path(directory) / "bash"
        if not os.access(candidate, os.X_OK):
            continue
        major = subprocess.run(
            [str(candidate), "--noprofile", "--norc", "-c", "echo ${BASH_VERSINFO[0]}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if int(major) >= 4:
            return str(candidate)
    pytest.skip("The runbook's scripts need bash 4 or later, and there is none in PATH.")


@pytest.fixture(scope="module")
def distributions(tmp_path_factory) -> Path:
    """
    Build the sdist, then the wheel from the sdist, as ``python -m build`` does without options.

    A wheel built from the sdist has a file only if the sdist has it too.

    :return: The directory with the sdist and the wheel.
    """
    out_dir = tmp_path_factory.mktemp("dist")
    result = subprocess.run(
        [sys.executable, "-m", "build", "--outdir", str(out_dir), str(REPO_DIR)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"python -m build failed:\n{result.stdout}\n{result.stderr}"
    return out_dir


def test_runbook_includes_the_package_scripts():
    """The runbook includes each script of the package, in step order, and no other file."""
    included = [(RUNBOOK.parent / match["path"]).resolve() for match in LITERALINCLUDE.finditer(RUNBOOK.read_text())]
    assert included == [SCRIPTS_DIR / name for name in SCRIPTS]
    assert sorted(SCRIPTS_DIR.glob("*.sh")) == sorted(included), "A script in the package isn't in the runbook."


@pytest.mark.parametrize("name", SCRIPTS)
def test_runbook_has_no_copy_of_a_script(name):
    """No command of a script is copied into the runbook's source, where it could drift from the tested file."""
    runbook = RUNBOOK.read_text()
    commands = [line.strip() for line in (SCRIPTS_DIR / name).read_text().splitlines()]
    # Long lines only: a short one, such as ")" or "umask 077", can be in the runbook for its own reasons.
    copied = [line for line in commands if len(line) >= 30 and not line.startswith("#") and line in runbook]
    assert not copied, f"The runbook copies {name}; include the package's file instead: {copied}"


def test_wheel_has_the_scripts(distributions):
    """The wheel installs each script under infrahouse_core/github_app_kms, byte for byte."""
    (wheel,) = distributions.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        for name in SCRIPTS:
            assert archive.read(f"infrahouse_core/github_app_kms/{name}") == (SCRIPTS_DIR / name).read_bytes(), name


def test_sdist_has_the_scripts(distributions):
    """The sdist has each script, byte for byte."""
    (sdist,) = distributions.glob("*.tar.gz")
    root = sdist.name.removesuffix(".tar.gz")
    with tarfile.open(sdist) as archive:
        for name in SCRIPTS:
            member = archive.extractfile(f"{root}/src/infrahouse_core/github_app_kms/{name}")
            assert member is not None, name
            assert member.read() == (SCRIPTS_DIR / name).read_bytes(), name


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_is_valid_bash(name, bash):
    """bash parses each script."""
    result = subprocess.run([bash, "-n", str(SCRIPTS_DIR / name)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_stops_without_key_arn(name, bash, tmp_path):
    """Without KEY_ARN, a script stops before it makes a file or runs a command."""
    result = _run_script(bash, name, tmp_path, {})
    assert result.returncode != 0
    assert "KEY_ARN: unbound variable" in result.stderr
    assert not list(tmp_path.iterdir())


def test_import_deletes_its_files_when_it_fails(bash, tmp_path):
    """When the import fails after it made its private directory, it fails and the directory is deleted."""
    result = _run_script(
        bash,
        "import-key-material.sh",
        tmp_path,
        {"KEY_ARN": "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"},
    )
    assert result.returncode != 0
    assert "PEM_FILE: unbound variable" in result.stderr
    assert not list(tmp_path.iterdir())


def _run_script(bash: str, name: str, tmp_dir: Path, variables: dict) -> subprocess.CompletedProcess:
    """
    Run a script with bash, as the runbook says, with ``variables`` and no other input.

    :param bash: The bash to run it with.
    :param name: The script's file name.
    :param tmp_dir: ``TMPDIR`` for the script, where ``mktemp -d`` makes its private directory.
    :param variables: The runbook's variables to set.
    :return: The finished process.
    """
    return subprocess.run(
        [bash, "--noprofile", "--norc", str(SCRIPTS_DIR / name)],
        stdin=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "LANG": "C", "TMPDIR": str(tmp_dir), **variables},
        capture_output=True,
        text=True,
        check=False,
    )
