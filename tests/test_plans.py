"""
Tests for :mod:`github_workflow.plans`: an idea's implementation plan filed apart from
the findings, and carried out by a draft without a proof.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from domain_model.github.issue_models import Issue
from domain_model.github.repository_client import RepositoryDiscussions
from domain_model.github.vocabulary import IssueState

from github_workflow.discussions import (
    DiscussionPosting,
    NumberedDiscussionComment,
    QueuedPost,
)
from github_workflow.exceptions import NotAPlanError
from github_workflow.findings import FindingStage
from github_workflow.labels import IdeaLabel
from github_workflow.plans import PlanFiling, PlansSummary, WorkablePlan
from github_workflow.why_it_matters import WhyItMattersSection

from .issues_in_memory import IssuesInMemory
from .scratch_github import ScratchGitHub

# %% helpers


@dataclass(frozen=True)
class PostsInMemory(DiscussionPosting):
    """
    Keeps every post queued.
    """

    queued: list[QueuedPost] = field(default_factory=list)
    """
    The posts, in order.
    """

    def queue(self, post: QueuedPost) -> None:
        self.queued.append(post)


@dataclass(frozen=True)
class DiscussionsTurnedOn(RepositoryDiscussions):
    """
    A repository with Discussions.
    """

    def discussions_enabled(self) -> bool:
        return True


def board_holding(*labels: str, state: IssueState = IssueState.OPEN) -> IssuesInMemory:
    """
    :param labels: The labels issue 4 carries.
    :param state: Whether it is open.
    :return: A board with that issue.
    """
    return IssuesInMemory({4: Issue(4, "Build it", labels, state, "How.")})


# %% filing


def test_a_plan_is_an_issue_of_its_own_linked_with_its_idea() -> None:
    board, posts = IssuesInMemory(), PostsInMemory(None)

    PlanFiling(
        board,
        DiscussionsTurnedOn(),
        posts,
        ScratchGitHub.owned,
        116,
        "Build it",
        "How.",
        WhyItMattersSection("It helps."),
    ).run()

    [(number, plan)] = board.open_issues.items()
    [comment] = posts.queued
    assert plan.labels == (IdeaLabel.PLAN,)
    assert ScratchGitHub.owned.discussion_url(116) in board.descriptions[number]
    assert (type(comment), comment.number) == (NumberedDiscussionComment, 116)
    assert ScratchGitHub.owned.issue_url(number) in comment.body


# %% working on one


def test_an_open_plan_is_worked_on_without_a_proof() -> None:
    WorkablePlan(board_holding(IdeaLabel.PLAN), 4).check_holds()


@pytest.mark.parametrize(
    "board",
    [
        board_holding(FindingStage.ACCEPTED),
        board_holding(IdeaLabel.PLAN, state=IssueState.CLOSED),
    ],
    ids=["a finding", "a closed plan"],
)
def test_what_is_no_open_plan_is_not_worked_on_as_one(board: IssuesInMemory) -> None:
    with pytest.raises(NotAPlanError):
        WorkablePlan(board, 4).check_holds()


# %% the section


def test_open_plans_are_listed_at_session_start() -> None:
    summary = PlansSummary(board_holding(IdeaLabel.PLAN), ScratchGitHub.owned)

    assert "Build it" in summary.lines()[-1].text
