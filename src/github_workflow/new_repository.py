"""
Putting a project that is only on this machine on GitHub as a new repository of the
owner's.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from domain_model.git.commands import GitCommandRunner
from domain_model.git.remotes import ProposedPush, Remote, RemoteName
from domain_model.git.revisions import BranchName, LocalBranch
from domain_model.github.repository_client import RepositoryCreation
from domain_model.repository import Repository

from github_workflow.checkout import ProjectCheckout
from github_workflow.exceptions import (
    AlreadyARepositoryError,
    DetachedHeadError,
    ForeignRepositoryError,
    PushRefusedError,
)
from github_workflow.policy import CommitAttribution
from github_workflow.push_hook import PushHook
from github_workflow.settings import WorkflowSettings
from github_workflow.workflow_step import WorkflowStep

# %% starting a repository


@dataclass(frozen=True)
class ProjectPublication(WorkflowStep):
    """
    A project in a directory made a repository with a first commit of the files named,
    authored as the person, and pushed to a new, private repository of the owner's. A
    repository without a remote that has commits already is pushed as it is.

    :raises ForeignRepositoryError: If the repository would be somebody else's.
    :raises AlreadyARepositoryError: If the directory lies inside a repository, or in
        one with a remote.
    :raises AssistantCreditError: If the commit would credit an assistant.
    :raises GitHubRequestFailed: If GitHub does not create the repository.
    :raises PushRefusedError: If the first push fails.
    """

    repository: Repository
    """
    The repository to create.
    """

    directory: Path
    """
    The project's root.
    """

    creation: RepositoryCreation
    """
    Creates it on GitHub.
    """

    settings: WorkflowSettings
    """
    Whose repositories are created.
    """

    message: str
    """
    The first commit's message.
    """

    paths: Sequence[Path]
    """
    The files of the first commit.
    """

    addresses: tuple[str, ...]
    """
    Where the repository is pushed to, the preferred address first.
    """

    first_branch: BranchName = BranchName("main")
    """
    The branch a new repository starts with.
    """

    def run(self) -> str:
        if not self.settings.owns(self.repository):
            raise ForeignRepositoryError(self.repository, self.settings.owner)
        checkout = self.prepare_checkout()
        branch = checkout.working_tree.checked_out_branch()
        if branch is None:
            raise DetachedHeadError()
        if branch.commit_or_none() is None:
            message = CommitAttribution(checkout.git).compose_message(self.message)
            checkout.working_tree.commit(message, self.paths)
        self.creation.create_private()
        address = checkout.git.first_reachable(self.addresses)
        remote = Remote.configure(checkout.git, RemoteName.ORIGIN, address)
        pushed = ProposedPush(
            remote.branch(branch.name),
            LocalBranch(checkout.git, branch.name),
            sets_upstream=True,
            runs_push_hook=False,
        ).publish()
        if not pushed.succeeded:
            raise PushRefusedError(branch.name, pushed.error_output)
        refused = PushHook(checkout, Path(sys.executable)).install()
        created = f"created {self.repository}, private, and pushed {branch.name} to it"
        return "; ".join(
            [f"{created}: {self.repository.url}", *(line.text for line in refused)]
        )

    def prepare_checkout(self) -> ProjectCheckout:
        """
        :return: The directory as a repository, made one when it is in none.
        :raises AlreadyARepositoryError: If it lies inside a repository, or in one with
            a remote.
        """
        existing = ProjectCheckout.from_directory_or_none(self.directory)
        if existing is None:
            return ProjectCheckout(
                GitCommandRunner.create_repository(self.directory, self.first_branch)
            )
        inside = existing.root.resolve() != self.directory.resolve()
        if inside or Remote.read_configured(existing.git):
            raise AlreadyARepositoryError(self.directory)
        return existing
