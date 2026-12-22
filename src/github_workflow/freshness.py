"""
Branches kept up to date without anyone asking, at session start and before ``push``,
``draft`` and ``describe``: a fork's default branch with its upstream's, and the
checked-out work branch with the branch its pull request targets; never rebased or
forced.
"""

from __future__ import annotations

from dataclasses import dataclass

from domain_model.git.revisions import BranchName, Commit, LocalBranch, Revision
from domain_model.github.repository_client import ForkedRepository
from domain_model.github.rest_models import RestPullRequest
from domain_model.github.vocabulary import PullRequestState

from github_workflow.command_line import (
    ArgumentName,
    CommandOption,
    RunnableCommand,
)
from github_workflow.policy import WritePolicy
from github_workflow.report_lines import CountedThing, ReportLine, Speaker, Tone
from github_workflow.report_section import ReportSection
from github_workflow.upstream import ForkMainSync
from github_workflow.work import BranchSetting, WorkBranchMerge
from github_workflow.workflow_step import WorkflowStep

# %% bringing branches up to date


@dataclass(frozen=True)
class BranchFreshening:
    """
    The fork's default branch fast-forwarded to its upstream's, and the checked-out work
    branch merged with the branch its open pull request targets, or the default branch,
    when that cannot conflict and loses nothing; what cannot be brought up to date this
    way is said instead, for the session to settle with ``sync``.
    """

    policy: WritePolicy
    """
    The checkout, its work branch, the owner's remote and the default branch.
    """

    fork: ForkedRepository
    """
    Reads which repository the fork was forked from, if any, and finds the work branch's
    pull request.
    """

    def lines(self) -> list[ReportLine]:
        """
        :return: What was brought up to date, and what could not be.
        """
        return [*self.fork_lines(), *self.work_branch_lines()]

    def fork_lines(self) -> list[ReportLine]:
        """
        :return: The fork's default branch fast-forwarded, or why it was not; nothing
            on a repository that is no fork, or a fork up to date.
        """
        upstream = self.fork.upstream()
        if upstream is None:
            return []
        sync = ForkMainSync(self.policy, self.fork)
        tips = sync.tips(upstream)
        if tips.behind == 0:
            return []
        if tips.ahead:
            return [
                ReportLine(
                    f"{self.policy.default_branch} is "
                    f"{CountedThing.COMMIT.quantify(tips.behind)} behind "
                    f"{upstream}'s but has {tips.ahead} of its own, so it is not "
                    f"fast-forwarded; ask the person what to do with them",
                    Tone.ACTION,
                )
            ]
        return [ReportLine(f"{sync.fast_forward(upstream, tips)}", Tone.NEWS)]

    def work_branch_lines(self) -> list[ReportLine]:
        """
        :return: The work branch merged with its base, or why it was not; nothing when
            no work branch is checked out, a merge is in progress already, or it is up
            to date.
        """
        checkout = self.policy.checkout
        tree = checkout.working_tree
        checked_out = tree.checked_out_branch()
        if checked_out is None or checked_out.name == self.policy.default_branch:
            return []
        if checkout.merge.in_progress():
            return []
        branch = checked_out.name
        base = self.base_branch(branch)
        sync = (
            RunnableCommand.SYNC.usage(CommandOption.BASE)
            if base == self.policy.default_branch
            else RunnableCommand.SYNC.usage(
                CommandOption.ON,
                values={CommandOption.ON: "<the number of the pull request below>"},
            )
        )
        merged = self.policy.remote.branch(base)
        merged.fetch().raise_if_failed()
        fetched = merged.tracking_branch
        head = tree.head()
        if fetched.is_contained_in(head):
            return []
        finished = self.finished_pull_request(branch, head, fetched)
        if finished is not None:
            start = RunnableCommand.BRANCH_START.usage(ArgumentName.NAME)
            discard = RunnableCommand.BRANCH_DISCARD.usage()
            return [
                ReportLine(
                    f"{branch}'s pull request {finished.markdown_link} is merged and "
                    f"the branch holds nothing else, so it is left as it is: start "
                    f"another with `{start}`, or mark this one for deletion with "
                    f"`{discard}`",
                    Tone.NEWS,
                )
            ]
        behind = CountedThing.COMMIT.quantify(fetched.commits_ahead(head))
        stale = f"{branch} is {behind} behind {base}"
        if tree.has_uncommitted_changes():
            return [
                ReportLine(
                    f"{stale}, not merged since the working tree holds "
                    f"changes; commit them, then run `{sync}`",
                    Tone.ACTION,
                )
            ]
        if head.conflicts_when_merged(fetched):
            finish = RunnableCommand.SYNC.usage(CommandOption.CONTINUE)
            return [
                ReportLine(
                    f"{stale}, and merging it conflicts; run `{sync}`, "
                    f"resolve the files it names and finish with `{finish}`",
                    Tone.ACTION,
                )
            ]
        done = WorkBranchMerge(self.policy).merge(merged, base)
        return [ReportLine(f"{stale}: {done}", Tone.NEWS)]

    def finished_pull_request(
        self, branch: BranchName, head: Commit, base: Revision
    ) -> RestPullRequest | None:
        """
        :param branch: The work branch.
        :param head: Its last commit.
        :param base: The branch it would be merged with, as fetched.
        :return: Its merged pull request, when none is open and it holds no commit but
            merges that *base* lacks; ``None`` otherwise.
        """
        owner = self.policy.remote.repository.owner
        pull_requests = self.fork.fork_branch_pull_requests(owner, branch)
        states = {pull_request.state for pull_request in pull_requests}
        merged = [each for each in pull_requests if each.merged]
        if PullRequestState.OPEN in states or not merged:
            return None
        return None if head.commits_ahead(base, merges=False) else merged[0]

    def base_branch(self, branch: BranchName) -> BranchName:
        """
        :param branch: The work branch.
        :return: The branch its open pull request targets; without one, the branch it
            was started from while GitHub still has that, or else the default branch.
        """
        owner = self.policy.remote.repository.owner
        targets = [
            pull_request.base
            for pull_request in self.fork.open_fork_branch_pull_requests(owner, branch)
        ]
        if targets:
            return targets[0]
        started_from = LocalBranch(self.policy.checkout.git, branch).read_setting(
            BranchSetting.STARTED_FROM
        )
        if started_from is None:
            return self.policy.default_branch
        start = self.policy.remote.branch(BranchName(started_from))
        return start.name if start.exists() else self.policy.default_branch


# %% before a command


@dataclass(frozen=True)
class FreshenedStep(WorkflowStep):
    """
    A step run once the branches are brought up to date, saying first what that did.
    """

    freshening: BranchFreshening
    """
    Brings the branches up to date.
    """

    step: WorkflowStep
    """
    The step asked for.
    """

    def run(self) -> str:
        done = [line.text for line in self.freshening.lines()]
        return "; ".join([*done, self.step.run()])


# %% at session start


@dataclass(frozen=True)
class FreshnessReport(ReportSection):
    """
    The branches brought up to date as a session starts, and what could not be.
    """

    freshening: BranchFreshening
    """
    Brings the branches up to date.
    """

    def lines(self) -> list[ReportLine]:
        return [
            ReportLine(Speaker.WORKFLOW.says(line.text), line.tone)
            for line in self.freshening.lines()
        ]
