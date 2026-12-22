"""
Implementation plans of ideas: issues of their own, linked with the discussion the idea
was posted as, that are no findings and need no proof.
"""

from __future__ import annotations

from dataclasses import dataclass

from domain_model.github.repository_client import (
    IssueBoard,
    IssueTracker,
    RepositoryDiscussions,
)
from domain_model.github.vocabulary import IssueState
from domain_model.repository import Repository

from github_workflow.discussions import DiscussionPosting, NumberedDiscussionComment
from github_workflow.exceptions import DiscussionsDisabledError, NotAPlanError
from github_workflow.labels import IdeaLabel
from github_workflow.report_lines import ReportLine, Tone
from github_workflow.report_section import ReportGroup, ReportSection
from github_workflow.why_it_matters import WhyItMattersSection
from github_workflow.work import WorkPrecondition
from github_workflow.workflow_step import WorkflowStep

# %% filing a plan


@dataclass(frozen=True)
class PlanFiling(WorkflowStep):
    """
    The plan for building an idea filed as an issue labelled :attr:`IdeaLabel.PLAN`,
    naming the idea's discussion, on which a comment linking the issue is queued.
    """

    issues: IssueTracker
    """
    The repository's issues.
    """

    discussions: RepositoryDiscussions
    """
    Says whether the repository has Discussions turned on.
    """

    posting: DiscussionPosting
    """
    Queues the comment.
    """

    repository: Repository
    """
    The repository.
    """

    discussion: int
    """
    The number of the idea's discussion.
    """

    title: str
    """
    The plan's title.
    """

    body: str
    """
    How the idea is to be built.
    """

    why_it_matters: WhyItMattersSection
    """
    Why building it matters.
    """

    def run(self) -> str:
        """
        :raises DiscussionsDisabledError: If the repository has Discussions turned off.
        """
        if not self.discussions.discussions_enabled():
            raise DiscussionsDisabledError(self.repository)
        self.issues.create_missing_labels([IdeaLabel.PLAN])
        idea = self.repository.discussion_url(self.discussion)
        body = self.why_it_matters.place_into_issue_text(
            f"{self.body.rstrip()}\n\nPlans the idea {idea}."
        )
        number = self.issues.open_issue(self.title, body, [IdeaLabel.PLAN])
        page = self.repository.issue_url(number)
        self.posting.queue(
            NumberedDiscussionComment(
                self.discussion, f"Its implementation plan is {page}."
            )
        )
        return (
            f"filed plan {self.repository.issue_link(number)}, linked with the idea "
            f"{idea}"
        )


# %% working on a plan


@dataclass(frozen=True)
class WorkablePlan(WorkPrecondition):
    """
    A plan a pull request may carry out: an open issue labelled :attr:`IdeaLabel.PLAN`.
    """

    issues: IssueBoard
    """
    Reads the issue.
    """

    number: int
    """
    The issue.
    """

    def check_holds(self) -> None:
        """
        :raises NotAPlanError: If it is no open plan.
        """
        issue = self.issues.issue(self.number)
        if issue.state is not IssueState.OPEN or IdeaLabel.PLAN not in issue.labels:
            raise NotAPlanError(self.number)


# %% the section


@dataclass(frozen=True)
class PlansSummary(ReportSection):
    """
    The open plans, apart from the findings.
    """

    issues: IssueBoard
    """
    Lists the issues.
    """

    repository: Repository
    """
    The repository they are on.
    """

    def lines(self) -> list[ReportLine]:
        plans = self.issues.issues([IdeaLabel.PLAN], IssueState.OPEN)
        items = [
            ReportLine(
                f"{self.repository.issue_link(plan.number)} {plan.title}", Tone.NEWS
            )
            for plan in plans
        ]
        return ReportGroup("implementation plans of ideas", items).lines()
