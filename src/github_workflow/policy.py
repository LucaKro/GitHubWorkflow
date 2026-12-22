"""
The rules every write the workflow makes passes first: only the owner's repository,
never the default branch directly, and commits that credit no assistant.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property

from domain_model.git.commands import GitCommandRunner, GitIdentity
from domain_model.git.identity import PersonIdentity
from domain_model.git.revisions import BranchName
from domain_model.github.repository_client import RepositoryDetails

from github_workflow.checkout import ProjectCheckout
from github_workflow.exceptions import (
    AssistantCreditError,
    DefaultBranchWriteError,
    DetachedHeadError,
    MergeInProgressError,
    NoMergeInProgressError,
)
from github_workflow.remotes import OwnedRemote

# %% attribution


class Attribution(StrEnum):
    """
    How a commit acknowledges an assistant's help, and how one would credit it instead.
    """

    ACKNOWLEDGEMENT = "Made with AI assistance"
    """
    The line every commit's message carries.
    """

    CO_AUTHOR_TRAILER = "co-authored-by:"
    """
    The trailer crediting a co-author, compared in lower case.
    """


class AssistantMarker(StrEnum):
    """
    What marks an identity, written as ``Name <address>``, as an assistant's; compared
    in lower case.
    """

    ANTHROPIC = "anthropic.com"
    """
    The domain an assistant's commit address is at.
    """

    CLAUDE = "claude"
    """
    The assistant's name, when it is the whole name.
    """

    @classmethod
    def names_an_assistant(cls, identity: str) -> bool:
        """
        :param identity: An identity, as ``Name <address>`` with anything after it.
        :return: Whether it is an assistant's.
        """
        person = PersonIdentity.parse(identity)
        domain = person.domain
        on_the_domain = domain == cls.ANTHROPIC or domain.endswith(f".{cls.ANTHROPIC}")
        return on_the_domain or person.name.casefold() == cls.CLAUDE


@dataclass(frozen=True)
class CommitAttribution:
    """
    Whom the commits made in one checkout credit.
    """

    git: GitCommandRunner
    """
    Runs git in the checkout.
    """

    def compose_message(self, message: str) -> str:
        """
        :param message: The message asked for.
        :return: It, acknowledging the assistant's help.
        :raises AssistantCreditError: If the commit's author or committer, or a trailer
            of the message, credits an assistant.
        """
        for identity in GitIdentity:
            recorded = self.git.identity(identity)
            if AssistantMarker.names_an_assistant(recorded):
                raise AssistantCreditError(recorded)
        for line in message.splitlines():
            trailer, _, co_author = line.strip().partition(":")
            credits_co_author = (
                f"{trailer.casefold()}:" == Attribution.CO_AUTHOR_TRAILER
            )
            if credits_co_author and AssistantMarker.names_an_assistant(co_author):
                raise AssistantCreditError(line.strip())
        if Attribution.ACKNOWLEDGEMENT in message:
            return message
        return f"{message.rstrip()}\n\n{Attribution.ACKNOWLEDGEMENT}"


# %% the rules


@dataclass(frozen=True)
class WritePolicy:
    """
    Where the workflow writes, and what it refuses to write.
    """

    checkout: ProjectCheckout
    """
    The checkout the writes start from.
    """

    remote: OwnedRemote
    """
    The owner's remote, the only one written to.
    """

    details: RepositoryDetails
    """
    Reads the repository's default branch.
    """

    @cached_property
    def default_branch(self) -> BranchName:
        """
        The branch only pull requests change.
        """
        return self.details.default_branch()

    def work_branch(self) -> BranchName:
        """
        :return: The checked-out branch, which a commit or a push may change.
        :raises DetachedHeadError: If no branch is checked out.
        :raises DefaultBranchWriteError: If it is the default branch.
        """
        branch = self.checkout.working_tree.checked_out_branch()
        if branch is None:
            raise DetachedHeadError()
        if branch.name == self.default_branch:
            raise DefaultBranchWriteError(branch.name)
        return branch.name

    def refuse_while_merging(self, branch: BranchName) -> None:
        """
        :param branch: The checked-out branch.
        :raises MergeInProgressError: If a merge is in progress on it.
        """
        if self.checkout.merge.in_progress():
            raise MergeInProgressError(branch)

    def branch_being_merged(self) -> BranchName:
        """
        :return: The work branch, which a merge is in progress on.
        :raises DetachedHeadError: If no branch is checked out.
        :raises DefaultBranchWriteError: If it is the default branch.
        :raises NoMergeInProgressError: If no merge is in progress.
        """
        branch = self.work_branch()
        if not self.checkout.merge.in_progress():
            raise NoMergeInProgressError(branch)
        return branch

    def commit_message(self, message: str) -> str:
        """
        :param message: The message asked for.
        :return: It, acknowledging the assistant's help.
        :raises AssistantCreditError: If the commit's author or committer, or a trailer
            of the message, credits an assistant.
        """
        return CommitAttribution(self.checkout.git).compose_message(message)
