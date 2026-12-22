"""
Tests for :mod:`github_workflow.freshness`: a fork's default branch and the work branch
brought up to date without anyone asking, and what could not be.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from http import HTTPStatus

from domain_model.git.revisions import BranchName
from domain_model.github.replayed_api import RecordedAnswer, ReplayedApi
from domain_model.github.routes import RepositoryRoute
from domain_model.github.vocabulary import PullRequestState
from domain_model.repository import Repository

import github_workflow
from github_workflow.command_line import WorkflowCommand
from github_workflow.freshness import BranchFreshening, FreshenedStep
from github_workflow.policy import WritePolicy
from github_workflow.report_lines import Tone
from github_workflow.settings import WorkflowSettings
from github_workflow.work import BranchStart, BranchSwitch
from github_workflow.workflow_step import WorkflowStep

from .pull_requests import pull_request
from .repositories_by_owner import RepositoriesByOwner
from .test_commands import github, run  # noqa: F401
from .test_upstream import (
    ForkInMemory,
    default_branch_tips,
    give_fork_upstream,
)
from .test_work import work  # noqa: F401  (a fixture)

# %% helpers


def change_on_github(
    work: WritePolicy, repositories: RepositoriesByOwner, branch: str, name: str
) -> str:
    """
    Commit a file on a branch of the owner's repository from another clone.

    :param work: The rules of the session's clone.
    :param repositories: The scratch repositories.
    :param branch: The branch to change.
    :param name: The file written, which is also its text.
    :return: The commit pushed.
    """
    other = repositories.clone(work.remote.push_url, f"other-{name}").git
    other.run("switch", "--quiet", branch)
    (other.working_directory / name).write_text(f"{name} from elsewhere\n")
    other.run("add", name)
    other.run("commit", "--quiet", "--message", f"Write {name}")
    other.run("push", "--quiet", "origin", branch)
    return other.run("rev-parse", "HEAD")


def build_freshening(work: WritePolicy, base: str | None = None) -> BranchFreshening:
    """
    :param work: The rules of the session's clone.
    :param base: The branch the work branch's open pull request targets; ``None`` for
        a work branch without one.
    :return: Brings its branches up to date, the repository being no fork.
    """
    pulls = [] if base is None else [pull_request(1, "feature", base=base)]
    return BranchFreshening(work, ForkInMemory(pulls, forked_from=None))


@dataclass(frozen=True)
class Done(WorkflowStep):
    """
    A step that only says it ran.
    """

    def run(self) -> str:
        return "done"


# %% the work branch


def test_a_work_branch_behind_its_base_is_merged_with_it(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    changed = change_on_github(
        work, repositories, RepositoriesByOwner.default_branch, "b.txt"
    )

    [line] = build_freshening(work).lines()

    assert RepositoriesByOwner.is_ancestor(work.checkout.git, changed, "HEAD")
    assert line.tone is Tone.NEWS


def test_a_conflicting_merge_is_left_for_the_session(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    head = work.checkout.git.run("rev-parse", "HEAD")
    change_on_github(work, repositories, RepositoriesByOwner.default_branch, "a.txt")

    [line] = build_freshening(work).lines()

    assert work.checkout.git.run("rev-parse", "HEAD") == head
    assert line.tone is Tone.ACTION


def test_changes_in_the_working_tree_keep_the_merge_off(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    head = work.checkout.git.run("rev-parse", "HEAD")
    change_on_github(work, repositories, RepositoriesByOwner.default_branch, "b.txt")
    (work.checkout.root / "a.txt").write_text("changed, not committed\n")

    [line] = build_freshening(work).lines()

    assert work.checkout.git.run("rev-parse", "HEAD") == head
    assert line.tone is Tone.ACTION


def test_a_stacked_branch_is_merged_with_the_branch_below(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    git = work.checkout.git
    git.run("push", "--quiet", "origin", f"{RepositoriesByOwner.default_branch}:below")
    below = change_on_github(work, repositories, "below", "b.txt")
    elsewhere = change_on_github(
        work, repositories, RepositoriesByOwner.default_branch, "c.txt"
    )

    build_freshening(work, base="below").lines()

    assert RepositoriesByOwner.is_ancestor(git, below, "HEAD")
    assert not RepositoriesByOwner.is_ancestor(git, elsewhere, "HEAD")


def test_a_branch_started_from_another_without_a_pull_request_is_merged_with_it(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    git = work.checkout.git
    git.run("push", "--quiet", "origin", f"{RepositoriesByOwner.default_branch}:below")
    BranchStart(work, BranchName("above"), BranchName("below")).run()
    below = change_on_github(work, repositories, "below", "b.txt")
    elsewhere = change_on_github(
        work, repositories, RepositoriesByOwner.default_branch, "c.txt"
    )

    build_freshening(work).lines()

    assert RepositoriesByOwner.is_ancestor(git, below, "HEAD")
    assert not RepositoriesByOwner.is_ancestor(git, elsewhere, "HEAD")


def test_a_branch_started_from_one_gone_from_github_is_merged_with_the_default(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    git = work.checkout.git
    git.run("push", "--quiet", "origin", f"{RepositoriesByOwner.default_branch}:below")
    BranchStart(work, BranchName("above"), BranchName("below")).run()
    git.run("push", "--quiet", "origin", "--delete", "below")
    changed = change_on_github(
        work, repositories, RepositoriesByOwner.default_branch, "c.txt"
    )

    build_freshening(work).lines()

    assert RepositoriesByOwner.is_ancestor(git, changed, "HEAD")


def build_merged_freshening(work: WritePolicy) -> BranchFreshening:
    """
    :param work: The rules of the session's clone, whose work branch's pull request is
        merged.
    :return: Brings its branches up to date, the repository being no fork.
    """
    closed = pull_request(1, "feature", state=PullRequestState.CLOSED)
    merged = replace(closed, merged=True)
    return BranchFreshening(work, ForkInMemory([merged], forked_from=None))


def test_a_merged_branch_holding_no_work_is_left_as_it_is(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    git, default = work.checkout.git, RepositoriesByOwner.default_branch
    git.run("push", "--quiet", "origin", f"HEAD:{default}")
    change_on_github(work, repositories, default, "b.txt")
    before = git.run("rev-parse", "HEAD")

    [line] = build_merged_freshening(work).lines()

    assert git.run("rev-parse", "HEAD") == before
    assert line.tone is Tone.NEWS


def test_a_merged_branch_with_new_work_is_merged_with_the_default(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    changed = change_on_github(
        work, repositories, RepositoriesByOwner.default_branch, "b.txt"
    )

    build_merged_freshening(work).lines()

    assert RepositoriesByOwner.is_ancestor(work.checkout.git, changed, "HEAD")


def test_an_up_to_date_work_branch_says_nothing(work: WritePolicy) -> None:
    assert build_freshening(work).lines() == []


def test_the_default_branch_checked_out_is_left_alone(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    BranchSwitch(work, RepositoriesByOwner.default_branch).run()
    head = work.checkout.git.run("rev-parse", "HEAD")
    change_on_github(work, repositories, RepositoriesByOwner.default_branch, "b.txt")

    assert build_freshening(work).lines() == []
    assert work.checkout.git.run("rev-parse", "HEAD") == head


# %% the fork's default branch


def test_a_fork_s_main_behind_its_upstream_is_fast_forwarded(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=2, own=0)

    BranchFreshening(work, ForkInMemory()).fork_lines()

    fork, upstream = default_branch_tips(work, repositories)
    assert fork == upstream


def test_a_fork_s_main_with_commits_of_its_own_is_left_for_the_person(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=1, own=1)
    before = default_branch_tips(work, repositories)

    [line] = BranchFreshening(work, ForkInMemory()).fork_lines()

    assert default_branch_tips(work, repositories) == before
    assert line.tone is Tone.ACTION


# %% before a command


def test_a_command_says_what_was_brought_up_to_date_first(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    change_on_github(work, repositories, RepositoriesByOwner.default_branch, "b.txt")
    step = FreshenedStep(build_freshening(work), Done())

    done = step.run()

    assert done.endswith(f"; {Done().run()}")


def test_a_push_brings_the_work_branch_up_to_the_default_branch(
    github: ReplayedApi,  # noqa: F811
    repositories: RepositoriesByOwner,
    owned_url: str,
    settings: WorkflowSettings,
) -> None:
    route = RepositoryRoute(
        Repository(settings.owner, RepositoriesByOwner.repository_name)
    )
    github.answers[
        ("GET", f"/{route.pull_requests_for_head(settings.owner, 'work')}")
    ] = RecordedAnswer(HTTPStatus.OK, "[]")
    checkout = repositories.clone(owned_url, "session")
    git = checkout.git
    git.run("switch", "--quiet", "--create", "work")
    (checkout.root / "work.txt").write_text("work\n")
    git.run("add", "work.txt")
    git.run("commit", "--quiet", "--message", "Do the work")
    git.run("push", "--quiet", "--set-upstream", "origin", "work")
    other = repositories.clone(owned_url, "other").git
    (other.working_directory / "elsewhere.txt").write_text("elsewhere\n")
    other.run("add", "elsewhere.txt")
    other.run("commit", "--quiet", "--message", "Change the default branch")
    other.run("push", "--quiet", "origin", RepositoriesByOwner.default_branch)
    (checkout.root / "more.txt").write_text("more\n")
    git.run("add", "more.txt")
    git.run("commit", "--quiet", "--message", "Do more work")
    more_work = git.run("rev-parse", "HEAD")

    run(github_workflow.__name__, checkout, WorkflowCommand.PUSH)

    git.run("fetch", "--quiet", "origin")
    assert RepositoriesByOwner.is_ancestor(git, more_work, "origin/work")
    assert RepositoriesByOwner.is_ancestor(
        git, other.run("rev-parse", "HEAD"), "origin/work"
    )
