"""
Putting one pull request on top of another in a native GitHub stack, taking one off it,
and moving a stack off a pull request whose work has landed.
"""

from __future__ import annotations

from dataclasses import dataclass

from domain_model.git.revisions import BranchName
from domain_model.github.exceptions import StackBaseNotOpenError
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

    def place(self, below: int, above: int) -> Stack | None:
        """
        :param below: The pull request to build on.
        :param above: The pull request to put on top of it.
        :return: The stack holding *above*: right on top of *below*, or, when another
            open pull request already sits there, the stack of *above* and what is
            stacked on it alone, ``None`` when nothing is. A stack in which only closed
            or merged pull requests sit on *below* is made again from its open ones.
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
        if any(self.is_open(number) for number in on_top):
            return self.take_off(above, below_branch)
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

    def put_in_place(self, replaced: int, replacement: int) -> Stack | None:
        """
        Give a pull request the place in its stack of the one it replaces.

        :param replaced: The pull request replaced.
        :param replacement: The pull request replacing it, targeting the same branch.
        :return: The stack made again with it, ``None`` when no other open pull request
            is in it, or the two target different branches.
        """
        stack = self.host.containing_stack(replaced)
        old, new = map(self.host.pull_request, (replaced, replacement))
        if stack is None or old.base != new.base:
            return None
        position = stack.numbers.index(replaced)
        below = [number for number in stack.numbers[:position] if self.is_open(number)]
        above = [
            number for number in stack.numbers[position + 1 :] if self.is_open(number)
        ]
        self.host.unstack(stack)
        if above:
            self.host.set_base(above[0], new.head.branch)
        members = [*below, replacement, *above]
        return self.host.create_stack(members) if len(members) > 1 else None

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

    def move_beside(self, landed: BranchName, base: BranchName) -> list[StackMove]:
        """
        Move every open pull request still targeting a branch whose work has landed,
        each keeping what is stacked on it.

        :param landed: The branch.
        :param base: The branch they target instead.
        :return: The pull requests moved.
        """
        beside = [
            pull_request.number
            for pull_request in self.host.open_pull_requests()
            if pull_request.base == landed
        ]
        for number in beside:
            self.take_off(number, base)
        return [StackMove(number, base) for number in beside]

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
        Take every merged or closed pull request out of the open stacks, pointing each
        open one that built on it at the branch of the nearest open one below it, or at
        the stack's base when none is.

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
        :return: The pull requests pointed at another branch as :meth:`prune` takes the
            merged or closed ones out of it, those beside the stack that target one of
            them included.
        """
        pull_requests = [self.host.pull_request(number) for number in stack.numbers]
        open_ones = [
            pull_request.number
            for pull_request in pull_requests
            if pull_request.state is PullRequestState.OPEN
        ]
        made_again = open_ones != stack.numbers[: len(open_ones)]
        if made_again:
            self.host.unstack(stack)
        moves = []
        base = stack.base
        bases_past_landed: dict[BranchName, BranchName] = {}
        for pull_request in pull_requests:
            if pull_request.state is not PullRequestState.OPEN:
                bases_past_landed[pull_request.head.branch] = base
                continue
            if made_again and pull_request.base != base:
                self.host.set_base(pull_request.number, base)
                moves.append(StackMove(number=pull_request.number, base=base))
            base = pull_request.head.branch
        if made_again and len(open_ones) > 1:
            self.host.create_stack(open_ones)
        for landed, base_past_it in bases_past_landed.items():
            moves += self.move_beside(landed, base_past_it)
        return moves

    def is_open(self, number: int) -> bool:
        """
        :param number: A pull request.
        :return: Whether it is open.
        """
        return self.host.pull_request(number).state is PullRequestState.OPEN
