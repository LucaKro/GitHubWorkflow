"""
Tests for :mod:`domain_model.github.stack_placement` and the ``stack on`` command:

putting a pull request on top of another in a native stack, and only in the owner's
repository.
"""

from __future__ import annotations

import subprocess
import sys

import pytest
from domain_model.git.remotes import RemoteName
from domain_model.github.exceptions import StackBaseNotOpenError
from domain_model.github.stack_models import Stack
from domain_model.github.stack_placement import StackMove, StackPlacement

import github_workflow
from github_workflow.command_line import (
    StackSubcommand,
    WorkflowCommand,
)
from github_workflow.exceptions import NoOwnedRemoteError
from github_workflow.report_lines import Speaker
from github_workflow.settings import WorkflowSettings
from github_workflow.work import RetargetedDescriptions, StackPruning

from .repositories_by_owner import RepositoriesByOwner
from .stacked_pull_requests import (
    DraftsInMemory,
    StackedPullRequestsInMemory,
    UnendedDescriptions,
)

# %% helpers


def placement(repository: StackedPullRequestsInMemory) -> StackPlacement:
    """:param repository: The pull requests and stacks in memory.
    :return: A placement working on them."""
    return StackPlacement(repository)


def existing_stack(repository: StackedPullRequestsInMemory, *numbers: int) -> Stack:
    """
    :param repository: The pull requests and stacks in memory.
    :param numbers: The stack's pull requests, bottom first.
    :return: The stack, added to *repository*.
    """
    stack = Stack(7, "main", True, repository.build_stack(numbers))
    repository.existing_stacks.append(stack)
    return stack


# %% retargeting


def test_a_pull_request_is_retargeted_at_the_branch_below() -> None:
    repository = StackedPullRequestsInMemory({1: "main", 2: "main"})

    placement(repository).place(1, 2)

    assert repository.bases[2] == repository.name_branch(1)


def test_a_pull_request_already_targeting_the_branch_below_is_left_alone() -> None:
    repository = StackedPullRequestsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)}
    )

    placement(repository).place(1, 2)

    assert not [write for write in repository.writes if write.startswith("set_base")]


# %% the stack


def test_two_pull_requests_in_no_stack_form_a_new_one() -> None:
    repository = StackedPullRequestsInMemory({1: "main", 2: "main"})

    stack = placement(repository).place(1, 2)

    assert stack.numbers == [1, 2]


def test_a_pull_request_goes_on_top_of_the_stack_whose_top_it_builds_on() -> None:
    repository = StackedPullRequestsInMemory({1: "main", 2: "main", 3: "main"})
    existing_stack(repository, 1, 2)

    stack = placement(repository).place(2, 3)

    assert stack.numbers == [1, 2, 3]


def test_placing_a_pull_request_where_it_already_is_writes_nothing() -> None:
    repository = StackedPullRequestsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)}
    )
    existing = existing_stack(repository, 1, 2)

    assert placement(repository).place(1, 2) == existing
    assert repository.writes == []


def test_a_stack_held_above_only_by_closed_pull_requests_is_made_again() -> None:
    """
    GitHub keeps closed pull requests in their stack, so the replacement of one takes
    its place in a stack made from the open ones.
    """
    repository = DraftsInMemory(
        {1: "main", 2: "main", 3: "main", 4: "main", 5: "main"},
        closed=frozenset({3, 4}),
    )
    existing = existing_stack(repository, 1, 2, 3, 4)

    stack = placement(repository).place(2, 5)

    assert stack.numbers == [1, 2, 5]
    assert f"unstack {existing.number}" in repository.writes


def test_a_pull_request_that_is_not_open_is_not_built_on() -> None:
    repository = DraftsInMemory({1: "main", 2: "main"}, closed=frozenset({1}))

    with pytest.raises(StackBaseNotOpenError):
        placement(repository).place(1, 2)

    assert repository.writes == []


def test_a_second_pull_request_on_the_same_one_stays_beside_the_stack() -> None:
    repository = StackedPullRequestsInMemory({1: "main", 2: "branch-1", 3: "main"})
    existing_stack(repository, 1, 2)

    stack = placement(repository).place(1, 3)

    assert (stack, repository.writes) == (
        None,
        [f"set_base 3 {repository.name_branch(1)}"],
    )


# %% taking a replaced pull request's place


def test_a_replacement_takes_the_place_in_the_stack() -> None:
    repository = DraftsInMemory(
        {1: "main", 2: "branch-1", 3: "branch-2", 4: "branch-3", 5: "branch-1"},
        closed=frozenset({4}),
    )
    existing = existing_stack(repository, 1, 2, 3, 4)

    placement(repository).put_in_place(2, 5)

    assert repository.writes == [
        f"unstack {existing.number}",
        f"set_base 3 {repository.name_branch(5)}",
        "create_stack [1, 5, 3]",
    ]


def test_a_replacement_onto_another_branch_leaves_the_stack_alone() -> None:
    repository = StackedPullRequestsInMemory({1: "main", 2: "branch-1", 3: "main"})
    existing_stack(repository, 1, 2)

    assert (placement(repository).put_in_place(2, 3), repository.writes) == (None, [])


# %% moving a stacked pull request onto another


def test_a_stacked_pull_request_leaves_its_stack_before_its_base_changes() -> None:
    """
    GitHub refuses to change the base of a pull request in a stack; what sits on the one
    moved moves with it.
    """
    repository = StackedPullRequestsInMemory(
        {96: "main", 58: "main", 60: StackedPullRequestsInMemory.name_branch(58)}
    )
    existing = existing_stack(repository, 58, 60)

    placement(repository).place(96, 58)

    assert repository.writes == [
        f"unstack {existing.number}",
        f"set_base 58 {StackedPullRequestsInMemory.name_branch(96)}",
        "create_stack [96, 58, 60]",
    ]


def test_the_pull_requests_below_one_moved_off_stay_stacked() -> None:
    repository = StackedPullRequestsInMemory(
        {
            96: "main",
            40: "main",
            50: StackedPullRequestsInMemory.name_branch(40),
            58: StackedPullRequestsInMemory.name_branch(50),
        }
    )
    existing = existing_stack(repository, 40, 50, 58)

    placement(repository).place(96, 58)

    assert repository.writes == [
        f"unstack {existing.number}",
        "create_stack [40, 50]",
        f"set_base 58 {StackedPullRequestsInMemory.name_branch(96)}",
        "create_stack [96, 58]",
    ]


# %% taking a pull request off its stack


def test_a_stacked_pull_request_taken_off_targets_the_default_branch() -> None:
    repository = StackedPullRequestsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)}
    )
    existing = existing_stack(repository, 1, 2)

    stack = placement(repository).take_off(2, "main")

    assert (stack, repository.writes) == (
        None,
        [f"unstack {existing.number}", "set_base 2 main"],
    )


def test_the_pull_requests_on_one_taken_off_stay_on_it() -> None:
    repository = StackedPullRequestsInMemory(
        {
            1: "main",
            2: StackedPullRequestsInMemory.name_branch(1),
            3: StackedPullRequestsInMemory.name_branch(2),
        }
    )
    existing = existing_stack(repository, 1, 2, 3)

    stack = placement(repository).take_off(2, "main")

    assert (stack.numbers, repository.writes) == (
        [2, 3],
        [f"unstack {existing.number}", "set_base 2 main", "create_stack [2, 3]"],
    )


def test_the_bottom_of_a_stack_taken_off_stays_as_it_is() -> None:
    repository = StackedPullRequestsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)}
    )
    existing = existing_stack(repository, 1, 2)

    assert (placement(repository).take_off(1, "main"), repository.writes) == (
        existing,
        [],
    )


# %% taking merged and closed pull requests out of stacks


def test_the_pull_request_above_a_merged_bottom_moves_onto_the_stack_s_base() -> None:
    repository = DraftsInMemory(
        {
            1: "main",
            2: StackedPullRequestsInMemory.name_branch(1),
            3: StackedPullRequestsInMemory.name_branch(2),
        },
        closed=frozenset({1}),
    )
    existing = existing_stack(repository, 1, 2, 3)

    moves = placement(repository).prune()

    assert (moves, repository.writes) == (
        [StackMove(number=2, base=existing.base)],
        [
            f"unstack {existing.number}",
            f"set_base 2 {existing.base}",
            "create_stack [2, 3]",
        ],
    )


def test_the_pull_request_above_a_merged_middle_moves_onto_the_one_below() -> None:
    repository = DraftsInMemory(
        {
            1: "main",
            2: StackedPullRequestsInMemory.name_branch(1),
            3: StackedPullRequestsInMemory.name_branch(2),
        },
        closed=frozenset({2}),
    )
    existing = existing_stack(repository, 1, 2, 3)
    below = StackedPullRequestsInMemory.name_branch(1)

    moves = placement(repository).prune()

    assert (moves, repository.writes) == (
        [StackMove(number=3, base=below)],
        [f"unstack {existing.number}", f"set_base 3 {below}", "create_stack [1, 3]"],
    )


def test_pruning_reports_each_pull_request_it_moved() -> None:
    repository = DraftsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)},
        closed=frozenset({1}),
    )
    existing = existing_stack(repository, 1, 2)

    descriptions = RetargetedDescriptions(repository, UnendedDescriptions())

    reported = StackPruning(placement(repository), descriptions).run()

    assert reported.startswith(StackMove(number=2, base=existing.base).described)


def test_a_pull_request_beside_a_stack_moves_off_a_merged_one_too() -> None:
    repository = DraftsInMemory(
        {1: "main", 2: "branch-1", 3: "branch-1"}, closed=frozenset({1})
    )
    existing = existing_stack(repository, 1, 2)

    moves = placement(repository).prune()

    assert moves == [
        StackMove(number=2, base=existing.base),
        StackMove(number=3, base=existing.base),
    ]


def test_a_stack_whose_closed_pull_requests_sit_only_on_top_is_left_alone() -> None:
    repository = DraftsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)},
        closed=frozenset({2}),
    )
    existing_stack(repository, 1, 2)

    assert (placement(repository).prune(), repository.writes) == ([], [])


# %% only the owner's repository


# %% moving a stack off a pull request whose work landed


def test_the_pull_request_above_a_done_one_moves_onto_the_default_branch() -> None:
    repository = StackedPullRequestsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1), 3: "branch-2"}
    )
    existing = existing_stack(repository, 1, 2, 3)

    moved = placement(repository).move_off(1, "main")

    assert (moved, repository.writes) == (
        2,
        [f"unstack {existing.number}", "set_base 2 main", "create_stack [2, 3]"],
    )


def test_a_single_pull_request_left_above_forms_no_stack() -> None:
    repository = StackedPullRequestsInMemory(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)}
    )
    existing = existing_stack(repository, 1, 2)

    moved = placement(repository).move_off(1, "main")

    assert (moved, repository.writes) == (
        2,
        [f"unstack {existing.number}", "set_base 2 main"],
    )


def test_a_done_pull_request_in_no_stack_moves_nothing() -> None:
    repository = StackedPullRequestsInMemory({1: "main"})

    assert (placement(repository).move_off(1, "main"), repository.writes) == (None, [])


def test_stacking_in_somebody_else_s_repository_is_refused_before_any_call(
    repositories: RepositoriesByOwner, foreign_url: str
) -> None:
    checkout = repositories.clone(foreign_url, "theirs")

    finished = subprocess.run(
        [
            sys.executable,
            "-m",
            github_workflow.__name__,
            WorkflowCommand.STACK,
            StackSubcommand.ON,
            "1",
            "2",
        ],
        cwd=checkout.root,
        capture_output=True,
        text=True,
    )

    refusal = NoOwnedRemoteError(WorkflowSettings().owner, (RemoteName.ORIGIN,))
    assert (finished.returncode, finished.stderr) == (
        1,
        f"{Speaker.WORKFLOW.says(str(refusal))}\n",
    )
