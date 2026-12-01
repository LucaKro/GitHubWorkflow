"""
Putting one pull request on top of another in a native GitHub stack, taking one off it,
and moving a stack off a pull request whose work has landed.
"""

from __future__ import annotations

from dataclasses import dataclass

from domain_model.git.revisions import BranchName
from domain_model.github.exceptions import (
    StackBaseNotOpenError,
    StackContinuesAboveError,
)
from domain_model.github.repository_client import StackHost
from domain_model.github.rest_models import RestPullRequest
from domain_model.github.stack_models import Stack
from domain_model.github.vocabulary import PullRequestState

# %% placing a pull request


@dataclass(frozen=True)
class StackMove:
    """
    An open pull request pointed at another branch as merged or closed ones were taken
    out of the stack below it.
    """

    number: int
    """
    The pull request.
    """

    base: BranchName
    """
    The branch it targets now.
    """

    @property
    def described(self) -> str:
        """
        The move in a few words.
        """
        return f"moved #{self.number} onto {self.base}"


@dataclass(frozen=True)
class StackPlacement:
    """
    Puts pull requests on top of others in a repository's native stacks.
    """

    host: StackHost
    """
    The repository whose pull requests are stacked.
    """

    def place(self, below: int, above: int) -> Stack:
        """
        :param below: The pull request to build on.
        :param above: The pull request to put on top of it.
        :return: The stack holding both, *above* right on top of *below*, and what was
            stacked on *above* still on top of it. A stack in which only closed or
            merged pull requests sit on *below* is made again from its open ones and
            *above*.
        :raises StackContinuesAboveError: If other open pull requests already sit on
            *below*.
        :raises StackBaseNotOpenError: If *below* is merged or closed.

        .. note:: A stack holding *above* elsewhere is dissolved first, and what was
           below *above* in it made again: GitHub refuses to change the base of a pull
           request in a stack.
        """
        below_branch = self.open_pull_request(below).head.branch
        stack = self.host.containing_stack(below)
        on_top = (
            [] if stack is None else stack.numbers[stack.numbers.index(below) + 1 :]
        )
        if stack is not None and on_top[:1] == [above]:
            return stack
        if stack is not None:
            self.refuse_open_on_top(below, on_top)
        carried = self.take_out_of_stack(above)
        if self.host.pull_request(above).base != below_branch:
            self.host.set_base(above, below_branch)
        if stack is None:
            return self.host.create_stack([below, above, *carried])
        if not on_top:
            return self.host.add_to_stack(stack, [above, *carried])
        self.host.unstack(stack)
        position = stack.numbers.index(below)
        kept = [number for number in stack.numbers[:position] if self.is_open(number)]
        return self.host.create_stack([*kept, below, above, *carried])

    def take_out_of_stack(self, moved: int) -> list[int]:
        """
        Dissolve the stack holding a pull request about to be stacked elsewhere, making
        again the stack of the open pull requests below it.

        :param moved: The pull request.
        :return: The open pull requests that were stacked on it, bottom first.
        """
        stack = self.host.containing_stack(moved)
        if stack is None:
            return []
        position = stack.numbers.index(moved)
        below = [number for number in stack.numbers[:position] if self.is_open(number)]
        above = [
            number for number in stack.numbers[position + 1 :] if self.is_open(number)
        ]
        self.host.unstack(stack)
        if len(below) > 1:
            self.host.create_stack(below)
        return above

    def check_placeable(self, below: int) -> None:
        """
        :param below: A pull request another is to be put on top of.
        :raises StackContinuesAboveError: If other open pull requests already sit on
            it.
        :raises StackBaseNotOpenError: If it is merged or closed.
        """
        self.open_pull_request(below)
        stack = self.host.containing_stack(below)
        if stack is None:
            return
        self.refuse_open_on_top(below, stack.numbers[stack.numbers.index(below) + 1 :])

    def open_pull_request(self, below: int) -> RestPullRequest:
        """
        :param below: A pull request another is to be put on top of.
        :return: It, read from the repository.
        :raises StackBaseNotOpenError: If it is merged or closed.
        """
        pull_request = self.host.pull_request(below)
        if pull_request.state is not PullRequestState.OPEN:
            raise StackBaseNotOpenError(below, pull_request.state)
        return pull_request

    def refuse_open_on_top(self, below: int, on_top: list[int]) -> None:
        """
        :param below: A pull request in a stack.
        :param on_top: The pull requests sitting on it in that stack.
        :raises StackContinuesAboveError: If one of them is open.
        """
        if any(self.is_open(number) for number in on_top):
            raise StackContinuesAboveError(below, tuple(on_top))

    def move_off(self, done: int, base: BranchName) -> int | None:
        """
        Move what builds on a pull request whose work has landed onto the branch given.

        :param done: The pull request at the bottom of its stack.
        :param base: The branch the next one targets instead, the default branch.
        :return: The open pull request now targeting *base*, ``None`` when nothing open
            builds on *done*; the stack is made again from the open ones above.

        .. note:: The stack is dissolved first: GitHub refuses to change the base of a
           pull request in a stack.
        """
        stack = self.host.containing_stack(done)
        if stack is None:
            return None
        position = stack.numbers.index(done)
        above = [
            number for number in stack.numbers[position + 1 :] if self.is_open(number)
        ]
        if not above:
            return None
        self.host.unstack(stack)
        self.host.set_base(above[0], base)
        if len(above) > 1:
            self.host.create_stack(above)
        return above[0]

    def take_off(self, number: int, base: BranchName) -> Stack | None:
        """
        Take a pull request out of the stack holding it and point it at the branch
        given; the open pull requests stacked on it stay on it.

        :param number: The pull request.
        :param base: The branch it targets instead, the default branch.
        :return: The stack of it and what stays on it, ``None`` when nothing does.
        """
        stack = self.host.containing_stack(number)
        targets_base = self.host.pull_request(number).base == base
        if targets_base and (stack is None or stack.numbers[0] == number):
            return stack
        carried = self.take_out_of_stack(number)
        if not targets_base:
            self.host.set_base(number, base)
        if not carried:
            return None
        return self.host.create_stack([number, *carried])

    def prune(self) -> list[StackMove]:
        """
        Take every merged or closed pull request out of the open stacks where it sits
        below an open one, pointing each open one at the branch of the nearest open one
        below it, or at the stack's base when none is.

        :return: The pull requests pointed at another branch, bottom first.
        """
        return [
            move
            for stack in self.host.stacks()
            if stack.open
            for move in self.prune_stack(stack)
        ]

    def prune_stack(self, stack: Stack) -> list[StackMove]:
        """
        :param stack: An open stack.
        :return: Its pull requests pointed at another branch as :meth:`prune` takes the
            merged or closed ones out of it; none when no open one sits above them.
        """
        pull_requests = [self.host.pull_request(number) for number in stack.numbers]
        open_ones = [
            pull_request.number
            for pull_request in pull_requests
            if pull_request.state is PullRequestState.OPEN
        ]
        if open_ones == stack.numbers[: len(open_ones)]:
            return []
        self.host.unstack(stack)
        moves = []
        base = stack.base
        for pull_request in pull_requests:
            if pull_request.state is not PullRequestState.OPEN:
                continue
            if pull_request.base != base:
                self.host.set_base(pull_request.number, base)
                moves.append(StackMove(number=pull_request.number, base=base))
            base = pull_request.head.branch
        if len(open_ones) > 1:
            self.host.create_stack(open_ones)
        return moves

    def is_open(self, number: int) -> bool:
        """
        :param number: A pull request.
        :return: Whether it is open.
        """
        return self.host.pull_request(number).state is PullRequestState.OPEN
