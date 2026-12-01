"""
Tests for :mod:`github_workflow.cleanup`: only branches of closed pull requests and
discarded branches, still at the commit they were closed or discarded at, are ready for
deletion; they are deleted, or handed to the notes branch's workflow where deleting is
refused.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from http import HTTPStatus
from pathlib import Path

import pytest
from domain_model.git.commands import GitCommandRunner
from domain_model.git.remotes import RemoteName
from domain_model.git.revisions import BranchName, BranchTip, CommitHash
from domain_model.github.replayed_api import RecordedAnswer, ReplayedApi
from domain_model.github.rest_models import RestPullRequest
from domain_model.github.routes import RepositoryRoute
from domain_model.github.vocabulary import (
    PullRequestState,
    QueryParameter,
    RestJSONKey,
)
from domain_model.repository import Repository

import github_workflow
from github_workflow.cleanup import (
    BranchCleanup,
    BranchDiscard,
    BranchTips,
    CleanupReminder,
    DiscardedBranches,
    KeptBranches,
    UnusedCloneRemoval,
)
from github_workflow.command_line import RunnableCommand, WorkflowCommand
from github_workflow.environment import WorkflowVariable
from github_workflow.exceptions import (
    NothingToDiscardError,
    UndiscardableBranchError,
    UnpublishedCommitsDiscardError,
)
from github_workflow.locations import NotesFile, PluginDataDirectory
from github_workflow.notes.branch import NotesBranch
from github_workflow.policy import WritePolicy
from github_workflow.remotes import OwnedRemotes
from github_workflow.report_lines import CountedThing, Tone
from github_workflow.session import WorkflowSession
from github_workflow.settings import WorkflowSettings
from github_workflow.work import BranchStart, CommitWork, PushWork

from .pull_requests import pull_request
from .repositories_by_owner import RepositoriesByOwner
from .scratch_github import ScratchGitHub
from .test_commands import github, run  # noqa: F401
from .test_work import (
    EntriesInMemory,
    PullRequestsFromBranchesInMemory,
    RetiredInMemory,
    build_write_policy,
    write,
)

# %% helpers


def tip(branch: str, commit: str) -> BranchTip:
    """
    :param branch: A branch.
    :param commit: The commit it is at.
    :return: The branch at the commit.
    """
    return BranchTip(BranchName(branch), CommitHash(commit))


def list_protected_branches() -> frozenset[BranchName]:
    """:return: ``main`` and the notes branch."""
    return frozenset({BranchName("main"), BranchName("notes")})


def build_kept_branches(
    tips: dict[str, str], *pull_requests: RestPullRequest
) -> KeptBranches:
    """:param tips: Each branch and its commit.
    :param pull_requests: The repository's pull requests.
    :return: Them, with ``main`` and the notes branch protected."""
    return KeptBranches(
        [tip(branch, commit) for branch, commit in tips.items()],
        list(pull_requests),
        ScratchGitHub.owned.full_name,
        list_protected_branches(),
    )


# %% which branches are ready


def test_a_closed_pull_request_s_branch_is_ready() -> None:
    branches = build_kept_branches(
        {"done": "a1"}, pull_request(1, "done", "a1", PullRequestState.CLOSED)
    )

    assert branches.ready() == [tip("done", "a1")]


def test_a_branch_with_new_commits_since_closing_is_kept() -> None:
    branches = build_kept_branches(
        {"reused": "b2"}, pull_request(1, "reused", "b1", PullRequestState.CLOSED)
    )

    assert branches.ready() == []


def test_a_branch_with_an_open_pull_request_is_kept() -> None:
    branches = build_kept_branches(
        {"again": "c1"},
        pull_request(1, "again", "c1", PullRequestState.CLOSED),
        pull_request(2, "again", "c1", PullRequestState.OPEN),
    )

    assert branches.ready() == []


def test_the_base_of_an_open_pull_request_is_kept() -> None:
    """
    Deleting the branch of a closed, unmerged lower pull request would close the open
    one stacked on it, for good.
    """
    branches = build_kept_branches(
        {"lower": "h1", "upper": "h2"},
        pull_request(1, "lower", "h1", PullRequestState.CLOSED),
        pull_request(2, "upper", "h2", PullRequestState.OPEN, base="lower"),
    )

    assert branches.ready() == []


def test_a_branch_that_never_had_a_pull_request_is_kept() -> None:
    assert build_kept_branches({"work": "d1"}).ready() == []


def test_a_protected_branch_is_never_ready() -> None:
    branches = build_kept_branches(
        {"main": "e1", "notes": "e2"},
        pull_request(1, "main", "e1", PullRequestState.CLOSED),
        pull_request(2, "notes", "e2", PullRequestState.CLOSED),
    )

    assert branches.ready() == []


def test_a_pull_request_from_another_repository_says_nothing_about_this_one() -> None:
    branches = build_kept_branches(
        {"same-name": "f1"},
        pull_request(1, "same-name", "f1", PullRequestState.CLOSED, "someone/fork"),
    )

    assert branches.ready() == []


def test_a_discarded_branch_still_at_its_commit_is_ready() -> None:
    branches = KeptBranches(
        [tip("tried", "g1")],
        [],
        ScratchGitHub.owned.full_name,
        list_protected_branches(),
        DiscardedBranches((tip("tried", "g1"),)),
    )

    assert branches.ready() == [tip("tried", "g1")]


def test_a_discarded_branch_with_new_commits_is_kept() -> None:
    branches = KeptBranches(
        [tip("tried", "g2")],
        [],
        ScratchGitHub.owned.full_name,
        list_protected_branches(),
        DiscardedBranches((tip("tried", "g1"),)),
    )

    assert branches.ready() == []


def test_the_discarded_list_reads_back_what_it_wrote() -> None:
    discarded = DiscardedBranches((tip("one", "a1"), tip("two", "b2")))

    assert DiscardedBranches.from_text(discarded.to_text()) == discarded


def test_a_branch_listed_again_replaces_its_earlier_entry() -> None:
    discarded = DiscardedBranches((tip("one", "a1"), tip("two", "b2")))

    assert discarded.add_tip(tip("one", "c3")) == DiscardedBranches(
        (tip("two", "b2"), tip("one", "c3"))
    )


def test_the_reminder_names_how_many_and_the_command() -> None:
    branches = build_kept_branches(
        {"one": "a", "two": "b"},
        pull_request(1, "one", "a", PullRequestState.CLOSED),
        pull_request(2, "two", "b", PullRequestState.CLOSED),
    )

    [line] = CleanupReminder(branches).lines()

    assert f"{CountedThing.BRANCH.quantify(2)} ready for deletion" in line.text
    assert line.tone is Tone.ACTION


# %% deleting them


def build_cleanup(
    repositories: RepositoriesByOwner, url: str, settings: WorkflowSettings
) -> tuple[BranchCleanup, GitCommandRunner]:
    """
    :param repositories: Where to clone.
    :param url: The owner's repository.
    :param settings: The workflow's settings.
    :return: A cleanup of a pushed branch whose pull request is closed, and the clone.
    """
    checkout = repositories.clone(url, "cleaner")
    git = checkout.git
    remote = OwnedRemotes.read(git, settings).chosen
    branch = remote.branch(BranchName("closed-work"))
    git.run("push", "--quiet", remote.name, f"HEAD:{branch.reference}")
    commit = CommitHash(git.run("rev-parse", "HEAD"))
    branches = KeptBranches(
        [BranchTip(branch.name, commit)],
        [
            pull_request(
                1,
                branch.name,
                commit,
                PullRequestState.CLOSED,
                remote.repository.full_name,
            )
        ],
        remote.repository.full_name,
        frozenset({RepositoriesByOwner.default_branch, settings.notes_branch}),
    )
    notes = NotesBranch.from_settings(remote, settings)
    return BranchCleanup(remote, branches, notes, EntriesInMemory()), git


def test_a_ready_branch_is_deleted(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    cleanup, git = build_cleanup(repositories, owned_url, settings)

    cleanup.run()

    assert "closed-work" not in repositories.branches(owned_url)


def test_a_deleted_branch_is_entered_in_the_session_log(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    cleanup, _ = build_cleanup(repositories, owned_url, settings)

    cleanup.run()

    [entry] = cleanup.log.entries
    assert "`closed-work`" in entry


def test_a_branch_the_session_may_not_delete_is_listed_for_the_workflow(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    bare = Path(owned_url.removeprefix("file://"))
    GitCommandRunner(bare).run("config", "receive.denyDeletes", "true")
    cleanup, git = build_cleanup(repositories, owned_url, settings)

    cleanup.run()

    notes = cleanup.notes
    notes.fetch()
    listed = BranchTips.from_text(notes.read(NotesFile.READY_FOR_DELETION.value))
    assert listed == BranchTips(tuple(cleanup.kept.tips))
    assert settings.notes_branch in notes.read(NotesFile.DELETION_WORKFLOW.value)


# %% the deletion workflow


def listed_for_the_workflow(
    repositories: RepositoriesByOwner, url: str, settings: WorkflowSettings
) -> BranchCleanup:
    """
    :param repositories: Where to clone.
    :param url: The owner's repository, which refuses deletions from the session.
    :param settings: The workflow's settings.
    :return: The cleanup that listed ``closed-work`` for the deletion workflow.
    """
    bare = Path(url.removeprefix("file://"))
    GitCommandRunner(bare).run("config", "receive.denyDeletes", "true")
    cleanup, _ = build_cleanup(repositories, url, settings)
    cleanup.run()
    return cleanup


def run_deletion_workflow(
    repositories: RepositoriesByOwner, url: str, settings: WorkflowSettings
) -> None:
    """
    Run the deletion workflow's script as a push of the notes branch runs it: in a
    checkout of the notes branch, allowed to delete branches.

    :param repositories: Where to clone.
    :param url: The owner's repository.
    :param settings: The workflow's settings.
    """
    bare = Path(url.removeprefix("file://"))
    GitCommandRunner(bare).run("config", "receive.denyDeletes", "false")
    runner = repositories.clone(url, "actions-runner").git
    runner.run("checkout", "--quiet", settings.notes_branch)
    subprocess.run(
        [
            "bash",
            str(NotesFile.DELETION_SCRIPT.value),
            str(NotesFile.READY_FOR_DELETION.value),
            RepositoriesByOwner.default_branch,
            settings.notes_branch,
            str(NotesFile.COMMIT_SCRIPT.value),
        ],
        cwd=runner.working_directory,
        check=True,
    )


def test_the_workflow_deletes_a_listed_branch_still_at_its_commit(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    listed_for_the_workflow(repositories, owned_url, settings)

    run_deletion_workflow(repositories, owned_url, settings)

    assert "closed-work" not in repositories.branches(owned_url)


def test_the_workflow_empties_the_list_it_handled(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    cleanup = listed_for_the_workflow(repositories, owned_url, settings)

    run_deletion_workflow(repositories, owned_url, settings)

    cleanup.notes.fetch()
    assert cleanup.notes.read(NotesFile.READY_FOR_DELETION.value) == ""


def test_the_workflow_keeps_a_listed_branch_that_moved_since(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    listed_for_the_workflow(repositories, owned_url, settings)
    reused = repositories.clone(owned_url, "reuser").git
    reused.run("commit", "--quiet", "--allow-empty", "--message", "New work")
    reused.run("push", "--quiet", "origin", "HEAD:refs/heads/closed-work")

    run_deletion_workflow(repositories, owned_url, settings)

    moved = f"{reused.run("rev-parse", 'HEAD')}\trefs/heads/closed-work"
    assert moved in repositories.branches(owned_url)


# %% discarding


def pushed_work(
    repositories: RepositoriesByOwner, url: str, settings: WorkflowSettings
) -> tuple[WritePolicy, NotesBranch]:
    """
    :param repositories: Where to clone.
    :param url: The owner's repository.
    :param settings: The workflow's settings.
    :return: The rules of a clone on a pushed branch ``tried``, and its notes branch.
    """
    policy = build_write_policy(repositories.clone(url, "thrower"), settings)
    BranchStart(policy, BranchName("tried")).run()
    CommitWork(policy, "Try", [write(policy.checkout, "tried.txt")]).run()
    PushWork(policy).run()
    return policy, NotesBranch.from_settings(policy.remote, settings)


def discard(
    policy: WritePolicy,
    notes: NotesBranch,
    opened: list[RestPullRequest] | None = None,
    retired: RetiredInMemory | None = None,
    name: str | None = None,
) -> BranchDiscard:
    """
    :param policy: The rules of a clone on a pushed branch.
    :param notes: Its notes branch.
    :param opened: The pull requests opened from its branches.
    :param retired: Records the pull requests closed.
    :param name: The branch to discard, the checked-out one when ``None``.
    :return: The discard.
    """
    return BranchDiscard(
        policy,
        notes,
        PullRequestsFromBranchesInMemory(opened or []),
        retired or RetiredInMemory(),
        name,
    )


def test_a_discarded_branch_s_open_pull_request_is_closed(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    policy, notes = pushed_work(repositories, owned_url, settings)
    retired = RetiredInMemory()
    opened = [
        pull_request(3, "tried"),
        pull_request(2, "tried", state=PullRequestState.CLOSED),
        pull_request(4, "elsewhere"),
    ]

    discard(policy, notes, opened, retired).run()

    assert [number for number, _ in retired.retired] == [3]


def test_a_discarded_branch_is_listed_with_its_commit(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    policy, notes = pushed_work(repositories, owned_url, settings)

    discard(policy, notes).run()

    listed = notes.read(NotesFile.DISCARDED_BRANCHES.value)
    assert DiscardedBranches.from_text(listed) == DiscardedBranches(
        (tip("tried", policy.checkout.git.run("rev-parse", "tried")),)
    )


def test_discarding_the_default_branch_is_refused(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    policy, notes = pushed_work(repositories, owned_url, settings)

    with pytest.raises(UndiscardableBranchError):
        discard(policy, notes, name=policy.default_branch).run()


def test_discarding_a_branch_neither_github_nor_the_checkout_has_is_refused(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    policy, notes = pushed_work(repositories, owned_url, settings)

    with pytest.raises(NothingToDiscardError):
        discard(policy, notes, name=BranchName("nowhere")).run()


def test_a_local_branch_without_commits_of_its_own_is_deleted(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    policy, notes = pushed_work(repositories, owned_url, settings)
    BranchStart(policy, BranchName("never-pushed")).run()

    discard(policy, notes).run()

    git = policy.checkout.git
    assert git.run("branch", "--list", "never-pushed") == ""
    assert git.run("branch", "--show-current") == policy.default_branch


def test_a_local_branch_with_commits_of_its_own_is_kept(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    policy, notes = pushed_work(repositories, owned_url, settings)
    BranchStart(policy, BranchName("never-pushed")).run()
    CommitWork(policy, "Keep", [write(policy.checkout, "kept.txt")]).run()

    with pytest.raises(UnpublishedCommitsDiscardError):
        discard(policy, notes).run()

    assert policy.checkout.git.run("branch", "--show-current") == "never-pushed"


# %% clones of somebody else's repositories


def clone_used(clone: Path, seconds_ago: float) -> None:
    """
    :param clone: A clone.
    :param seconds_ago: How long ago it was last made or fetched into.
    """
    used = time.time() - seconds_ago
    for path in [clone, *clone.rglob("*")]:
        os.utime(path, (used, used))


def foreign_clone(directory: Path, foreign_url: str) -> Path:
    """
    :param directory: The directory holding the clones as ``<owner>/<name>``.
    :param foreign_url: Somebody else's repository.
    :return: Its clone there.
    """
    clone = (
        directory
        / RepositoriesByOwner.foreign_owner
        / RepositoriesByOwner.repository_name
    )
    GitCommandRunner.clone(foreign_url, clone)
    return clone


def test_a_branch_github_protects_is_never_deleted(
    github: ReplayedApi,  # noqa: F811
    repositories: RepositoriesByOwner,
    owned_url: str,
    settings: WorkflowSettings,
) -> None:
    route = RepositoryRoute(
        Repository(settings.owner, RepositoriesByOwner.repository_name)
    )
    protected = route.listing(route.branches, {QueryParameter.PROTECTED: "true"})
    github.answers[("GET", f"/{protected}")] = RecordedAnswer(
        HTTPStatus.OK, json.dumps([{RestJSONKey.NAME: "develop"}])
    )
    checkout = repositories.clone(owned_url, "session")

    kept = WorkflowSession(checkout.root, settings).kept_branches

    assert BranchName("develop") in kept.protected


def test_a_clone_no_session_used_for_a_month_is_removed(
    github: ReplayedApi,  # noqa: F811
    repositories: RepositoriesByOwner,
    owned_url: str,
    foreign_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tmp_path / "plugin-data"
    monkeypatch.setenv(WorkflowVariable.PLUGIN_DATA, str(data))
    checkout = repositories.clone(owned_url, "session")
    clone = foreign_clone(data / PluginDataDirectory.CLONES, foreign_url)
    clone_used(clone, 30 * 24 * 60 * 60)

    run(github_workflow.__name__, checkout, WorkflowCommand.CLEANUP)

    assert not clone.exists()


def test_a_clone_used_within_the_week_is_kept(foreign_url: str, tmp_path: Path) -> None:
    removal = UnusedCloneRemoval(tmp_path / "clones")
    clone = foreign_clone(removal.clones, foreign_url)
    clone_used(clone, removal.unused_for.total_seconds() / 2)

    removal.run()

    assert clone.exists()


def test_a_fetch_into_an_old_clone_counts_as_using_it(
    foreign_url: str, tmp_path: Path
) -> None:
    removal = UnusedCloneRemoval(tmp_path / "clones")
    clone = foreign_clone(removal.clones, foreign_url)
    clone_used(clone, 2 * removal.unused_for.total_seconds())

    GitCommandRunner(clone).run("fetch", "--quiet", RemoteName.ORIGIN)

    removal.run()

    assert clone.exists()


def test_an_owner_s_directory_left_empty_is_removed(
    foreign_url: str, tmp_path: Path
) -> None:
    removal = UnusedCloneRemoval(tmp_path / "clones")
    clone = foreign_clone(removal.clones, foreign_url)
    clone_used(clone, 2 * removal.unused_for.total_seconds())

    removal.run()

    assert list(removal.clones.iterdir()) == []


def test_without_the_plugin_s_data_no_clone_is_looked_at(
    github: ReplayedApi,  # noqa: F811
    repositories: RepositoriesByOwner,
    owned_url: str,
    settings: WorkflowSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(WorkflowVariable.PLUGIN_DATA, raising=False)
    checkout = repositories.clone(owned_url, "session")
    arguments = RunnableCommand.parser().parse_args([WorkflowCommand.CLEANUP])

    step = WorkflowSession(checkout.root, settings).step(arguments)

    assert step.clones is None
