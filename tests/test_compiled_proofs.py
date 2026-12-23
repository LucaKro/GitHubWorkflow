"""
Tests for running a finding's test in a project whose package has a compiled extension
built in place, which git does not track.
"""

from __future__ import annotations

import shutil
import site
import sys
import venv
import zlib
from dataclasses import dataclass
from pathlib import Path

import pytest

from github_workflow.checkout import ProjectCheckout
from github_workflow.proofs import ProofOutcome

from .repositories_by_owner import RepositoriesByOwner
from .test_proofs import (
    DoublingProjectFile,
    ProofDataset,
    checkout,  # noqa: F401  (a fixture)
    finding_test,
    runner,
)

# %% a project built in place


@dataclass(frozen=True)
class ProjectBuiltInPlace:
    """
    A checkout whose package was built in place, and an interpreter it is installed in.
    """

    checkout: ProjectCheckout
    """
    The checkout, its branch on GitHub.
    """

    python: str
    """
    The interpreter.
    """

    def push_native_source(self, text: str) -> None:
        """
        :param text: The text GitHub's branch has for the extension's source, which
            this checkout keeps as it was built.
        """
        source = self.checkout.root / "src" / "extension.c"
        built_from = source.read_text()
        source.write_text(text)
        git = self.checkout.git
        git.run("commit", "--quiet", "--all", "--message", "Change the extension")
        git.run("push", "--quiet", "origin", RepositoriesByOwner.default_branch)
        source.write_text(built_from)


@pytest.fixture
def project(
    checkout: ProjectCheckout, tmp_path: Path
) -> ProjectBuiltInPlace:  # noqa: F811
    """
    :return: The doubling project, its compiled extension a copy of one of Python's own.
    """
    if zlib.__spec__.origin in (None, "built-in"):
        pytest.skip("this interpreter has no extension of its own to copy")
    root = checkout.root
    package = root / DoublingProjectFile.PACKAGE
    package.parent.mkdir(parents=True)
    package.write_text(
        f"{ProofDataset.DOUBLING_WRONG.read_text()}\nfrom doubling import zlib\n"
    )
    (root / "src" / "extension.c").write_text("int version = 1;\n")
    (root / "setup.py").write_text('"""Builds the extension."""\n')
    checkout.git.run("add", ".")
    checkout.git.run("commit", "--quiet", "--message", "Doubling")
    checkout.git.run("push", "--quiet", "origin", RepositoriesByOwner.default_branch)
    shutil.copy(zlib.__spec__.origin, package.parent)
    environment = tmp_path / "environment"
    venv.create(environment, symlinks=True)
    [packages] = environment.glob("lib/python*/site-packages")
    (packages / "installed.pth").write_text(
        "\n".join([*site.getsitepackages(), str(root / "src")])
    )
    return ProjectBuiltInPlace(checkout, str(environment / "bin" / "python"))


# %% running there


@pytest.mark.skipif(sys.platform == "win32", reason="lays an environment out as POSIX")
def test_a_proof_runs_with_the_extension_built_in_place(
    project: ProjectBuiltInPlace,
) -> None:
    attempt = runner(project.checkout, project.python).attempt(
        finding_test(ProofDataset.DOUBLING_SHOWN_WRONG)
    )

    assert (attempt.outcome, "ImportError" in attempt.message) == (
        ProofOutcome.FAILS,
        False,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="lays an environment out as POSIX")
def test_an_extension_built_from_other_sources_is_left_out_and_named(
    project: ProjectBuiltInPlace,
) -> None:
    project.push_native_source("int version = 2;\n")

    attempt = runner(project.checkout, project.python).attempt(
        finding_test(ProofDataset.DOUBLING_SHOWN_WRONG)
    )

    assert attempt.outcome is ProofOutcome.BROKEN
    assert project.python in attempt.message


@pytest.mark.skipif(sys.platform == "win32", reason="lays an environment out as POSIX")
def test_an_extension_of_a_package_installed_as_a_copy_is_supplied(
    project: ProjectBuiltInPlace,
) -> None:
    packages = next(Path(project.python).parents[1].glob("lib/python*/site-packages"))
    built = (project.checkout.root / DoublingProjectFile.PACKAGE).parent
    shutil.copytree(built, packages / built.name)

    attempt = runner(project.checkout, project.python).attempt(
        finding_test(ProofDataset.DOUBLING_SHOWN_WRONG)
    )

    assert attempt.outcome is ProofOutcome.FAILS
