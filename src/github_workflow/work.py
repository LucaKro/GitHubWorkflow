"""
The writes a session makes to git and GitHub, each one step that checks the
:class:`WritePolicy` before it writes anything and reports what it did in one line.
"""

from __future__ import annotations

import sys
from abc import ABC, abstractmethod
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

from domain_model.git.commands import GitCommandRunner
from domain_model.git.conflict_markers import ConflictMarker
from domain_model.git.remotes import (
    ProposedPush,
    Remote,
    RemoteBranch,
    RemoteTrackingBranch,
    RepositoryBranch,
    UnconfiguredRemote,
)
from domain_model.git.revisions import BranchName, Commit, LocalBranch
from domain_model.git.working_tree import WorkingTree
from domain_model.github.repository_client import (
    BranchStacks,
    ForkDetails,
    IssueTracker,
    PullRequestOpener,
    PullRequestReader,
    PullRequestsFromForks,
    Reviewer,
    RewritablePullRequests,
)
from domain_model.github.review_comments import PullRequestDiff, ReviewLineComment
from domain_model.github.stack_placement import StackMove, StackPlacement
from domain_model.github.vocabulary import PullRequestState
from domain_model.repository import GitHubAddress, Repository

from github_workflow.checkout import ProjectCheckout
from github_workflow.command_line import ArgumentName, RunnableCommand
from github_workflow.exceptions import (
    BranchDeletedFromGitHubError,
    BranchNotPushedError,
    GitHubCopyRewrittenError,
    ConflictMarkersLeftError,
    DetachedHeadError,
    DraftUnfinishedError,
    ForeignPullRequestError,
    MergeCommitUndoError,
    MergeConflictError,
    NothingToDescribeError,
    PullRequestNotOpenError,
    PublishedCommitUndoError,
    PushRefusedError,
    StackedBranchMergeError,
    UnbuildablePullRequestError,
    UnfollowableCloneError,
    UnpushedCommitsError,
    UnreplaceablePullRequestError,
    UnresolvedConflictError,
)
from github_workflow.labels import IssueLabel
from github_workflow.notes.saving import NotesSave
from github_workflow.policy import WritePolicy
from github_workflow.pull_request_description import (
    AddressedIssueNumber,
    DescriptionChange,
    PersonCommandEnding,
    PullRequestDescription,
)
from github_workflow.push_hook import PushHook
from github_workflow.remotes import ForkUpstream
from github_workflow.report_lines import CountedThing
from github_workflow.settings import WorkflowSettings
from github_workflow.workflow_step import WorkflowStep

# %% branches


@dataclass(frozen=True)
class LocalBranchFollowing:
    """
    A local branch fast-forwarded to GitHub's copy, unless it has commits of its own.
    """

    tree: WorkingTree
    """
    The checkout's working tree, whose branches follow.
    """

    def follow(self, branch: RemoteBranch) -> str:
        """
        :param branch: The branch, as just fetched.
        :return: What happened to the local copy, as an addition to a report; empty
            when there is none or it is up to date.
        """
        local = LocalBranch(self.tree.git, branch.name)
        fetched = branch.tracking_branch
        at = local.commit_or_none()
        if at is None or at == fetched.commit():
            return ""
        if not at.is_contained_in(fetched):
            return f"; local {branch.name} kept: it has commits GitHub's lacks"
        if self.tree.checked_out_branch() == local:
            self.tree.fast_forward(fetched).raise_if_failed()
            return f"; local {branch.name} fast-forwarded to it"
        moved = local.fast_forward(fetched)
        if not moved.succeeded:
            return f"; local {branch.name} kept: it is checked out in another worktree"
        return f"; local {branch.name} fast-forwarded to it"


@dataclass(frozen=True)
class BranchStart(WorkflowStep):
    """
    A new work branch, checked out.

    It starts from GitHub's copy of the default branch or of another branch, which it
    records as the branch it builds on, from the repository the fork was forked from
    when only that has the branch, from another remote of the checkout when the branch
    is named ``<remote>/<branch>``, which it records as the branch's base, or from the
    local branch when none has it. When it starts from GitHub's default branch, the
    local default branch is fast-forwarded to it as well.
    """

    policy: WritePolicy
    """
    Where the branch is started from.
    """

    name: BranchName
    """
    The new branch.
    """

    base: BranchName | None = None
    """
    The branch to start from, the default branch when ``None``.
    """

    fork: ForkDetails | None = None
    """
    Reads which repository the owner's was forked from; ``None`` starts only from the
    owner's repository or the checkout.
    """

    def run(self) -> str:
        """
        :raises UpstreamRemoteNameTakenError: If only the upstream can have the branch,
            and the remote named for it reaches another repository.
        """
        base = self.policy.remote.branch(self.base or self.policy.default_branch)
        checkout = self.policy.checkout
        started = LocalBranch(checkout.git, self.name)
        fetched = base.fetch()
        if fetched.succeeded:
            started.create(base.tracking_branch)
            line = f"on {self.name}, started from {base.remote.name}/{base.name}"
            if base.name != self.policy.default_branch:
                started.write_setting(BranchSetting.STARTED_FROM, base.name)
                return line
            return f"{line}{LocalBranchFollowing(checkout.working_tree).follow(base)}"
        upstream_base = self.upstream_branch(base.name)
        if upstream_base is not None:
            started.create(upstream_base.tracking_branch)
            return (
                f"on {self.name}, started from "
                f"{upstream_base.remote.name}/{upstream_base.name}"
            )
        other_base = self.other_remote_branch(base.name)
        if other_base is not None:
            started.create(other_base.tracking_branch)
            repository = other_base.remote.fetched_repository()
            if repository is not None:
                recorded = RepositoryBranch(repository, other_base.name)
                CheckoutOtherForkBases(checkout.git).record(self.name, recorded)
            return (
                f"on {self.name}, started from "
                f"{other_base.remote.name}/{other_base.name}"
            )
        local_base = LocalBranch(checkout.git, base.name)
        if local_base.commit_or_none() is None:
            fetched.raise_if_failed()
        started.create(local_base)
        return f"on {self.name}, started from the local {base.name}"

    def upstream_branch(self, name: BranchName) -> RemoteBranch | None:
        """
        :param name: A branch the owner's repository lacks.
        :return: The branch of the repository the owner's was forked from, as just
            fetched; ``None`` when it is no fork, or that repository lacks it too.
        :raises UpstreamRemoteNameTakenError: If the remote named for the upstream
            reaches another repository.
        """
        upstream = None if self.fork is None else self.fork.upstream()
        if upstream is None:
            return None
        branch = ForkUpstream(self.policy.checkout.git, upstream).remote().branch(name)
        return branch if branch.fetch().succeeded else None

    def other_remote_branch(self, name: BranchName) -> RemoteBranch | None:
        """
        :param name: A branch neither the owner's repository nor its upstream has,
            named ``<remote>/<branch>``.
        :return: That branch of the checkout's remote of that name, as just fetched;
            ``None`` when no remote has the name, or the remote lacks the branch.
        """
        remote_name, _, branch_name = name.partition("/")
        remote = next(
            (
                remote
                for remote in Remote.read_configured(self.policy.checkout.git)
                if remote.name == remote_name
            ),
            None,
        )
        if remote is None or not branch_name:
            return None
        branch = remote.branch(BranchName(branch_name))
        return branch if branch.fetch().succeeded else None


@dataclass(frozen=True)
class BranchSwitch(WorkflowStep):
    """
    Switching to an existing branch, the checkout's or one only the owner's remote has.
    """

    policy: WritePolicy
    """
    The checkout switched in.
    """

    name: BranchName
    """
    The branch to switch to.
    """

    def run(self) -> str:
        self.policy.remote.branch(self.name).fetch()
        LocalBranch(self.policy.checkout.git, self.name).switch()
        return f"on {self.name}"


# %% committing and pushing


@dataclass(frozen=True)
class CommitWork(WorkflowStep):
    """
    A commit of named files on the work branch.
    """

    policy: WritePolicy
    """
    What may be committed where.
    """

    message: str
    """
    The commit message asked for.
    """

    paths: Sequence[Path]
    """
    The files to commit, as they are in the working tree.
    """

    def run(self) -> str:
        """
        :raises MergeInProgressError: If a merge is in progress.
        """
        branch = self.policy.work_branch()
        self.policy.refuse_while_merging(branch)
        commit = self.policy.checkout.working_tree.commit(
            self.policy.commit_message(self.message), self.paths
        )
        return f"committed {commit.hash.abbreviated} on {branch}"


@dataclass(frozen=True)
class CommitUndoing(WorkflowStep):
    """
    The work branch's last commit undone while no other branch has it, what it changed
    left staged and every file as it is.

    :raises MergeInProgressError: If a merge is in progress.
    :raises PublishedCommitUndoError: If another branch, GitHub's copy among them, has
        the commit.
    :raises MergeCommitUndoError: If the commit is a merge.
    """

    policy: WritePolicy
    """
    The checkout and its work branch.
    """

    def run(self) -> str:
        branch = self.policy.work_branch()
        self.policy.refuse_while_merging(branch)
        checkout = self.policy.checkout
        last = checkout.working_tree.head()
        if not LocalBranch(checkout.git, branch).unpublished_commit_count():
            raise PublishedCommitUndoError(branch, last.hash)
        parents = last.parents()
        if len(parents) > 1:
            raise MergeCommitUndoError(branch, last.hash)
        checkout.working_tree.reset_staged(parents[0])
        return (
            f"undid {last.hash.abbreviated} on {branch}; what it changed is still "
            f"staged"
        )


@dataclass(frozen=True)
class PushWork(WorkflowStep):
    """
    A push of the work branch to the owner's remote, never forced, after which the
    branch tracks its copy there.
    """

    policy: WritePolicy
    """
    What may be pushed where.
    """

    def run(self) -> str:
        """
        :raises MergeInProgressError: If a merge is in progress.
        """
        branch = self.policy.remote.branch(self.policy.work_branch())
        self.policy.refuse_while_merging(branch.name)
        local = LocalBranch(self.policy.checkout.git, branch.name)
        pushed = ProposedPush(branch, local, sets_upstream=True).publish()
        if not pushed.succeeded:
            raise PushRefusedError(branch.name, pushed.error_output)
        return f"pushed {branch.name} to {self.policy.remote.repository.full_name}"


# %% pull requests


class DescriptionEnding(ABC):
    """
    What the description of a pull request ends with, given its branch and the branch it
    targets.
    """

    @abstractmethod
    def append_once(
        self,
        body: str,
        branch: BranchName,
        base: BranchName,
        labels: Sequence[str] = (),
    ) -> str:
        """
        :param body: A pull request's description, which may end with it already.
        :param branch: The pull request's branch.
        :param base: The branch it targets.
        :param labels: The pull request's labels, none for one yet to be opened.
        :return: The description, ending with it once where a pull request onto that
            base and so labelled ends with it; unchanged otherwise.
        """


# %% the base a work branch was started from on another fork


class BranchSetting(StrEnum):
    """
    The settings the workflow keeps for a branch in the checkout's git configuration.
    """

    OTHER_FORK_BASE = "githubWorkflowBase"
    """
    The branch of another fork the branch was started from, as ``owner/name:branch``.
    """

    STARTED_FROM = "githubWorkflowStartedFrom"
    """
    The branch of the owner's repository, other than the default branch, the branch was
    started from.
    """


class OtherForkBases(ABC):
    """
    The branches of other forks of the same upstream that work branches were started
    from, each mirrored onto the owner's fork for the work branch's draft to target.
    """

    @abstractmethod
    def read(self, branch: BranchName) -> RepositoryBranch | None:
        """
        :param branch: A work branch.
        :return: The other fork's branch it was started from, ``None`` for none.
        """

    @abstractmethod
    def mirror(self, base: RepositoryBranch, owned: Remote) -> BranchName:
        """
        Push the other fork's branch, as it is now, to its mirror on the owner's fork.

        :param base: The other fork's branch.
        :param owned: The owner's remote.
        :return: The mirror's branch.
        :raises GitCommandFailed: If the branch cannot be fetched or pushed.
        """

    @staticmethod
    def mirror_name(base: RepositoryBranch) -> BranchName:
        """
        :param base: A branch of another fork.
        :return: The branch mirroring it on the owner's fork, ``<owner>/<branch>``.
        """
        return BranchName(f"{base.repository.owner}/{base.branch}")


@dataclass(frozen=True)
class CheckoutOtherForkBases(OtherForkBases):
    """
    The other forks' branches the checkout's work branches were started from, kept in
    its git configuration.
    """

    git: GitCommandRunner
    """
    Runs git in the checkout.
    """

    def read(self, branch: BranchName) -> RepositoryBranch | None:
        recorded = LocalBranch(self.git, branch).read_setting(
            BranchSetting.OTHER_FORK_BASE
        )
        return None if recorded is None else RepositoryBranch.parse(recorded)

    def record(self, branch: BranchName, base: RepositoryBranch) -> None:
        """
        :param branch: A work branch.
        :param base: The other fork's branch it was started from.
        """
        LocalBranch(self.git, branch).write_setting(
            BranchSetting.OTHER_FORK_BASE, base.full_name
        )

    def mirror(self, base: RepositoryBranch, owned: Remote) -> BranchName:
        source = next(
            (
                remote
                for remote in Remote.read_configured(self.git)
                if remote.fetched_repository() == base.repository
            ),
            None,
        ) or UnconfiguredRemote(
            self.git,
            base.repository.owner,
            base.repository.rooted_clone_url(),
            base.repository,
        )
        branch = source.branch(base.branch)
        branch.fetch().raise_if_failed()
        mirror = owned.branch(self.mirror_name(base))
        ProposedPush(mirror, branch.tracking_branch).publish().raise_if_failed()
        return mirror.name


class PullRequestRetirement(ABC):
    """
    An open pull request of the owner's that a session no longer needs, closed and
    marked as closed by a session, with why.
    """

    @abstractmethod
    def retire(self, number: int, reason: str) -> None:
        """
        :param number: The pull request.
        :param reason: Why it is closed, commented on it.
        """


@dataclass(frozen=True)
class Replacement:
    """
    The pull request a new draft replaces, closed once the draft is open.
    """

    number: int
    """
    The pull request replaced.
    """

    retirement: PullRequestRetirement
    """
    Closes it.
    """


@dataclass(frozen=True)
class DraftOpening(WorkflowStep):
    """
    A draft pull request for the pushed work branch, onto the default branch or stacked
    on another pull request.
    """

    policy: WritePolicy
    """
    What may be opened where.
    """

    opener: PullRequestOpener
    """
    Opens the pull request.
    """

    placement: StackPlacement
    """
    Stacks it on another pull request, when asked to.
    """

    issue_labels: PullRequestOpenedLabelling
    """
    Labels the issues its description closes.
    """

    title: str
    """
    The pull request's title.
    """

    body: str
    """
    Its description.
    """

    below: int | None = None
    """
    The pull request to stack it on, ``None`` to target the default branch.
    """

    ending: DescriptionEnding | None = None
    """
    What the description of a draft onto the default branch ends with, ``None`` for
    nothing.
    """

    replacement: Replacement | None = None
    """
    The pull request the draft replaces, ``None`` for none.
    """

    other_fork_bases: OtherForkBases | None = None
    """
    The other forks' branches work branches were started from, which a draft onto the
    default branch targets the mirror of instead; ``None`` targets the default branch.
    """

    def run(self) -> str:
        """
        :raises UnreplaceablePullRequestError: If the pull request to replace is not
            open, is on another repository, or is the work branch's own.
        :raises StackBaseNotOpenError: If the pull request to stack on is not open;
            nothing is opened then.
        :raises DraftUnfinishedError: If closing the replaced pull request, labelling
            the issues or stacking the draft fails once it is opened.
        """
        branch = self.policy.remote.branch(self.policy.work_branch())
        if not branch.exists():
            raise BranchNotPushedError(branch.name)
        if self.replacement is not None:
            self.check_replaceable(self.replacement.number, branch.name)
        base = (
            self.default_base(branch.name)
            if self.below is None
            else self.placement.open_pull_request(self.below).head.branch
        )
        body = (
            self.body
            if self.ending is None
            else self.ending.append_once(self.body, branch.name, base)
        )
        number = self.opener.open_draft(branch.name, base, self.title, body)
        try:
            return self.finish(number, branch.name, base, body)
        except Exception as raised:
            raise DraftUnfinishedError(number, str(raised)) from raised

    def default_base(self, branch: BranchName) -> BranchName:
        """
        :param branch: The work branch.
        :return: The branch a draft not stacked on another targets: the mirror of the
            other fork's branch the work branch was started from, pushed now, or else
            the default branch.
        """
        recorded = (
            None
            if self.other_fork_bases is None
            else self.other_fork_bases.read(branch)
        )
        if recorded is None:
            return self.policy.default_branch
        return self.other_fork_bases.mirror(recorded, self.policy.remote)

    def finish(
        self, number: int, branch: BranchName, base: BranchName, body: str
    ) -> str:
        """
        Close the pull request the opened draft replaces, label the issues the draft
        closes, and stack it, where asked to.

        :param number: The opened draft.
        :param branch: The work branch it was opened from.
        :param base: The branch it targets.
        :param body: Its description.
        :return: What was done.
        """
        link = self.policy.remote.repository.issue_link(number)
        opened = f"opened draft {link}: {branch} onto {base}"
        stack = None
        if self.replacement is not None:
            replaced = self.replacement.number
            stack = self.placement.put_in_place(replaced, number)
            self.replacement.retirement.retire(replaced, f"Replaced by #{number}.")
            opened += f"; closed #{replaced}, which it replaces: tell the person"
        labelled = self.issue_labels.add_label_to_issues(
            AddressedIssueNumber.read_issue_numbers(body)
        )
        if labelled:
            named = ", ".join(f"#{issue}" for issue in labelled)
            opened += f"; labelled {named} {IssueLabel.PULL_REQUEST_OPENED}"
        if stack is None and self.below is not None:
            stack = self.placement.place(self.below, number)
        if stack is not None:
            return f"{opened}, in stack {stack.number}"
        if self.below is None:
            return opened
        return (
            f"{opened}, beside what is stacked on #{self.below} already, so in no "
            f"GitHub stack"
        )

    def check_replaceable(self, number: int, branch: BranchName) -> None:
        """
        :param number: The pull request to replace.
        :param branch: The work branch the draft is opened from.
        :raises UnreplaceablePullRequestError: If it is not open, is on another
            repository, or is the work branch's own.
        """
        replaced = self.placement.host.pull_request(number)
        repository = self.policy.remote.repository.full_name
        if replaced.state is not PullRequestState.OPEN:
            raise UnreplaceablePullRequestError(number, f"it is {replaced.state}")
        if replaced.head.repository != repository:
            raise UnreplaceablePullRequestError(
                number, f"its branch is not on {repository}"
            )
        if replaced.head.branch == branch:
            raise UnreplaceablePullRequestError(
                number, "it is this branch's own: rewrite it with `describe` instead"
            )


@dataclass(frozen=True)
class PullRequestOpenedLabelling:
    """
    :attr:`IssueLabel.PULL_REQUEST_OPENED` on the issues a pull request's description
    addresses, put on when it opens and taken off when it is closed unmerged.
    """

    issues: IssueTracker
    """
    The issues, and the labels they are given.
    """

    def add_label_to_issues(self, issues: Sequence[int]) -> list[int]:
        """
        :param issues: The numbers of the issues an opened pull request addresses.
        :return: The issues, now labelled.
        """
        if not issues:
            return []
        self.issues.create_missing_labels([IssueLabel.PULL_REQUEST_OPENED])
        for issue in issues:
            self.issues.add_labels(issue, [IssueLabel.PULL_REQUEST_OPENED])
        return list(issues)

    def remove_label_from_issues(self, issues: Sequence[int]) -> list[int]:
        """
        :param issues: The numbers of issues a pull request no longer addresses.
        :return: Those that carried the label, no longer labelled.
        """
        carrying = [
            issue
            for issue in issues
            if IssueLabel.PULL_REQUEST_OPENED in self.issues.issue(issue).labels
        ]
        for issue in carrying:
            self.issues.remove_label(issue, IssueLabel.PULL_REQUEST_OPENED)
        return carrying


@dataclass(frozen=True)
class DescriptionRewrite(WorkflowStep):
    """
    A new description, title or both for an open pull request on the owner's repository,
    a draft or ready for review, so it follows the pushed commits; a closed or merged
    one keeps its own. A new description ends as a draft onto the same base does.

    :raises NothingToDescribeError: If neither is given.
    :raises PullRequestNotOpenError: If the pull request is not open.
    :raises ForeignPullRequestError: If it was opened from another repository.
    """

    pull_requests: RewritablePullRequests
    """
    Reads the pull request and the repository's default branch, and writes its
    description and title.
    """

    number: int
    """
    The pull request.
    """

    body: str | None
    """
    The new description, ``None`` to keep the old one.
    """

    title: str | None = None
    """
    The new title, ``None`` to keep the old one.
    """

    ending: DescriptionEnding | None = None
    """
    What the new description of a pull request onto the default branch ends with,
    ``None`` for nothing.
    """

    repository: Repository = field(kw_only=True)
    """
    The owner's repository, which the pull request's branch has to be on.
    """

    def run(self) -> str:
        if self.body is None and self.title is None:
            raise NothingToDescribeError(self.number)
        pull_request = self.pull_requests.pull_request(self.number)
        if pull_request.state is not PullRequestState.OPEN:
            raise PullRequestNotOpenError(self.number)
        if pull_request.head.repository != self.repository.full_name:
            raise ForeignPullRequestError(self.number, pull_request.head.repository)
        rewritten = []
        if self.body is not None:
            body = (
                self.body
                if self.ending is None
                else self.ending.append_once(
                    self.body,
                    pull_request.head.branch,
                    pull_request.base,
                    pull_request.labels,
                )
            )
            self.pull_requests.set_description(self.number, body)
            rewritten.append("description")
        if self.title is not None:
            self.pull_requests.set_issue_title(self.number, self.title)
            rewritten.append("title")
        return f"rewrote the {' and '.join(rewritten)} of #{self.number}"


@dataclass(frozen=True)
class RetargetedDescriptions:
    """
    The descriptions of pull requests pointed at another branch, ended as one onto that
    branch is.
    """

    pull_requests: RewritablePullRequests
    """
    Reads the pull requests and writes their descriptions.
    """

    ending: DescriptionEnding
    """
    What a description ends with, given the branch targeted.
    """

    def follow_base(self, number: int) -> str:
        """
        End a pull request's description as its branch and base ask for now.

        :param number: The pull request, pointed at another branch.
        :return: What a session has to look at, as its own words are left as they are.
        """
        pull_request = self.pull_requests.pull_request(number)
        old = pull_request.body or ""
        new = self.ending.append_once(
            PersonCommandEnding.remove_command_endings(old),
            pull_request.head.branch,
            pull_request.base,
            pull_request.labels,
        )
        if new.strip() != old.strip():
            self.pull_requests.set_description(number, new)
        describe = RunnableCommand.DESCRIBE.usage(
            ArgumentName.NUMBER, values={ArgumentName.NUMBER: str(number)}
        )
        return (
            f"#{number}'s description may still name the branch it was stacked on: read "
            f"it, and correct it with `{describe}`"
        )

    def follow_moves(self, moves: Sequence[StackMove]) -> list[str]:
        """
        :param moves: Pull requests just pointed at another branch.
        :return: Each move, and what a session has to look at.
        """
        return [
            line
            for move in moves
            for line in (move.described, self.follow_base(move.number))
        ]


class WorkPrecondition(ABC):
    """
    What has to hold before a session opens or rewrites a pull request working on
    something, checked before anything is written.
    """

    @abstractmethod
    def check_holds(self) -> None:
        """
        Check that it holds.

        :raises Exception: Of a type naming what does not hold, when it does not.
        """


class DescriptionRemark(ABC):
    """
    Something to tell a session about a description it had written.
    """

    @abstractmethod
    def remark_on(self, description: str, addressed: Collection[int]) -> str | None:
        """
        :param description: A pull request's description.
        :param addressed: The issues the pull request addresses.
        :return: What to tell, ``None`` for nothing.
        """


@dataclass(frozen=True)
class DescribedDraftOpening(WorkflowStep):
    """
    A draft whose description the workflow writes from the session's text and the issues
    the draft addresses, once every precondition holds.
    """

    draft: DraftOpening
    """
    Opens the draft, with the description written.
    """

    change: DescriptionChange
    """
    What the session gives the description.
    """

    preconditions: tuple[WorkPrecondition, ...] = ()
    """
    What has to hold before the draft is opened.
    """

    remark: DescriptionRemark | None = None
    """
    What to tell about the description once the draft is open, ``None`` for nothing.
    """

    def run(self) -> str:
        """
        :raises MissingWhyError: If the description would say nowhere why the draft
            matters.
        """
        description = PullRequestDescription("").apply_change(
            self.change, self.draft.issue_labels.issues
        )
        body = description.to_markdown(self.draft.policy.remote.repository)
        for precondition in self.preconditions:
            precondition.check_holds()
        opened = replace(self.draft, body=body).run()
        addressed = [issue.issue.number for issue in description.addressed_issues]
        remarked = self.remark and self.remark.remark_on(body, addressed)
        return f"{opened}; {remarked}" if remarked else opened


class PersonCommandSuggestion(ABC):
    """
    A command line only the person runs, suggested to them once a pull request is
    rewritten.
    """

    @abstractmethod
    def suggest_person_command(self, number: int, branch: BranchName) -> str | None:
        """
        :param number: The rewritten pull request.
        :param branch: Its branch.
        :return: The command line, with when the person runs it; ``None`` when there
            is none to suggest.
        """


@dataclass(frozen=True)
class DescribedRewrite(WorkflowStep):
    """
    A rewrite of an open pull request whose new description the workflow writes from
    what the session changes in it, the rest kept, once every precondition holds; the
    issues it newly addresses are labelled, those it no longer addresses unlabelled, and
    a command line the person may want to run then is suggested.
    """

    rewrite: DescriptionRewrite
    """
    Writes the new description and title.
    """

    change: DescriptionChange
    """
    What the session changes in the description.
    """

    issue_labels: PullRequestOpenedLabelling
    """
    Reads the issues addressed and labels them.
    """

    preconditions: tuple[WorkPrecondition, ...] = ()
    """
    What has to hold before the description is rewritten.
    """

    person_command_suggestion: PersonCommandSuggestion | None = None
    """
    Suggests a command line to the person once the pull request is rewritten, ``None``
    for none.
    """

    remark: DescriptionRemark | None = None
    """
    What to tell about the new description, ``None`` for nothing.
    """

    def run(self) -> str:
        """
        :raises IssueNamedTwiceError: If the change names an issue twice.
        :raises MissingWhyError: If the description would say nowhere why the pull
            request matters.
        """
        rewrite = self.rewrite
        pull_request = rewrite.pull_requests.pull_request(rewrite.number)
        done = (
            [rewrite.run()]
            if self.change.is_empty
            else self.rewrite_description(pull_request.body or "")
        )
        suggested = (
            None
            if self.person_command_suggestion is None
            else self.person_command_suggestion.suggest_person_command(
                rewrite.number, pull_request.head.branch
            )
        )
        return "; ".join(done if suggested is None else [*done, suggested])

    def rewrite_description(self, old: str) -> list[str]:
        """
        :param old: The pull request's description as it is.
        :return: What was done.
        """
        rewrite = self.rewrite
        issues = self.issue_labels.issues
        description = PullRequestDescription.from_text(old, issues).apply_change(
            self.change, issues
        )
        body = description.to_markdown(rewrite.repository)
        for precondition in self.preconditions:
            precondition.check_holds()
        done = [replace(rewrite, body=body).run()]
        labelled = self.issue_labels.add_label_to_issues(
            [issue.number for issue in self.change.added_issues]
        )
        if labelled:
            named = ", ".join(f"#{issue}" for issue in labelled)
            done.append(f"labelled {named} {IssueLabel.PULL_REQUEST_OPENED}")
        unlabelled = self.issue_labels.remove_label_from_issues(
            self.change.dropped_issues
        )
        if unlabelled:
            named = ", ".join(f"#{issue}" for issue in unlabelled)
            done.append(f"took {IssueLabel.PULL_REQUEST_OPENED} off {named}")
        addressed = [issue.issue.number for issue in description.addressed_issues]
        remarked = self.remark and self.remark.remark_on(body, addressed)
        return [*done, remarked] if remarked else done


@dataclass(frozen=True)
class PullRequestComment(WorkflowStep):
    """
    A comment on a pull request of the owner's repository, open or closed, which the
    person asked for.
    """

    pull_requests: RewritablePullRequests
    """
    Reads the pull request, and writes the comment.
    """

    number: int
    """
    The pull request.
    """

    body: str
    """
    The comment.
    """

    def run(self) -> str:
        self.pull_requests.pull_request(self.number)
        url = self.pull_requests.add_comment(self.number, self.body)
        return f"commented on #{self.number}: {url}"


@dataclass(frozen=True)
class PullRequestReview(WorkflowStep):
    """
    A review, as comments without a verdict, of a pull request of the owner's
    repository, which the person asked for: its text, and comments on lines of its diff.
    """

    reviewer: Reviewer
    """
    Submits the review.
    """

    number: int
    """
    The pull request.
    """

    body: str
    """
    The review's text.
    """

    line_comments: Sequence[ReviewLineComment] = ()
    """
    The comments on lines of the pull request's diff, each opening a review thread.
    """

    def run(self) -> str:
        """
        :raises UncommentableLineError: If a line comment is on a line the diff does
            not show; nothing is submitted then.
        """
        if self.line_comments:
            diff = PullRequestDiff(self.reviewer.changed_files(self.number))
            for comment in self.line_comments:
                diff.check_commentable(comment)
        url = self.reviewer.submit_review(self.number, self.body, self.line_comments)
        threads = (
            f" with {CountedThing.LINE_COMMENT.quantify(len(self.line_comments))}"
            if self.line_comments
            else ""
        )
        return f"reviewed #{self.number}{threads}: {url}"


# %% bringing a branch up to date


@dataclass(frozen=True)
class BranchSync(WorkflowStep):
    """
    The checked-out branch brought up to date with GitHub's copy: fast-forwarded, or
    moved to the copy GitHub rebased when every local commit had been pushed.

    :raises BranchDeletedFromGitHubError: If GitHub had the branch and no longer has it.
    :raises GitCommandFailed: If GitHub cannot be reached, or the fetch fails although
        GitHub has the branch.
    :raises UnpushedCommitsError: If each has commits the other lacks, local ones never
        pushed.
    :raises GitHubCopyRewrittenError: If so, and GitHub's copy was rewritten besides.
    """

    policy: WritePolicy
    """
    The checkout and the remote synced with.
    """

    pull_requests: PullRequestsFromForks
    """
    The owner's repository, whose pull requests from a branch show it was on GitHub.
    """

    def run(self) -> str:
        tree = self.policy.checkout.working_tree
        checked_out = tree.checked_out_branch()
        if checked_out is None:
            raise DetachedHeadError()
        name = checked_out.name
        branch = self.policy.remote.branch(name)
        last_seen = branch.tracking_branch.commit_or_none()
        fetched = branch.fetch()
        if not fetched.succeeded and branch.exists():
            fetched.raise_if_failed()
        if (
            not fetched.succeeded
            and last_seen is not None
            and self.was_on_github(branch)
        ):
            raise BranchDeletedFromGitHubError(name)
        if not fetched.succeeded:
            return f"{name} is not on GitHub yet"
        tracking = branch.tracking_branch
        on_github = tracking.commit()
        local = tree.head()
        if local == on_github:
            return f"{name} is up to date"
        if local.is_contained_in(on_github):
            tree.fast_forward(on_github).raise_if_failed()
            return f"{name} fast-forwarded to GitHub's"
        if on_github.is_contained_in(local):
            return f"{name} is ahead of GitHub's: push it"
        diverged = DivergedBranch.from_tracking(local, tracking, last_seen)
        if diverged.was_pushed():
            tree.reset_kept(on_github)
            return f"{name} moved to the branch GitHub rebased"
        if diverged.rewritten_on_github():
            raise GitHubCopyRewrittenError(name)
        raise UnpushedCommitsError(name)

    def was_on_github(self, branch: RemoteBranch) -> bool:
        """
        :param branch: A branch GitHub does not have, whose remote-tracking branch the
            checkout has.
        :return: Whether GitHub had it: a fetch or a push wrote its remote-tracking
            branch, or a pull request was opened from it.
        """
        if branch.tracking_branch.was_fetched_or_pushed():
            return True
        owner = self.policy.remote.repository.owner
        return bool(self.pull_requests.fork_branch_pull_requests(owner, branch.name))


@dataclass(frozen=True)
class CloneSync(WorkflowStep):
    """
    The branch checked out in a clone of another repository fast-forwarded to the
    remote's branch it tracks; nothing is ever merged, moved back or pushed.

    :raises NotACheckoutError: If the directory is in no git checkout.
    :raises UnfollowableCloneError: If it holds changes, its branch tracks none on a
        remote, or each has commits the other lacks.
    :raises GitCommandFailed: If the remote cannot be reached.
    """

    clone: Path
    """
    A directory inside the clone.
    """

    def run(self) -> str:
        checkout = ProjectCheckout.from_directory(self.clone)
        tree = checkout.working_tree
        branch = tree.checked_out_branch()
        if branch is None:
            raise UnfollowableCloneError(checkout.root, "no branch is checked out")
        if tree.has_uncommitted_changes():
            raise UnfollowableCloneError(checkout.root, "it holds uncommitted changes")
        tracked = RemoteBranch.from_tracking_settings(branch)
        if tracked is None:
            raise UnfollowableCloneError(
                checkout.root, f"{branch.name} tracks no branch of a remote"
            )
        tracked.fetch().raise_if_failed()
        latest = tracked.tracking_branch.commit()
        head = tree.head()
        described = f"{branch.name} in {checkout.root}"
        if latest.is_contained_in(head):
            return f"{described} has everything {tracked.remote.name} has"
        if not head.is_contained_in(latest):
            raise UnfollowableCloneError(
                checkout.root,
                f"{branch.name} has commits {tracked.remote.name}'s lacks, and lacks "
                f"some of its",
            )
        behind = CountedThing.COMMIT.quantify(latest.commits_ahead(head))
        tree.fast_forward(latest).raise_if_failed()
        return f"{described} fast-forwarded by {behind} to {tracked.remote.name}'s"


# %% taking in the default branch


@dataclass(frozen=True)
class WorkBranchMerge:
    """
    A branch as GitHub has it merged into the checked-out work branch, committed as the
    person, never forced; a conflicting merge is left in progress, its files named, for
    :class:`MergeCompletion` or :class:`MergeAbort` to end.
    """

    policy: WritePolicy
    """
    The checkout and its work branch.
    """

    def merge(self, merged: RemoteBranch, described: str) -> str:
        """
        :param merged: The branch to merge.
        :param described: How the report names it.
        :return: What was merged, or that nothing had to be.
        :raises DefaultBranchWriteError: If the default branch is checked out.
        :raises MergeInProgressError: If a merge is in progress already.
        :raises MergeConflictError: If the merge conflicts.
        """
        branch = self.policy.work_branch()
        checkout = self.policy.checkout
        self.policy.refuse_while_merging(branch)
        merged.fetch().raise_if_failed()
        fetched = merged.tracking_branch
        if fetched.is_contained_in(checkout.working_tree.head()):
            return f"{branch} has {described}'s commits already"
        result = checkout.merge.start(
            fetched, self.policy.commit_message(f"Merge {described} into {branch}")
        )
        if not result.succeeded:
            conflicted = checkout.merge.conflicted_files()
            if not conflicted:
                result.raise_if_failed()
            raise MergeConflictError(branch, described, tuple(conflicted))
        push = RunnableCommand.PUSH.usage()
        return f"merged {described} into {branch}; push it with `{push}`"


@dataclass(frozen=True)
class MergeCompletion(WorkflowStep):
    """
    The merge in progress on the work branch committed as the person, once the files it
    left conflicting hold their resolved content; a resolved file no longer there is
    committed as removed.

    :raises DefaultBranchWriteError: If the default branch is checked out.
    :raises NoMergeInProgressError: If no merge is in progress.
    :raises ConflictMarkersLeftError: If a resolved file still marks a conflict.
    :raises UnresolvedConflictError: If a file the merge left conflicting is not among
        the resolved ones.
    """

    policy: WritePolicy
    """
    The checkout, its work branch and who commits.
    """

    resolved: Sequence[Path]
    """
    The files resolved, as they are in the working tree.
    """

    def run(self) -> str:
        branch = self.policy.branch_being_merged()
        checkout = self.policy.checkout
        marked = [
            str(path)
            for path in self.resolved
            if (checkout.root / path).is_file()
            and ConflictMarker.marks_conflict(
                (checkout.root / path).read_bytes().decode(errors="replace")
            )
        ]
        if marked:
            raise ConflictMarkersLeftError(tuple(marked))
        checkout.working_tree.stage(self.resolved)
        unresolved = checkout.merge.conflicted_files()
        if unresolved:
            raise UnresolvedConflictError(tuple(unresolved))
        message = self.policy.commit_message(checkout.merge.message())
        commit = checkout.working_tree.commit_staged(message)
        push = RunnableCommand.PUSH.usage()
        return (
            f"committed the merge {commit.hash.abbreviated} on {branch}; push it with "
            f"`{push}`"
        )


@dataclass(frozen=True)
class MergeAbort(WorkflowStep):
    """
    The merge in progress on the work branch undone, its commit and files as before.

    :raises DefaultBranchWriteError: If the default branch is checked out.
    :raises NoMergeInProgressError: If no merge is in progress.
    """

    policy: WritePolicy
    """
    The checkout and its work branch.
    """

    def run(self) -> str:
        branch = self.policy.branch_being_merged()
        self.policy.checkout.merge.abort()
        return f"undid the merge on {branch}; it is as it was before"


@dataclass(frozen=True)
class BaseMerge(WorkflowStep):
    """
    GitHub's default branch merged into the checked-out work branch: one whose pull
    request targets the default branch, the bottom of a stack included. A pull request
    stacked on a merged or closed one is first moved off it, as ``stack prune`` does.

    :raises DefaultBranchWriteError: If the default branch is checked out.
    :raises StackedBranchMergeError: If the branch's pull request sits higher in a
        stack, on an open pull request.
    :raises MergeConflictError: If the merge conflicts.
    """

    policy: WritePolicy
    """
    The checkout, its work branch and the default branch.
    """

    branches: BranchStacks
    """
    Finds the pull requests opened from the work branch, and whether one is in a stack.
    """

    placement: StackPlacement
    """
    Takes merged and closed pull requests out of the stacks.
    """

    descriptions: RetargetedDescriptions
    """
    Brings the description of each pull request moved along.
    """

    def run(self) -> str:
        branch = self.policy.work_branch()
        default_branch = self.policy.default_branch
        owner = self.policy.remote.repository.owner
        moves: list[StackMove] = []
        for pull_request in self.branches.fork_branch_pull_requests(owner, branch):
            above = pull_request.base != default_branch
            if pull_request.state is not PullRequestState.OPEN or not above:
                continue
            stack = self.branches.containing_stack(pull_request.number)
            if stack is None:
                beside = self.branches.open_fork_branch_pull_requests(
                    owner, pull_request.base
                )
                if beside:
                    raise StackedBranchMergeError(branch, pull_request.number)
                continue
            position = stack.numbers.index(pull_request.number)
            below = stack.pull_requests[position - 1] if position else None
            if below is not None and below.state is not PullRequestState.OPEN:
                moves = moves or self.placement.prune()
            if StackMove(number=pull_request.number, base=default_branch) not in moves:
                raise StackedBranchMergeError(branch, pull_request.number)
        default = self.policy.remote.branch(default_branch)
        merged = WorkBranchMerge(self.policy).merge(default, default.name)
        return "; ".join([*self.descriptions.follow_moves(moves), merged])


@dataclass(frozen=True)
class DivergedBranch:
    """
    A branch and GitHub's copy of it, each with commits the other lacks.
    """

    local: Commit
    """
    Where the branch is.
    """

    on_github: Commit
    """
    Where GitHub's copy is, fetched.
    """

    seen: list[Commit]
    """
    Every commit the branch's remote-tracking branch was at, as far as the checkout
    recorded.
    """

    @classmethod
    def from_tracking(
        cls,
        local: Commit,
        tracking: RemoteTrackingBranch,
        last_seen: Commit | None,
    ) -> DivergedBranch:
        """
        :param local: Where the branch is.
        :param tracking: Its remote-tracking branch, just fetched.
        :param last_seen: Where that was before the fetch, ``None`` where it was not.
        :return: The branch and GitHub's copy, with every commit the remote-tracking
            branch was at.
        """
        seen = [
            *([] if last_seen is None else [last_seen]),
            *tracking.recorded_commits(),
        ]
        return cls(local, tracking.commit(), seen)

    def was_pushed(self) -> bool:
        """
        :return: Whether every commit of the branch was on GitHub once, so its copy
            there replaced them, as a rebase on GitHub does.
        """
        return any(self.local.is_contained_in(commit) for commit in self.seen)

    def rewritten_on_github(self) -> bool:
        """
        :return: Whether GitHub's copy lacks a commit the branch took from it, as after
            a rebase, so merging it would bring in rewritten commits beside the old
            ones.
        """
        return any(
            commit.is_contained_in(self.local)
            and not commit.is_contained_in(self.on_github)
            for commit in self.seen
        )


@dataclass(frozen=True)
class GitHubCopyMerge(WorkflowStep):
    """
    GitHub's copy of the checked-out work branch merged into it, bringing the two
    together when someone else added commits to it on GitHub.

    :raises DefaultBranchWriteError: If the default branch is checked out.
    :raises BranchNotPushedError: If GitHub does not have the branch.
    :raises GitHubCopyRewrittenError: If GitHub's copy lacks a commit the branch took
        from it, as after a rebase; nothing is merged then.
    :raises MergeConflictError: If the merge conflicts.
    """

    policy: WritePolicy
    """
    The checkout, its work branch and the owner's remote.
    """

    def run(self) -> str:
        branch = self.policy.work_branch()
        remote_branch = self.policy.remote.branch(branch)
        tracking = remote_branch.tracking_branch
        last_seen = tracking.commit_or_none()
        fetched = remote_branch.fetch()
        if not fetched.succeeded and remote_branch.exists():
            fetched.raise_if_failed()
        if not fetched.succeeded:
            raise BranchNotPushedError(branch)
        local = self.policy.checkout.working_tree.head()
        diverged = DivergedBranch.from_tracking(local, tracking, last_seen)
        if diverged.rewritten_on_github():
            raise GitHubCopyRewrittenError(branch)
        return WorkBranchMerge(self.policy).merge(
            remote_branch, f"GitHub's copy of {branch}"
        )


@dataclass(frozen=True)
class OpenPullRequestBranch:
    """
    The branch of an open pull request on the owner's repository, which work builds on
    or a finding's test runs on.
    """

    pull_requests: PullRequestReader
    """
    Reads the pull request.
    """

    repository: Repository
    """
    The owner's repository, which the branch has to be on.
    """

    def branch(self, number: int) -> BranchName:
        """
        :param number: The pull request.
        :return: Its branch.
        :raises UnbuildablePullRequestError: If it is not open, or its branch is on
            another repository.
        """
        pull_request = self.pull_requests.pull_request(number)
        if pull_request.state is not PullRequestState.OPEN:
            raise UnbuildablePullRequestError(number, f"it is {pull_request.state}")
        if pull_request.head.repository != self.repository.full_name:
            raise UnbuildablePullRequestError(
                number,
                f"its branch is on {pull_request.head.repository or 'no repository'}, "
                f"not on {self.repository.full_name}",
            )
        return pull_request.head.branch


@dataclass(frozen=True)
class PullRequestMerge(WorkflowStep):
    """
    The branch of another open pull request on the owner's repository merged into the
    checked-out work branch, so the work builds on it before it reaches the default
    branch.

    :raises DefaultBranchWriteError: If the default branch is checked out.
    :raises UnbuildablePullRequestError: If the pull request is not open, or its branch
        is on another repository.
    :raises MergeConflictError: If the merge conflicts.
    """

    policy: WritePolicy
    """
    The checkout, its work branch and the owner's remote.
    """

    pull_requests: PullRequestReader
    """
    Reads the pull request.
    """

    number: int
    """
    The pull request to build on.
    """

    def run(self) -> str:
        self.policy.work_branch()
        branch = OpenPullRequestBranch(
            self.pull_requests, self.policy.remote.repository
        ).branch(self.number)
        merged = self.policy.remote.branch(branch)
        described = f"#{self.number}'s branch {branch}"
        return WorkBranchMerge(self.policy).merge(merged, described)


# %% stacks and notes


@dataclass(frozen=True)
class StackPlacing(WorkflowStep):
    """
    One pull request put on top of another, in a native stack while nothing else open is
    stacked there.
    """

    placement: StackPlacement
    """
    Places it.
    """

    below: int
    """
    The pull request to build on.
    """

    above: int
    """
    The pull request to put on top.
    """

    descriptions: RetargetedDescriptions
    """
    Brings the description of the pull request put on top along.
    """

    def run(self) -> str:
        stack = self.placement.place(self.below, self.above)
        note = self.descriptions.follow_base(self.above)
        if stack is None or self.below not in stack.numbers:
            return (
                f"#{self.above} targets #{self.below}'s branch, beside what is stacked "
                f"on it already; {note}"
            )
        layers = " <- ".join(
            f"#{pull_request.number} ({pull_request.branch})"
            for pull_request in stack.pull_requests
        )
        return f"stack {stack.number} on {stack.base}: {layers}; {note}"


@dataclass(frozen=True)
class StackRemoval(WorkflowStep):
    """
    One pull request taken out of its stack and pointed at the default branch, what is
    stacked on it staying on it.
    """

    placement: StackPlacement
    """
    Takes it off.
    """

    default_branch: BranchName
    """
    The branch it targets instead.
    """

    number: int
    """
    The pull request.
    """

    descriptions: RetargetedDescriptions
    """
    Brings the description of the pull request along.
    """

    def run(self) -> str:
        stack = self.placement.take_off(self.number, self.default_branch)
        moved = f"#{self.number} targets {self.default_branch}"
        if stack is not None:
            moved += f", in stack {stack.number} with what stays on it"
        return f"{moved}; {self.descriptions.follow_base(self.number)}"


@dataclass(frozen=True)
class StackPruning(WorkflowStep):
    """
    Merged and closed pull requests taken out of the stacks, what sat on each pointed at
    the branch below it.
    """

    placement: StackPlacement
    """
    Takes them out.
    """

    descriptions: RetargetedDescriptions
    """
    Brings the description of each pull request moved along.
    """

    def run(self) -> str:
        moves = self.placement.prune()
        if not moves:
            return "no open pull request builds on a merged or closed one of a stack"
        return "; ".join(self.descriptions.follow_moves(moves))


@dataclass(frozen=True)
class NotesSaving(WorkflowStep):
    """
    The notes block saved to the notes branch.
    """

    save: NotesSave
    """
    The save.
    """

    def run(self) -> str:
        saved = self.save.run()
        if not saved:
            return (
                f"nothing changed since the last save to {self.save.notes.branch.name}"
            )
        line = f"saved {', '.join(map(str, saved))} to {self.save.notes.branch.name}"
        progress = self.save.progress_branch
        checked_out = self.save.checkout.working_tree.checked_out_branch()
        if progress is None or (
            checked_out is not None and checked_out.name == progress
        ):
            return line
        elsewhere = (
            "a detached HEAD"
            if checked_out is None
            else f"the checked-out {checked_out.name}'s"
        )
        return (
            f"{line}; the progress is {progress}'s, loaded at session start, not "
            f"{elsewhere}"
        )


# %% other repositories


@dataclass(frozen=True)
class RepositoryCloning(WorkflowStep):
    """
    A clone of a repository, the owner's or anyone else's, carrying the workflow's push
    hook, so a session's push from it meets the same rules as from its own checkout:

    nothing is pushed to somebody else's repository, which is cloned only to be read.
    """

    repository: Repository
    """
    The repository to clone.
    """

    directory: Path
    """
    The directory the clone is made in, under the repository's name.
    """

    settings: WorkflowSettings
    """
    Whose repositories a clone may push to.
    """

    hosting_root: str = GitHubAddress.WEB
    """
    Where repositories are kept as ``<root>/owner/name.git``.
    """

    @property
    def addresses(self) -> tuple[str, ...]:
        """
        Where the repository can be cloned from, the preferred address first: GitHub
        over SSH before HTTPS.
        """
        if self.hosting_root == GitHubAddress.WEB:
            return self.repository.clone_addresses
        return (self.repository.rooted_clone_url(self.hosting_root),)

    def run(self) -> str:
        """
        Unlike :meth:`WorkflowStep.run`, writes nothing when the repository was cloned
        there before: that clone is reused as it is.
        """
        destination = self.directory / self.repository.name
        if destination.exists():
            return (
                f"{self.repository} is already cloned into {destination}; fetch there "
                f"for what changed since"
            )
        address = GitCommandRunner(Path.cwd()).first_reachable(self.addresses)
        GitCommandRunner.clone(address, destination)
        checkout = ProjectCheckout(GitCommandRunner(destination))
        refused = PushHook(checkout, Path(sys.executable)).install()
        cloned = [f"cloned {self.repository} into {destination} from {address}"]
        if not self.settings.owns(self.repository):
            cloned.append(
                f"it is {self.repository.owner}'s, so it is only read: nothing is "
                f"pushed from it"
            )
        return "; ".join([*cloned, *(line.text for line in refused)])
