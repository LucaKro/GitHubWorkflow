"""
Tests for :mod:`github_workflow.upstream`: the person, and only the person, opens a
fork's pull request on its upstream, linking back to it, or moves an issue of the fork
there.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from domain_model.git.exceptions import GitCommandFailed
from domain_model.git.remotes import Remote, RemoteName, RepositoryBranch
from domain_model.git.revisions import BranchName, BranchTip, CommitHash
from domain_model.github.issue_models import Issue, IssueComment
from domain_model.github.labels import GitHubLabel
from domain_model.github.repository_client import (
    FollowedFork,
    ForkDetails,
    ProposingFork,
    PullRequestSearch,
    UpstreamIssueTracker,
)
from domain_model.github.rest_models import RestPullRequest, SearchedPullRequest
from domain_model.github.stack_models import Stack
from domain_model.github.stack_placement import StackPlacement
from domain_model.github.vocabulary import (
    ClosingKeyword,
    IssueState,
    IssueStateReason,
    PullRequestState,
)
from domain_model.repository import GitHubAddress, Repository

from github_workflow.exceptions import (
    UnknownIssueNumbersError,
    ForeignRepositoryError,
    ForkBranchDivergedError,
    IssueNotMovableError,
    IssueTemplatesRequiredError,
    NotAForkError,
    NotOpenedUpstreamError,
    PersonOnlyCommandError,
    PullRequestNotProposableError,
    UpstreamRemoteNameTakenError,
)
from github_workflow.command_line import ArgumentName, CommandOption, RunnableCommand
from github_workflow.plugin import Launcher
from github_workflow.policy import WritePolicy
from github_workflow.push_hook import PushHook
from github_workflow.report_lines import Tone
from github_workflow.settings import WorkflowSettings
from github_workflow.findings import FindingStage, Priority
from github_workflow.proofs import FindingTest, Proof
from github_workflow.upstream import (
    KnownIssueNumbers,
    Confirmation,
    ForkMainSync,
    IssueUpstreamMove,
    UpstreamLabel,
    UpstreamCopy,
    UpstreamDescriptionCopy,
    UpstreamDescriptionUpdate,
    UpstreamMergeFollowing,
    UpstreamProposal,
    UpstreamSuggestion,
    UpstreamUpdateSuggestion,
)
from github_workflow.work import (
    RetargetedDescriptions,
    BranchStart,
    CheckoutOtherForkBases,
    OtherForkBases,
)

from github_workflow.pull_request_description import (
    AddressedIssueNumber,
    DescriptionChange,
    IssueRelation,
    PersonCommandEnding,
    PullRequestDescription,
)

from github_workflow.why_it_matters import WhyItMattersSection
from .issues_in_memory import IssuesInMemory, build_finding
from .pull_requests import pull_request
from .repositories_by_owner import RepositoriesByOwner
from .scratch_github import ForkOf, ScratchGitHub
from .stacked_pull_requests import (
    DraftsAndStacksInMemory,
    DraftsInMemory,
    StackedPullRequestsInMemory,
    UnendedDescriptions,
)
from .test_push_hook import in_claude_code  # noqa: F401  (a fixture)
from .test_work import (  # noqa: F401  (a fixture)
    DescribedPullRequestsInMemory,
    RetiredInMemory,
    draft,
    work,
)

# %% repositories in memory


@dataclass(frozen=True)
class ForkInMemory(ProposingFork):
    """
    A repository with its pull requests, the one it was forked from, its labels, and the
    comments and label sets written on it.
    """

    pull_requests: list[RestPullRequest] = field(default_factory=list)
    """
    Its pull requests.
    """

    forked_from: Repository | None = ScratchGitHub.upstream
    """
    The repository it was forked from.
    """

    trunk: BranchName = BranchName("main")
    """
    Its default branch.
    """

    written: list[str] = field(default_factory=list)
    """
    Every comment and pull request written to it.
    """

    carried: set[str] = field(default_factory=set)
    """
    The labels the repository carries, the ones created here included.
    """

    label_sets: list[tuple[int, list[str]]] = field(default_factory=list)
    """
    Each pull request labelled, with the complete label set it was given.
    """

    descriptions: dict[int, str] = field(default_factory=dict)
    """
    The description last written on each pull request.
    """

    def fork_branch_pull_requests(
        self, owner: str, branch: BranchName
    ) -> list[RestPullRequest]:
        return [
            pull_request
            for pull_request in self.pull_requests
            if pull_request.head.branch == branch
            and (pull_request.head.repository or "").startswith(f"{owner}/")
        ]

    def open_fork_pull_request(
        self, owner: str, branch: BranchName, base: BranchName, title: str, body: str
    ) -> RestPullRequest:
        self.written.append(f"open {owner}:{branch} onto {base}: {title} | {body}")
        return pull_request(
            7, branch, repository=f"{owner}/{ScratchGitHub.owned.name}", title=title
        )

    def upstream(self) -> Repository | None:
        return self.forked_from

    def default_branch(self) -> BranchName:
        return self.trunk

    def add_comment(self, number: int, body: str) -> str:
        self.written.append(f"comment {number}: {body}")
        return f"https://github.com/comment/{number}"

    def replace_labels(self, number: int, labels: Sequence[str]) -> None:
        self.label_sets.append((number, list(labels)))

    def set_description(self, number: int, body: str) -> None:
        self.descriptions[number] = body

    def labels(self) -> set[str]:
        return set(self.carried)

    def create_label(self, label: GitHubLabel) -> None:
        self.carried.add(label)


def proposal(
    fork: ForkInMemory,
    upstream: ForkInMemory,
    branch: str = "feature",
    *,
    run_by_a_session: bool = False,
    repository: Repository = ScratchGitHub.owned,
    onto: RepositoryBranch | None = None,
    reached: list[Repository] | None = None,
) -> UpstreamProposal:
    """
    :param fork: The owner's fork.
    :param upstream: The repository it was forked from.
    :param branch: The fork's branch to propose.
    :param run_by_a_session: Whether a Claude Code session runs the command.
    :param repository: The repository named on the command line.
    :param onto: The other fork's branch to open it onto, if any.
    :param reached: Collects each repository the proposal reaches to open it on.
    :return: The proposal.
    """
    collected = [] if reached is None else reached
    return UpstreamProposal(
        repository,
        branch,
        fork,
        lambda named: collected.append(named) or upstream,
        WorkflowSettings(),
        run_by_a_session,
        onto,
    )


# %% proposing


def test_the_fork_s_pull_request_is_opened_upstream_linking_back_to_it() -> None:
    local = pull_request(3, "feature", title="Add the thing")
    fork = ForkInMemory([local])
    upstream = ForkInMemory(forked_from=None, trunk=BranchName("develop"))

    proposal(fork, upstream).run()

    assert upstream.written == [
        f"open {ScratchGitHub.owned.owner}:feature onto develop: Add the thing | "
        f"{UpstreamCopy.from_fork_description('', local.url, ScratchGitHub.owned).markdown}"
    ]


def test_the_fork_s_pull_request_is_given_the_upstream_link() -> None:
    fork = ForkInMemory([pull_request(3, "feature")])
    upstream = ForkInMemory(forked_from=None)

    proposal(fork, upstream).run()

    opened = upstream.open_fork_pull_request(
        ScratchGitHub.owned.owner, "feature", "main", "", ""
    )
    assert fork.written == [
        f"comment 3: {UpstreamProposal.compose_link_comment(opened.url)}"
    ]


def test_the_fork_s_pull_request_is_labelled_as_opened_upstream() -> None:
    fork = ForkInMemory([pull_request(3, "feature")])
    upstream = ForkInMemory(forked_from=None)

    proposal(fork, upstream).run()

    assert fork.label_sets == [(3, [UpstreamLabel.OPENED_UPSTREAM])]


def test_the_fork_s_pull_request_then_ends_with_the_command_updating_upstream() -> None:
    described = suggestion_on(ForkInMemory()).append_once(
        "What the change does.", "feature", RepositoriesByOwner.default_branch
    )
    fork = ForkInMemory([replace(pull_request(3, "feature"), body=described)])
    upstream = ForkInMemory(forked_from=None)

    proposal(fork, upstream).run()

    assert fork.descriptions == {
        3: UpstreamSuggestion.append_updating_command(
            "What the change does.", ScratchGitHub.owned, "feature"
        )
    }


def test_the_fork_s_other_labels_are_kept() -> None:
    local = replace(pull_request(3, "feature"), labels=("ready",))
    fork = ForkInMemory([local])
    upstream = ForkInMemory(forked_from=None)

    proposal(fork, upstream).run()

    assert fork.label_sets == [(3, [*local.labels, UpstreamLabel.OPENED_UPSTREAM])]


@pytest.mark.parametrize("carried", [True, False], ids=["label there", "label made"])
def test_the_label_is_made_only_where_the_fork_lacks_it(carried: bool) -> None:
    fork = ForkInMemory(
        [pull_request(3, "feature")],
        carried={UpstreamLabel.OPENED_UPSTREAM} if carried else set(),
    )
    upstream = ForkInMemory(forked_from=None)

    proposal(fork, upstream).run()

    assert fork.carried == {UpstreamLabel.OPENED_UPSTREAM}


def test_a_refused_proposal_labels_nothing() -> None:
    fork = ForkInMemory([pull_request(3, "feature", state=PullRequestState.CLOSED)])
    upstream = ForkInMemory(forked_from=None)

    with pytest.raises(PullRequestNotProposableError):
        proposal(fork, upstream).run()

    assert (fork.label_sets, fork.carried) == ([], set())


def test_a_claude_code_session_may_not_propose() -> None:
    fork = ForkInMemory([pull_request(3, "feature")])
    upstream = ForkInMemory(forked_from=None)

    with pytest.raises(PersonOnlyCommandError):
        proposal(fork, upstream, run_by_a_session=True).run()

    assert (fork.written, upstream.written) == ([], [])


def test_somebody_else_s_repository_is_not_proposed_from() -> None:
    fork = ForkInMemory([pull_request(3, "feature")])
    upstream = ForkInMemory(forked_from=None)

    with pytest.raises(ForeignRepositoryError):
        proposal(fork, upstream, repository=ScratchGitHub.upstream).run()

    assert upstream.written == []


def test_a_repository_that_is_no_fork_is_not_proposed_from() -> None:
    fork = ForkInMemory([pull_request(3, "feature")], forked_from=None)
    upstream = ForkInMemory(forked_from=None)

    with pytest.raises(NotAForkError):
        proposal(fork, upstream).run()

    assert upstream.written == []


@pytest.mark.parametrize(
    "fork_pull_requests, upstream_pull_requests",
    [
        ([], []),
        ([pull_request(3, "feature", state=PullRequestState.CLOSED)], []),
        ([pull_request(3, "feature", state=PullRequestState.MERGED)], []),
        ([pull_request(3, "feature", base="lower")], []),
        ([pull_request(3, "feature")], [pull_request(9, "feature")]),
    ],
    ids=["no pull request", "closed", "merged", "stacked", "already upstream"],
)
def test_a_pull_request_that_cannot_go_upstream_is_refused(
    fork_pull_requests: list[RestPullRequest],
    upstream_pull_requests: list[RestPullRequest],
) -> None:
    fork = ForkInMemory(fork_pull_requests)
    upstream = ForkInMemory(upstream_pull_requests, forked_from=None)

    with pytest.raises(PullRequestNotProposableError):
        proposal(fork, upstream).run()

    assert upstream.written == []


def test_a_pull_request_onto_another_fork_s_mirror_opens_onto_that_fork() -> None:
    mirror = OtherForkBases.mirror_name(team_base())
    fork = ForkInMemory([replace(pull_request(3, "feature"), base=mirror)])
    target = ForkInMemory(forked_from=ScratchGitHub.upstream)
    reached: list[Repository] = []

    proposal(fork, target, onto=team_base(), reached=reached).run()

    assert (reached, target.written[0].split(":")[1]) == (
        [team_base().repository],
        f"feature onto {team_base().branch}",
    )


def test_a_pull_request_onto_the_default_branch_is_not_opened_onto_another_fork() -> (
    None
):
    fork = ForkInMemory([pull_request(3, "feature")])
    target = ForkInMemory(forked_from=ScratchGitHub.upstream)

    with pytest.raises(PullRequestNotProposableError):
        proposal(fork, target, onto=team_base()).run()

    assert target.written == []


# %% the description upstream


def description_fixing_three() -> str:
    """:return: The description of the fork's pull request fixing finding 3, ending
    with the command line opening it upstream."""
    board = IssuesInMemory({3: build_finding(3, FindingStage.ACCEPTED, Priority.LOW)})
    three = AddressedIssueNumber(3, IssueRelation.FIXES).read_issue(board)
    description = PullRequestDescription(
        "Builds on #2.", WhyItMattersSection("Robots stop."), (three,)
    ).to_markdown(ScratchGitHub.owned)
    return PersonCommandEnding("open it upstream", "upstream fork branch").append_once(
        description
    )


def test_the_copy_upstream_leaves_out_the_lines_and_the_command_line() -> None:
    copy = UpstreamCopy.from_fork_description(
        description_fixing_three(),
        ScratchGitHub.owned.pull_request_url(3),
        ScratchGitHub.owned,
    )

    assert AddressedIssueNumber.from_description(copy.markdown) == ()
    assert "upstream fork branch" not in copy.markdown


def test_the_copy_upstream_names_the_fork_s_issues() -> None:
    copy = UpstreamCopy.from_fork_description(
        description_fixing_three(),
        ScratchGitHub.owned.pull_request_url(3),
        ScratchGitHub.owned,
    )

    assert f"{ScratchGitHub.owned.full_name}#2" in copy.markdown


def test_a_description_the_workflow_did_not_write_is_copied_without_its_lines() -> None:
    ending = PersonCommandEnding("open it upstream", "upstream fork branch")
    old = ending.append_once("Builds on #2.\n\nFixes #3")

    copy = UpstreamCopy.from_fork_description(
        old, ScratchGitHub.owned.pull_request_url(3), ScratchGitHub.owned
    )

    assert copy.copied_markdown == f"Builds on {ScratchGitHub.owned.full_name}#2."


def test_an_older_description_rewritten_then_copied_leaves_out_the_command_line() -> (
    None
):
    ending = PersonCommandEnding("open it upstream", "upstream fork branch")
    rewritten = (
        PullRequestDescription.from_text(
            ending.append_once("What it does."), IssuesInMemory()
        )
        .apply_change(
            DescriptionChange(why_it_matters=WhyItMattersSection("Robots stop.")),
            IssuesInMemory(),
        )
        .to_markdown(ScratchGitHub.owned)
    )

    copy = UpstreamCopy.from_fork_description(
        rewritten, ScratchGitHub.owned.pull_request_url(3), ScratchGitHub.owned
    )

    assert "upstream fork branch" not in copy.markdown


@pytest.mark.parametrize(
    "edit, unedited",
    [(lambda text: text, True), (lambda text: f"{text}An edit.", False)],
    ids=["as copied", "edited"],
)
def test_a_copy_tells_an_edit_made_upstream_apart(
    edit: Callable[[str], str], unedited: bool
) -> None:
    url = ScratchGitHub.owned.pull_request_url(3)
    copy = UpstreamCopy.from_fork_description(
        description_fixing_three(), url, ScratchGitHub.owned
    )

    assert UpstreamCopy.is_unedited(edit(copy.markdown), url) is unedited


def test_the_bare_link_back_an_older_workflow_opened_with_counts_as_unedited() -> None:
    url = ScratchGitHub.owned.pull_request_url(3)

    assert UpstreamCopy.is_unedited(UpstreamCopy.compose_link_back_line(url), url)


@dataclass(frozen=True)
class CommentsLinkingUpstream(DraftsAndStacksInMemory):
    """
    The fork's pull requests: pull request 3's comment links upstream pull request 9.
    """

    link_author: str = ScratchGitHub.owned.owner
    """
    Who posted the comment.
    """

    def comments(self, number: int) -> list[IssueComment]:
        if number != 3:
            return []
        url = ScratchGitHub.upstream.pull_request_url(9)
        return [
            IssueComment(self.link_author, UpstreamProposal.compose_link_comment(url))
        ]


def upstream_pull_request_nine(
    body: str, closed: bool = False
) -> DescribedPullRequestsInMemory:
    """
    :param body: The description of pull request 9 upstream.
    :param closed: Whether it is closed.
    :return: The upstream's pull requests.
    """
    return DescribedPullRequestsInMemory(
        {9: BranchName("main")},
        closed=frozenset({9}) if closed else frozenset(),
        descriptions={9: body},
    )


def upstream_copier(
    upstream: DescribedPullRequestsInMemory,
    link_author: str = ScratchGitHub.owned.owner,
    confirmation: Confirmation | None = None,
) -> UpstreamDescriptionCopy:
    """
    :param upstream: The upstream's pull requests.
    :param link_author: Who posted the comment linking upstream pull request 9.
    :param confirmation: The person's answer to overwriting an edit, no when
        ``None``.
    :return: Copies pull request 3 of the fork there.
    """
    return UpstreamDescriptionCopy(
        CommentsLinkingUpstream({}, link_author=link_author),
        ScratchGitHub.owned,
        lambda repository: upstream,
        PresetAnswer() if confirmation is None else confirmation,
    )


def test_a_rewritten_description_is_copied_upstream() -> None:
    url = ScratchGitHub.owned.pull_request_url(3)
    upstream = upstream_pull_request_nine(UpstreamCopy.compose_link_back_line(url))

    upstream_copier(upstream).copy_description_upstream(
        3, description_fixing_three(), upstream.pull_request(9).title
    )

    copied = UpstreamCopy.from_fork_description(
        description_fixing_three(), url, ScratchGitHub.owned
    ).markdown
    assert upstream.writes == [f"set_description 9 {copied}"]


def test_a_new_title_is_copied_upstream() -> None:
    url = ScratchGitHub.owned.pull_request_url(3)
    copied = UpstreamCopy.from_fork_description(
        description_fixing_three(), url, ScratchGitHub.owned
    ).markdown
    upstream = upstream_pull_request_nine(copied)

    upstream_copier(upstream).copy_description_upstream(
        3, description_fixing_three(), "A sharper title"
    )

    assert upstream.writes == ["set_issue_title 9 A sharper title"]


def test_a_description_edited_upstream_is_left_as_it_is_unless_the_person_agrees() -> (
    None
):
    upstream = upstream_pull_request_nine("Rewritten by a maintainer.")
    answer = PresetAnswer()

    upstream_copier(upstream, confirmation=answer).copy_description_upstream(
        3, description_fixing_three(), "A sharper title"
    )

    assert (len(answer.questions), upstream.writes) == (1, [])


def test_a_description_edited_upstream_is_overwritten_when_the_person_agrees() -> None:
    upstream = upstream_pull_request_nine("Rewritten by a maintainer.")
    title = upstream.pull_request(9).title

    upstream_copier(
        upstream, confirmation=PresetAnswer(agrees=True)
    ).copy_description_upstream(3, description_fixing_three(), title)

    copied = UpstreamCopy.from_fork_description(
        description_fixing_three(),
        ScratchGitHub.owned.pull_request_url(3),
        ScratchGitHub.owned,
    ).markdown
    assert upstream.writes == [f"set_description 9 {copied}"]


# %% the person's update upstream


def update(
    upstream: DescribedPullRequestsInMemory,
    fork_pull_requests: list[RestPullRequest],
    run_by_a_session: bool = False,
) -> UpstreamDescriptionUpdate:
    """
    :param upstream: The upstream's pull requests.
    :param fork_pull_requests: The fork's pull requests.
    :param run_by_a_session: Whether a Claude Code session runs the command.
    :return: The update of branch ``feature``'s pull request upstream.
    """
    return UpstreamDescriptionUpdate(
        ScratchGitHub.owned,
        BranchName("feature"),
        ForkInMemory(fork_pull_requests),
        upstream_copier(upstream),
        WorkflowSettings(),
        run_by_a_session,
    )


def test_the_person_s_update_copies_the_branch_s_pull_request_upstream() -> None:
    url = ScratchGitHub.owned.pull_request_url(3)
    upstream = upstream_pull_request_nine(UpstreamCopy.compose_link_back_line(url))
    fork_pull_request = replace(
        pull_request(3, "feature"), body=description_fixing_three()
    )

    update(upstream, [fork_pull_request]).run()

    copied = UpstreamCopy.from_fork_description(
        description_fixing_three(), url, ScratchGitHub.owned
    ).markdown
    assert f"set_description 9 {copied}" in upstream.writes


def test_a_session_s_update_upstream_is_refused() -> None:
    upstream = upstream_pull_request_nine("")

    with pytest.raises(PersonOnlyCommandError):
        update(upstream, [pull_request(3, "feature")], run_by_a_session=True).run()

    assert upstream.writes == []


def test_an_update_of_a_branch_never_opened_upstream_is_refused() -> None:
    upstream = upstream_pull_request_nine("")

    with pytest.raises(NotOpenedUpstreamError):
        update(upstream, [pull_request(4, "feature")]).run()


# %% the command suggested to the person


def test_a_rewrite_of_a_pull_request_open_upstream_suggests_the_update() -> None:
    suggestion = UpstreamUpdateSuggestion(
        CommentsLinkingUpstream({}), ScratchGitHub.owned
    )

    suggested = suggestion.suggest_person_command(3, BranchName("feature"))

    words = RunnableCommand.UPSTREAM.words_naming(
        ArgumentName.REPOSITORY,
        ArgumentName.BRANCH,
        CommandOption.UPDATE,
        values={
            ArgumentName.REPOSITORY: ScratchGitHub.owned.full_name,
            ArgumentName.BRANCH: "feature",
        },
    )
    assert " ".join([Launcher.COMMAND, *words]) in suggested


def test_a_rewrite_of_a_pull_request_not_open_upstream_suggests_nothing() -> None:
    suggestion = UpstreamUpdateSuggestion(
        CommentsLinkingUpstream({}), ScratchGitHub.owned
    )

    assert suggestion.suggest_person_command(4, BranchName("feature")) is None


def test_a_closed_pull_request_upstream_is_left_as_it_is() -> None:
    url = ScratchGitHub.owned.pull_request_url(3)
    upstream = upstream_pull_request_nine(
        UpstreamCopy.compose_link_back_line(url), closed=True
    )

    assert (
        upstream_copier(upstream).copy_description_upstream(
            3, description_fixing_three(), "A title"
        )
        is None
    )
    assert upstream.writes == []


def test_a_link_somebody_else_commented_is_not_followed() -> None:
    url = ScratchGitHub.owned.pull_request_url(3)
    upstream = upstream_pull_request_nine(UpstreamCopy.compose_link_back_line(url))

    copied = upstream_copier(
        upstream, RepositoriesByOwner.foreign_owner
    ).copy_description_upstream(3, description_fixing_three(), "A title")

    assert (copied, upstream.writes) == (None, [])


# %% the suggestion in a draft's description


@dataclass(frozen=True)
class OtherForkBasesInMemory(OtherForkBases):
    """
    The other forks' branches work branches were started from, as given, recording each
    mirror pushed.
    """

    recorded: dict[str, RepositoryBranch] = field(default_factory=dict)
    """
    Each work branch's base, by the work branch.
    """

    mirrored: list[RepositoryBranch] = field(default_factory=list)
    """
    Each base mirrored, in order.
    """

    def read(self, branch: BranchName) -> RepositoryBranch | None:
        return self.recorded.get(branch)

    def mirror(self, base: RepositoryBranch, owned: Remote) -> BranchName:
        self.mirrored.append(base)
        return self.mirror_name(base)


def suggestion_on(
    fork: ForkInMemory, bases: OtherForkBasesInMemory | None = None
) -> UpstreamSuggestion:
    """:param fork: The owner's repository.
    :param bases: The other forks' branches its work branches were started from.
    :return: The suggestion ending its drafts' descriptions."""
    return UpstreamSuggestion(
        fork,
        ScratchGitHub.owned,
        RepositoriesByOwner.default_branch,
        OtherForkBasesInMemory() if bases is None else bases,
    )


def team_base() -> RepositoryBranch:
    """:return: A team's fork's ``main``, another fork of the upstream."""
    return RepositoryBranch(Repository("a-team", "project"), BranchName("main"))


def test_a_draft_on_a_fork_suggests_the_command_to_the_person() -> None:
    described = suggestion_on(ForkInMemory()).append_once(
        "What the change does.", "feature", RepositoriesByOwner.default_branch
    )

    command = UpstreamSuggestion.opening_command(ScratchGitHub.owned, "feature", None)
    assert described.startswith("What the change does.")
    assert command in described


def test_a_description_ending_with_the_suggestion_keeps_it_once() -> None:
    suggestion = suggestion_on(ForkInMemory())
    default = RepositoriesByOwner.default_branch
    described = suggestion.append_once("What the change does.", "feature", default)

    assert suggestion.append_once(described, "feature", default) == described


def test_a_suggestion_amid_a_description_moves_to_its_end() -> None:
    suggestion = suggestion_on(ForkInMemory())
    default = RepositoriesByOwner.default_branch
    described = suggestion.append_once("What the change does.", "feature", default)

    rewritten = suggestion.append_once(
        f"{described}\nAfter the review.", "feature", default
    )

    command = UpstreamSuggestion.opening_command(ScratchGitHub.owned, "feature", None)
    assert rewritten.count(command) == 1
    assert rewritten.index("After the review.") < rewritten.index(command)


def test_a_pull_request_open_upstream_ends_with_the_command_updating_it() -> None:
    suggestion = suggestion_on(ForkInMemory())
    default = RepositoriesByOwner.default_branch
    opening = suggestion.append_once("What the change does.", "feature", default)

    described = suggestion.append_once(
        opening, "feature", default, [UpstreamLabel.OPENED_UPSTREAM]
    )

    opening_command = UpstreamSuggestion.opening_command(
        ScratchGitHub.owned, "feature", None
    )
    updating_command = UpstreamSuggestion.updating_command(
        ScratchGitHub.owned, "feature"
    )
    assert (f"{opening_command}\n" in described, described.count(updating_command)) == (
        False,
        1,
    )


def test_a_draft_on_a_repository_that_is_no_fork_suggests_nothing() -> None:
    described = suggestion_on(ForkInMemory(forked_from=None)).append_once(
        "What the change does.", "feature", RepositoriesByOwner.default_branch
    )

    assert described == "What the change does."


def test_a_stacked_draft_suggests_nothing() -> None:
    described = suggestion_on(ForkInMemory()).append_once(
        "What the change does.", "feature", BranchName("below")
    )

    assert described == "What the change does."


def test_a_draft_onto_another_fork_s_mirror_suggests_opening_it_onto_that_fork() -> (
    None
):
    bases = OtherForkBasesInMemory({"feature": team_base()})
    mirror = OtherForkBases.mirror_name(team_base())

    described = suggestion_on(ForkInMemory(), bases).append_once(
        "What the change does.", "feature", mirror
    )

    command = UpstreamSuggestion.opening_command(
        ScratchGitHub.owned, "feature", team_base()
    )
    assert command in described
    assert f"on {team_base().repository}," in described


# %% following the upstream


@dataclass(frozen=True)
class ForkOfTheUpstream(ForkDetails):
    """
    A fork, answering which repository it was forked from and nothing else, so a sync
    can write to GitHub only through git, as behind a cloud session's proxy.
    """

    forked_from: Repository | None = ScratchGitHub.upstream
    """
    The repository it was forked from.
    """

    def upstream(self) -> Repository | None:
        return self.forked_from


def upstream_bare_repository(repositories: RepositoriesByOwner) -> Path:
    """
    :param repositories: The scratch repositories.
    :return: Where the repository the fork was forked from lives among them.
    """
    return (
        repositories.root
        / ScratchGitHub.upstream.owner
        / f"{ScratchGitHub.upstream.name}.git"
    )


def give_fork_upstream(
    work: WritePolicy, repositories: RepositoriesByOwner, *, ahead: int, own: int
) -> None:
    """
    Give the fork of a clone an upstream sharing its default branch, which then gains
    commits the fork lacks, while the fork's default branch gains commits of its own;
    the clone reaches the upstream's GitHub address in the scratch repositories.

    :param work: The rules of a clone of the fork.
    :param repositories: The scratch repositories.
    :param ahead: The commits the upstream's branch gains.
    :param own: The commits the fork's branch gains.
    """
    upstream = upstream_bare_repository(repositories)
    default = RepositoriesByOwner.default_branch
    git = work.checkout.git
    git.run("init", "--quiet", "--bare", f"--initial-branch={default}", str(upstream))
    git.run(
        "push",
        "--quiet",
        str(upstream),
        f"refs/remotes/{work.remote.name}/{default}:refs/heads/{default}",
    )
    for repository, commits, name in ((upstream, ahead, "theirs"), (None, own, "own")):
        if not commits:
            continue
        url = f"file://{repository}" if repository else work.remote.push_url
        writer = repositories.clone(url, f"{name}-writer").git
        for number in range(commits):
            message = f"{name} {number}"
            writer.run("commit", "--quiet", "--allow-empty", "--message", message)
        target = str(repository) if repository else "origin"
        writer.run("push", "--quiet", target, f"HEAD:refs/heads/{default}")
    git.run(
        "config", f"url.file://{repositories.root}/.insteadOf", f"{GitHubAddress.WEB}/"
    )


def default_branch_tips(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> tuple[str, str]:
    """
    :param work: The rules of a clone of the fork.
    :param repositories: The scratch repositories.
    :return: Where the fork's default branch is on GitHub, and where the upstream's is.
    """
    default = RepositoriesByOwner.default_branch
    upstream = upstream_bare_repository(repositories)
    git = work.checkout.git
    return (
        git.run("ls-remote", work.remote.push_url, default).split()[0],
        git.run("ls-remote", str(upstream), default).split()[0],
    )


def test_a_fork_s_main_behind_its_upstream_is_fast_forwarded(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    """
    Through git alone, as where the proxy refuses GitHub's compares and merge-upstream.
    """
    give_fork_upstream(work, repositories, ahead=2, own=0)

    ForkMainSync(work, ForkOfTheUpstream()).run()

    ours, theirs = default_branch_tips(work, repositories)
    local = work.checkout.git.run("rev-parse", RepositoriesByOwner.default_branch)
    assert (ours, local) == (theirs, theirs)


def test_a_fork_s_main_is_fast_forwarded_past_the_checkout_s_push_hook(
    work: WritePolicy,
    repositories: RepositoriesByOwner,
    in_claude_code: None,  # noqa: F811
) -> None:
    """
    The hook refuses every change to the default branch a session would push.
    """
    give_fork_upstream(work, repositories, ahead=1, own=0)
    PushHook(work.checkout, Path(sys.executable)).install()

    ForkMainSync(work, ForkOfTheUpstream()).run()

    ours, theirs = default_branch_tips(work, repositories)
    assert ours == theirs


def test_a_fork_s_main_up_to_date_is_left_alone(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=0, own=0)
    before, _ = default_branch_tips(work, repositories)

    ForkMainSync(work, ForkOfTheUpstream()).run()

    assert default_branch_tips(work, repositories)[0] == before


def test_a_fork_s_main_with_commits_of_its_own_is_refused(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    """
    It is only ever fast-forwarded: never merged, never forced.
    """
    give_fork_upstream(work, repositories, ahead=2, own=1)
    before, _ = default_branch_tips(work, repositories)

    with pytest.raises(ForkBranchDivergedError):
        ForkMainSync(work, ForkOfTheUpstream()).run()

    assert default_branch_tips(work, repositories)[0] == before


def tracked_tip(work: WritePolicy, remote: str) -> str | None:
    """
    :param work: The rules of a clone of the fork.
    :param remote: A remote's name.
    :return: Where the clone last saw that remote's default branch, ``None`` when it
        never fetched it.
    """
    branch = RepositoriesByOwner.default_branch
    found = work.checkout.git.attempt(
        "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}"
    )
    return found.output if found.succeeded else None


def test_the_upstream_configured_under_another_name_is_fetched_under_it(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=1, own=0)
    url = ScratchGitHub.upstream.rooted_clone_url()
    work.checkout.git.run("remote", "add", "parent", url)

    ForkMainSync(work, ForkOfTheUpstream()).run()

    _, theirs = default_branch_tips(work, repositories)
    assert (tracked_tip(work, "parent"), tracked_tip(work, RemoteName.UPSTREAM)) == (
        theirs,
        None,
    )


def test_the_remote_named_upstream_is_preferred_among_those_reaching_it(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=1, own=0)
    url = ScratchGitHub.upstream.rooted_clone_url()
    work.checkout.git.run("remote", "add", "parent", url)
    work.checkout.git.run("remote", "add", RemoteName.UPSTREAM, url)

    ForkMainSync(work, ForkOfTheUpstream()).run()

    _, theirs = default_branch_tips(work, repositories)
    assert (tracked_tip(work, RemoteName.UPSTREAM), tracked_tip(work, "parent")) == (
        theirs,
        None,
    )


def test_a_remote_named_upstream_reaching_another_repository_is_refused(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=1, own=0)
    other = Repository(RepositoriesByOwner.foreign_owner, "elsewhere")
    work.checkout.git.run(
        "remote", "add", RemoteName.UPSTREAM, other.rooted_clone_url()
    )

    with pytest.raises(UpstreamRemoteNameTakenError):
        ForkMainSync(work, ForkOfTheUpstream()).run()

    assert tracked_tip(work, RemoteName.UPSTREAM) is None


def test_a_remote_named_upstream_whose_pushes_are_turned_off_is_fetched(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    """
    A common guard against pushing upstream by accident: a push URL that reaches
    nothing.
    """
    give_fork_upstream(work, repositories, ahead=1, own=0)
    git = work.checkout.git
    git.run(
        "remote", "add", RemoteName.UPSTREAM, ScratchGitHub.upstream.rooted_clone_url()
    )
    git.run("remote", "set-url", "--push", RemoteName.UPSTREAM, "no-push")

    ForkMainSync(work, ForkOfTheUpstream()).run()

    _, theirs = default_branch_tips(work, repositories)
    assert tracked_tip(work, RemoteName.UPSTREAM) == theirs


def test_a_repository_that_is_no_fork_follows_no_upstream(work: WritePolicy) -> None:
    with pytest.raises(NotAForkError):
        ForkMainSync(work, ForkOfTheUpstream(forked_from=None)).run()


# %% starting from the upstream's branch


def give_upstream_release_branch(
    work: WritePolicy, repositories: RepositoriesByOwner, release: BranchName
) -> str:
    """
    Give the fork of a clone an upstream with a branch the fork lacks, as a release
    branch made after the fork was.

    :param work: The rules of a clone of the fork.
    :param repositories: The scratch repositories.
    :param release: The branch only the upstream has.
    :return: The commit the upstream's branch is at.
    """
    give_fork_upstream(work, repositories, ahead=0, own=0)
    upstream = upstream_bare_repository(repositories)
    writer = repositories.clone(f"file://{upstream}", "release-writer").git
    writer.run("commit", "--quiet", "--allow-empty", "--message", "Release")
    writer.run("push", "--quiet", "origin", f"HEAD:{release.reference}")
    return writer.run("rev-parse", "HEAD")


def test_a_work_branch_starts_on_a_branch_only_the_upstream_has(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    release = BranchName("jazzy")
    released = give_upstream_release_branch(work, repositories, release)

    BranchStart(work, BranchName("jazzy-fix"), release, ForkOfTheUpstream()).run()

    assert work.checkout.git.run("rev-parse", "jazzy-fix") == released


def test_a_branch_neither_the_fork_nor_its_upstream_has_is_refused(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_fork_upstream(work, repositories, ahead=0, own=0)

    with pytest.raises(GitCommandFailed):
        BranchStart(
            work, BranchName("fix"), BranchName("missing"), ForkOfTheUpstream()
        ).run()


def give_team_remote(work: WritePolicy, repositories: RepositoriesByOwner) -> str:
    """
    Give a clone of the fork a third remote, ``team``, another fork of the upstream on
    GitHub, ``a-team/project``, whose ``main`` has a commit of its own.

    :param work: The rules of a clone of the fork.
    :param repositories: The scratch repositories.
    :return: The commit the team's ``main`` is at.
    """
    give_fork_upstream(work, repositories, ahead=0, own=0)
    team = repositories.root / "a-team" / "project.git"
    git = work.checkout.git
    git.run("init", "--quiet", "--bare", "--initial-branch=main", str(team))
    writer = repositories.clone(f"file://{team}", "team-writer").git
    writer.run("commit", "--quiet", "--allow-empty", "--message", "Team work")
    writer.run("push", "--quiet", "origin", "HEAD:refs/heads/main")
    git.run("remote", "add", "team", f"{GitHubAddress.WEB}/a-team/project.git")
    return writer.run("rev-parse", "HEAD")


def test_a_work_branch_starts_on_a_branch_of_another_remote(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    teams = give_team_remote(work, repositories)

    BranchStart(
        work, BranchName("team-fix"), BranchName("team/main"), ForkOfTheUpstream()
    ).run()

    assert work.checkout.git.run("rev-parse", "team-fix") == teams


def test_a_work_branch_started_on_another_remote_records_that_fork_s_branch(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    give_team_remote(work, repositories)

    BranchStart(
        work, BranchName("team-fix"), BranchName("team/main"), ForkOfTheUpstream()
    ).run()

    bases = CheckoutOtherForkBases(work.checkout.git)
    assert bases.read(BranchName("team-fix")) == team_base()


def test_a_work_branch_started_on_the_upstream_records_no_other_fork(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    release = BranchName("jazzy")
    give_upstream_release_branch(work, repositories, release)

    BranchStart(work, BranchName("jazzy-fix"), release, ForkOfTheUpstream()).run()

    bases = CheckoutOtherForkBases(work.checkout.git)
    assert bases.read(BranchName("jazzy-fix")) is None


def test_another_fork_s_branch_is_mirrored_onto_the_owner_s_fork(
    work: WritePolicy, repositories: RepositoriesByOwner
) -> None:
    teams = give_team_remote(work, repositories)

    mirror = CheckoutOtherForkBases(work.checkout.git).mirror(team_base(), work.remote)

    assert (mirror, work.remote.branch(mirror).tip()) == (
        OtherForkBases.mirror_name(team_base()),
        teams,
    )


def test_a_draft_of_a_branch_started_on_another_fork_targets_its_mirror(
    work: WritePolicy,
) -> None:
    github = DraftsAndStacksInMemory({})
    bases = OtherForkBasesInMemory({"feature": team_base()})

    replace(draft(work, github, None), other_fork_bases=bases).run()

    mirror = OtherForkBases.mirror_name(team_base())
    assert (github.writes[0], bases.mirrored) == (
        f"open_draft feature {mirror}",
        [team_base()],
    )


@pytest.mark.parametrize("base", ["team/missing", "nobody/main"])
def test_a_branch_another_remote_lacks_is_refused(
    work: WritePolicy, repositories: RepositoriesByOwner, base: str
) -> None:
    give_team_remote(work, repositories)

    with pytest.raises(GitCommandFailed):
        BranchStart(
            work, BranchName("fix"), BranchName(base), ForkOfTheUpstream()
        ).run()


# %% following merges upstream


@dataclass(frozen=True)
class UpstreamSearchInMemory(PullRequestSearch):
    """
    The upstream's pull requests, found by the branch they were opened from.
    """

    found: dict[str, list[SearchedPullRequest]]
    """
    The pull requests opened from each branch.
    """

    def search_branch_pull_requests(
        self, author: str, branch: BranchName
    ) -> list[SearchedPullRequest]:
        return self.found.get(branch, [])


@dataclass(frozen=True)
class OpenedUpstreamPullRequests(StackedPullRequestsInMemory, FollowedFork):
    """
    The stand-in, a fork of :attr:`ScratchGitHub.upstream` on the default branch
    ``main``, with some pull requests labelled as opened upstream.
    """

    opened_upstream: frozenset[int] = frozenset()
    """
    The pull requests labelled so.
    """

    merged: frozenset[int] = frozenset()
    """
    The pull requests the fork has merged.
    """

    linked_upstream: int = 9
    """
    The upstream pull request each one opened upstream links to in its comment.
    """

    link_author: str = ScratchGitHub.owned.owner
    """
    Who posted that comment.
    """

    def comments(self, number: int) -> list[IssueComment]:
        if number not in self.opened_upstream:
            return []
        url = ScratchGitHub.upstream.pull_request_url(self.linked_upstream)
        return [
            IssueComment(self.link_author, UpstreamProposal.compose_link_comment(url))
        ]

    def open_pull_requests(self) -> list[RestPullRequest]:
        return [
            pull_request
            for pull_request in super().open_pull_requests()
            if not pull_request.merged
        ]

    def pull_request(self, number: int) -> RestPullRequest:
        labels = (
            (UpstreamLabel.OPENED_UPSTREAM,) if number in self.opened_upstream else ()
        )
        merged = number in self.merged
        return replace(
            super().pull_request(number),
            labels=labels,
            merged=merged,
            state=PullRequestState.CLOSED if merged else PullRequestState.OPEN,
        )

    def upstream(self) -> Repository | None:
        return ScratchGitHub.upstream

    def default_branch(self) -> BranchName:
        return BranchName("main")


def build_following(
    found: dict[str, list[SearchedPullRequest]],
    merged: frozenset[int] = frozenset(),
    opened_upstream: frozenset[int] = frozenset({1}),
    link_author: str = ScratchGitHub.owned.owner,
) -> tuple[UpstreamMergeFollowing, StackedPullRequestsInMemory, RetiredInMemory]:
    """
    :param found: The upstream's pull requests, by the branch they were opened from.
    :param merged: The pull requests the fork has merged already.
    :param opened_upstream: The pull requests labelled as opened upstream, each
        linking to the upstream's #9.
    :param link_author: Who posted the comments linking them.
    :return: The section over a fork whose #2 is stacked on #1; the fork's pull
        requests; and what was closed.
    """
    fork = OpenedUpstreamPullRequests(
        {1: "main", 2: StackedPullRequestsInMemory.name_branch(1)},
        opened_upstream=opened_upstream,
        merged=merged,
        link_author=link_author,
    )
    fork.existing_stacks.append(Stack(7, "main", True, fork.build_stack([1, 2])))
    retired = RetiredInMemory()
    section = UpstreamMergeFollowing(
        ScratchGitHub.owned.owner,
        fork,
        lambda upstream: UpstreamSearchInMemory(found),
        retired,
        StackPlacement(fork),
        RetargetedDescriptions(DraftsInMemory(fork.bases), UnendedDescriptions()),
    )
    return section, fork, retired


def test_a_pull_request_merged_upstream_is_closed_and_its_stack_moved_on() -> None:
    merged = SearchedPullRequest(
        9, ScratchGitHub.upstream.pull_request_url(9), "2026-11-07T10:00:00Z"
    )
    section, fork, retired = build_following({"branch-1": [merged]})

    [line] = section.lines()

    assert (retired.retired, fork.bases[2], line.tone) == (
        [(1, f"Merged upstream as {ScratchGitHub.upstream.pull_request_url(9)}.")],
        "main",
        Tone.ACTION,
    )


def test_a_pull_request_still_open_upstream_is_left_alone() -> None:
    open_upstream = SearchedPullRequest(
        9, ScratchGitHub.upstream.pull_request_url(9), None
    )
    section, fork, retired = build_following({"branch-1": [open_upstream]})

    assert (section.lines(), retired.retired, fork.writes) == ([], [], [])


def test_an_older_merged_pull_request_from_the_same_branch_closes_nothing() -> None:
    """
    A branch name used again: only the upstream pull request the fork's links to counts.
    """
    still_open = SearchedPullRequest(
        9, ScratchGitHub.upstream.pull_request_url(9), None
    )
    older = SearchedPullRequest(
        5, ScratchGitHub.upstream.pull_request_url(5), "2026-01-01T10:00:00Z"
    )
    section, fork, retired = build_following({"branch-1": [still_open, older]})

    assert (section.lines(), retired.retired, fork.writes) == ([], [], [])


def test_a_link_somebody_else_posted_is_not_followed() -> None:
    merged = SearchedPullRequest(
        9, ScratchGitHub.upstream.pull_request_url(9), "2026-11-07T10:00:00Z"
    )
    section, fork, retired = build_following(
        {"branch-1": [merged]}, link_author="somebody-else"
    )

    assert (section.lines(), retired.retired, fork.writes) == ([], [], [])


def test_what_is_stacked_on_a_pull_request_the_fork_merged_already_is_moved_on() -> (
    None
):
    merged = SearchedPullRequest(
        9, ScratchGitHub.upstream.pull_request_url(9), "2026-11-07T10:00:00Z"
    )
    section, fork, retired = build_following(
        {"branch-1": [merged]}, merged=frozenset({1})
    )

    [line] = section.lines()

    assert (retired.retired, fork.writes, line.tone) == (
        [],
        ["unstack 7", "set_base 2 main"],
        Tone.ACTION,
    )


def test_what_is_stacked_on_a_merged_pull_request_never_opened_upstream_is_left_alone() -> (
    None
):
    section, fork, retired = build_following(
        {}, merged=frozenset({1}), opened_upstream=frozenset()
    )

    assert (section.lines(), retired.retired, fork.writes) == ([], [], [])


# %% moving an issue upstream


@dataclass(frozen=True)
class IssueIntakeInMemory(UpstreamIssueTracker):
    """
    A repository taking issues, through the templates given, recording each one filed.
    """

    templates: list[str] = field(default_factory=list)
    """
    The pages of its issue templates.
    """

    opened: list[tuple[str, str, list[str]]] = field(default_factory=list)
    """
    Each issue filed: its title, text and labels.
    """

    comments: list[tuple[int, str]] = field(default_factory=list)
    """
    Each comment: its issue and text.
    """

    def open_issue(self, title: str, body: str, labels: Sequence[str]) -> int:
        self.opened.append((title, body, list(labels)))
        return 12

    def add_comment(self, number: int, body: str) -> str:
        self.comments.append((number, body))
        return "https://comment"

    def issue_templates(self) -> list[str]:
        return list(self.templates)


@dataclass(frozen=True)
class PresetAnswer(Confirmation):
    """
    Answers every question the same, keeping the questions.
    """

    agrees: bool = False
    """
    Whether the person answers yes.
    """

    questions: list[str] = field(default_factory=list)
    """
    Every question asked, in order.
    """

    def confirm(self, question: str) -> bool:
        self.questions.append(question)
        return self.agrees


def fork_issues(body: str = "What happens.", *labels: str) -> IssuesInMemory:
    """:param body: The text of the fork's issue 4.
    :param labels: Its labels besides a finding's.
    :return: The fork's issues: issue 4, an accepted finding."""
    carried = (FindingStage.ACCEPTED, Priority.MEDIUM, *labels)
    return IssuesInMemory({4: Issue(4, "A title", carried, IssueState.OPEN, body)})


def issue_move(
    fork: IssuesInMemory,
    intake: IssueIntakeInMemory,
    confirmation: Confirmation | None = None,
    *,
    repository: Repository = ScratchGitHub.owned,
    forked_from: Repository | None = ScratchGitHub.upstream,
    run_by_a_session: bool = False,
    follows_template: bool = False,
) -> IssueUpstreamMove:
    """:param fork: The fork's issues and pull requests.
    :param intake: The upstream.
    :param confirmation: Answers the person's questions; a no when ``None``.
    :param repository: The repository moved from.
    :param forked_from: What it was forked from.
    :param run_by_a_session: Whether a Claude Code session runs it.
    :param follows_template: Whether the issue follows the templates.
    :return: Issue 4 moved upstream."""
    return IssueUpstreamMove(
        repository,
        4,
        fork,
        ForkOf(forked_from),
        lambda upstream: intake,
        WorkflowSettings(),
        PresetAnswer() if confirmation is None else confirmation,
        run_by_a_session=run_by_a_session,
        follows_template=follows_template,
        proof_authors={WorkflowSettings().owner},
    )


def proven_issues(author: str) -> IssuesInMemory:
    """:param author: Who posted the proof.
    :return: The fork's issues, issue 4 carrying a proof between other comments."""
    fork = fork_issues()
    proof = Proof(
        FindingTest(Path("tests/test_it.py"), "def test_it():\n    assert False\n"),
        BranchTip(BranchName("main"), CommitHash("a" * 40)),
        "assert False",
    )
    fork.posted[4] = [
        IssueComment(WorkflowSettings().owner, "Seen again."),
        IssueComment(author, proof.comment()),
        IssueComment(WorkflowSettings().owner, "Still there."),
    ]
    return fork


def test_the_issue_s_proof_is_posted_on_the_new_one() -> None:
    fork = proven_issues(WorkflowSettings().owner)
    intake = IssueIntakeInMemory()

    issue_move(fork, intake).run()

    origin = ScratchGitHub.owned.issue_url(4)
    assert intake.comments == [(12, f"Proven on {origin}:\n\n{fork.posted[4][1].body}")]


def test_a_proof_somebody_else_posted_is_not_moved() -> None:
    intake = IssueIntakeInMemory()

    issue_move(proven_issues("somebody-else"), intake).run()

    assert intake.comments == []


def test_an_issue_is_opened_upstream_without_its_labels_or_move_command() -> None:
    ending = IssueUpstreamMove.ending(ScratchGitHub.owned, 4, ScratchGitHub.upstream)
    fork = fork_issues(ending.append_once("What happens."))
    intake = IssueIntakeInMemory()

    issue_move(fork, intake).run()

    assert intake.opened == [("A title", "What happens.", [])]


def test_a_bare_issue_number_keeps_naming_the_fork_s_issue_upstream() -> None:
    fork = fork_issues("Fails as in #3.")
    intake = IssueIntakeInMemory()

    issue_move(fork, intake).run()

    assert intake.opened[0][1] == f"Fails as in {ScratchGitHub.owned.full_name}#3."


def test_a_bare_issue_number_in_the_proof_keeps_naming_the_fork_s_issue() -> None:
    fork = proven_issues(WorkflowSettings().owner)
    proof = fork.posted[4][1]
    fork.posted[4][1] = replace(proof, body=f"{proof.body}\nSeen in #3.")
    intake = IssueIntakeInMemory()

    issue_move(fork, intake).run()

    assert intake.comments[0][1].endswith(f"Seen in {ScratchGitHub.owned.full_name}#3.")


def test_the_moved_issue_is_closed_on_the_fork_linking_the_new_one() -> None:
    fork = fork_issues()

    issue_move(fork, IssueIntakeInMemory()).run()

    assert fork.writes == [
        f"add_comment 4 Moved upstream: {ScratchGitHub.upstream.issue_url(12)}",
        f"close_issue 4 {IssueStateReason.NOT_PLANNED}",
    ]


@pytest.mark.parametrize(
    "move, error",
    [
        (
            lambda fork, intake: issue_move(fork, intake, run_by_a_session=True),
            PersonOnlyCommandError,
        ),
        (
            lambda fork, intake: issue_move(
                fork, intake, repository=ScratchGitHub.upstream
            ),
            ForeignRepositoryError,
        ),
        (
            lambda fork, intake: issue_move(fork, intake, forked_from=None),
            NotAForkError,
        ),
    ],
    ids=["session", "foreign", "no fork"],
)
def test_a_move_the_person_may_not_make_writes_nothing(
    move: Callable[[IssuesInMemory, IssueIntakeInMemory], IssueUpstreamMove],
    error: type[Exception],
) -> None:
    fork, intake = fork_issues(), IssueIntakeInMemory()

    with pytest.raises(error):
        move(fork, intake).run()

    assert (fork.writes, intake.opened) == ([], [])


def test_a_closed_issue_is_not_moved() -> None:
    fork = fork_issues()
    fork.open_issues[4] = replace(fork.open_issues[4], state=IssueState.CLOSED)
    intake = IssueIntakeInMemory()

    with pytest.raises(IssueNotMovableError):
        issue_move(fork, intake).run()

    assert intake.opened == []


def test_an_issue_for_an_upstream_with_templates_is_labelled_and_linked_to_them() -> (
    None
):
    fork = fork_issues()
    intake = IssueIntakeInMemory(["https://templates/bug.yml"])

    with pytest.raises(IssueTemplatesRequiredError):
        issue_move(fork, intake).run()

    assert (fork.open_issues[4].labels[-1], intake.opened) == (
        UpstreamLabel.TEMPLATE_REQUIRED,
        [],
    )
    assert "https://templates/bug.yml" in fork.posted[4][0].body


def test_an_issue_labelled_for_the_templates_already_is_not_linked_again() -> None:
    fork = fork_issues("What happens.", UpstreamLabel.TEMPLATE_REQUIRED)
    intake = IssueIntakeInMemory(["https://templates/bug.yml"])

    with pytest.raises(IssueTemplatesRequiredError):
        issue_move(fork, intake).run()

    assert fork.writes == []


def test_an_issue_following_the_templates_is_moved() -> None:
    fork = fork_issues()
    intake = IssueIntakeInMemory(["https://templates/bug.yml"])

    issue_move(fork, intake, follows_template=True).run()

    assert intake.opened == [("A title", "What happens.", [])]


def closing_pull_request(number: int) -> RestPullRequest:
    """:param number: The pull request.
    :return: It, open, its description closing issue 4."""
    body = ClosingKeyword.FIXES.reference(4)
    return replace(pull_request(number, "feature"), body=body)


def test_the_pull_requests_closing_the_issue_are_closed_once_the_person_agrees() -> (
    None
):
    fork = fork_issues()
    fork.pull_requests[7] = closing_pull_request(7)
    fork.pull_requests[8] = pull_request(8, "other")

    issue_move(fork, IssueIntakeInMemory(), PresetAnswer(agrees=True)).run()

    assert fork.closed_pull_requests == [7]


def test_an_issue_whose_closing_pull_requests_the_person_keeps_is_not_moved() -> None:
    fork = fork_issues()
    fork.pull_requests[7] = closing_pull_request(7)
    intake = IssueIntakeInMemory()
    answer = PresetAnswer(agrees=False)

    with pytest.raises(IssueNotMovableError):
        issue_move(fork, intake, answer).run()

    assert (len(answer.questions), intake.opened, fork.writes) == (1, [], [])


def test_an_issue_without_closing_pull_requests_asks_nothing() -> None:
    answer = PresetAnswer()

    issue_move(fork_issues(), IssueIntakeInMemory(), answer).run()

    assert answer.questions == []


def test_an_issue_naming_a_number_the_fork_lacks_is_not_moved() -> None:
    issue = replace(fork_issues().open_issues[4], body="Since #117 it reads twice.")
    fork = IssuesInMemory({4: issue}, unknown_numbers=frozenset({117}))
    intake = IssueIntakeInMemory()

    with pytest.raises(UnknownIssueNumbersError) as raised:
        issue_move(fork, intake).run()

    assert (raised.value.numbers, intake.opened, fork.writes) == ((117,), [], [])


def test_a_number_a_repository_that_is_no_fork_lacks_is_not_refused() -> None:
    board = IssuesInMemory(unknown_numbers=frozenset({1}))
    known = KnownIssueNumbers(ScratchGitHub.owned, board, ForkOf(None))

    assert known.refuse_unknown("The #1 reason") == "The #1 reason"
