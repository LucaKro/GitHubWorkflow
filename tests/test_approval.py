"""
Tests for :mod:`github_workflow.approval`: a command line running exactly one workflow
command a session runs on its own, through the launcher, is approved; every other line
is left to the session's permissions.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from domain_model.locations import PathEnumeration, PythonProjectFile

from github_workflow import approval
from github_workflow.approval import ApprovalStatus, SessionCommandApproval
from github_workflow.plugin import Launcher

# %% the command lines


class ApprovalDataset(PathEnumeration):
    """
    Command lines the mod approves, and those it leaves.
    """

    APPROVED = Path(__file__).parent / "dataset" / "approval" / "approved.sh"
    """
    One command line per line, each a session's own workflow command.
    """

    LEFT = Path(__file__).parent / "dataset" / "approval" / "left.sh"
    """
    One command line per line, each needing the person's word or running more.
    """

    def lines(self) -> list[str]:
        """
        :return: Every command line in the file, comments left out, the directory for
            temporary files still a placeholder.
        """
        return [
            line
            for line in self.value.read_text().splitlines()
            if line and not line.startswith("#")
        ]


# %% the directories a line runs among


@dataclass(frozen=True)
class ApprovalDirectories:
    """
    A working directory holding a virtual environment whose interpreter links outside
    it, and a directory for temporary files apart from it, both built by the test.
    """

    root: Path
    """
    The directory holding both, itself neither.
    """

    @property
    def working_directory(self) -> Path:
        """
        The checkout a line runs in.
        """
        return self.root / "checkout"

    @property
    def temporary_directory(self) -> Path:
        """
        The directory for temporary files.
        """
        return self.root / "temporary"

    def build(self) -> None:
        """
        Create both directories, and a virtual environment in the checkout whose
        interpreter links to the one running the tests.
        """
        self.temporary_directory.mkdir()
        environment = self.working_directory / ".venv"
        (environment / "bin").mkdir(parents=True)
        (environment / PythonProjectFile.VIRTUAL_ENVIRONMENT_SETTINGS).write_text("")
        (environment / "bin" / "python").symlink_to(Path(sys.executable).resolve())

    def approval(self, command_line: str) -> SessionCommandApproval:
        """
        :param command_line: A line from :class:`ApprovalDataset`.
        :return: The approval of it run in the checkout.
        """
        return SessionCommandApproval(
            command_line.format(temporary_directory=self.temporary_directory),
            working_directory=self.working_directory,
            temporary_directory=self.temporary_directory,
        )


@pytest.fixture
def directories(tmp_path: Path) -> ApprovalDirectories:
    """:return: The directories a line runs among, built."""
    built = ApprovalDirectories(tmp_path)
    built.build()
    return built


# %% the verdicts


@pytest.mark.parametrize("command_line", ApprovalDataset.APPROVED.lines())
def test_a_session_s_own_workflow_command_is_approved(
    command_line: str, directories: ApprovalDirectories
) -> None:
    assert directories.approval(command_line).approves() is True


@pytest.mark.parametrize("command_line", ApprovalDataset.LEFT.lines())
def test_any_other_line_is_left(
    command_line: str, directories: ApprovalDirectories
) -> None:
    assert directories.approval(command_line).approves() is False


def test_an_interpreter_linking_outside_from_no_virtual_environment_is_left(
    directories: ApprovalDirectories,
) -> None:
    (directories.working_directory / "python").symlink_to(
        Path(sys.executable).resolve()
    )

    approval = directories.approval(
        f"{Launcher.COMMAND} finding recheck 7 --python ./python"
    )

    assert approval.approves() is False


# %% entry point


@pytest.mark.parametrize(
    "command_line, status",
    [
        (ApprovalDataset.APPROVED.lines()[0], ApprovalStatus.APPROVED),
        (ApprovalDataset.LEFT.lines()[0], ApprovalStatus.LEFT),
    ],
    ids=["approved", "left"],
)
def test_the_check_exits_with_its_verdict(
    command_line: str, status: ApprovalStatus
) -> None:
    finished = subprocess.run(
        [sys.executable, "-m", approval.__name__],
        input=command_line,
        capture_output=True,
        text=True,
    )

    assert finished.returncode == status


def test_a_line_whose_quotes_do_not_balance_is_not_approved() -> None:
    finished = subprocess.run(
        [sys.executable, "-m", approval.__name__],
        input=f"{Launcher.COMMAND} push 'unbalanced",
        capture_output=True,
        text=True,
    )

    assert finished.returncode != ApprovalStatus.APPROVED
