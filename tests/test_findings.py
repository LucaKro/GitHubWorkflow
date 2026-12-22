"""
Tests for :mod:`github_workflow.findings`: findings are filed or prioritized as
unreviewed with a priority, listed most urgent first, moved on only by the person's
accept, shelve or reject, proven by a test failing on the default branch, and worked on
in a draft only once accepted and proven.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from domain_model.github.closing_lines import ClosingLines
from domain_model.git.revisions import BranchName, BranchTip, CommitHash
from domain_model.github.issue_models import Issue, IssueComment
from domain_model.github.rest_models import RestPullRequest
from domain_model.github.stack_placement import StackPlacement
from domain_model.github.vocabulary import (
    ClosingKeyword,
    IssueState,
    IssueStateReason,
    PullRequestState,
)

from github_workflow.exceptions import (
    AlreadyInStageError,
    AlreadyProvenError,
    BrokenTestError,
    EmptyWhyError,
    FindingNotAcceptedError,
    FindingStillFailsError,
    FixNotMergedError,
    MissingProofError,
    NotAFindingError,
    NothingToEditError,
    PassingTestError,
    ProofNoLongerHoldsError,
    UnprovenFindingCloseError,
    WhyTooLongError,
)
from github_workflow.findings import (
    FindingFixRecording,
    UnaddressedFindings,
    ClosedBy,
    Evidence,
    FindingAcceptance,
    FindingChange,
    FindingClosing,
    FindingComment,
    FindingEdit,
    FindingExplanation,
    FindingFiling,
    FindingGroup,
    FindingLabel,
    FindingListing,
    FindingPrioritization,
    FindingProving,
    FindingRecheck,
    FindingRejection,
    FindingShelving,
    FindingsSummary,
    FindingStage,
    FindingUnproving,
    Priority,
    ProvenFindingFiling,
    SessionPullRequestClosing,
    WorkableFinding,
)
from github_workflow.policy import WritePolicy
from github_workflow.proofs import FindingTest, ProofAttempt, ProofOutcome
from github_workflow.report_lines import (
    Emphasis,
    Highlight,
    ReportLine,
    Tone,
)
from github_workflow.report_section import ReportGroup
from github_workflow.settings import WorkflowSettings
from github_workflow.pull_request_description import (
    AddressedIssueNumber,
    DescriptionChange,
    IssueRelation,
)
from github_workflow.work import (
    DescribedDraftOpening,
    DraftOpening,
    IssueLabel,
    PullRequestOpenedLabelling,
)
from github_workflow.why_it_matters import WhyItMattersSection

from .issues_in_memory import (
    IssuesInMemory,
    PresetOutcomeRunner,
    build_finding,
    finding_why_section,
    move_suggestion,
    labelled_board,
)
from .pull_requests import pull_request
from .repositories_by_owner import RepositoriesByOwner
from .scratch_github import ScratchGitHub
from .stacked_pull_requests import DraftsAndStacksInMemory
from .test_proofs import ProofDataset
from .test_work import EntriesInMemory, work

# %% proofs


def finding_test() -> FindingTest:
    """:return: A test showing a finding."""
    return FindingTest(
        Path("tests/test_finding.py"), ProofDataset.DOUBLING_SHOWN_WRONG.read_text()
    )


def runner(outcome: ProofOutcome) -> PresetOutcomeRunner:
    """:param outcome: How every test fares.
    :return: A runner answering every test so."""
    message = "" if outcome is ProofOutcome.PASSES else "assert False"
    return PresetOutcomeRunner(
        ProofAttempt(
            finding_test(),
            BranchTip("main", CommitHash("0123456789abcdef")),
            outcome,
            message,
        )
    )


def label_proven(issue: Issue) -> Issue:
    """:param issue: A finding.
    :return: It, labelled proven too."""
    return Issue(
        issue.number, issue.title, (*issue.labels, Evidence.PROVEN), issue.state
    )


def post_proof(board: IssuesInMemory, number: int, author: str) -> None:
    """
    Post the proof the failing runner makes on an issue.

    :param board: The board.
    :param number: The issue.
    :param author: Who posts it.
    """
    proof = runner(ProofOutcome.FAILS).outcome.proof()
    board.posted[number] = [IssueComment(author, proof.comment())]


# %% filing


def test_a_finding_is_filed_unreviewed_with_its_priority_and_every_label_created() -> (
    None
):
    board = IssuesInMemory()

    FindingFiling(
        board,
        "A title",
        "A body",
        finding_why_section(),
        Priority.HIGH,
        move_suggestion(),
    ).run()

    created = [f"create_label {label}" for label in FindingLabel.every_label]
    assert board.writes == created + [
        f"open_issue 1 {[FindingStage.UNREVIEWED, Priority.HIGH]}"
    ]


def test_labels_the_repository_has_are_not_created_again() -> None:
    board = IssuesInMemory(present_labels=set(FindingLabel.every_label))

    FindingFiling(
        board,
        "A title",
        "A body",
        finding_why_section(),
        Priority.LOW,
        move_suggestion(),
    ).run()

    assert board.writes == [f"open_issue 1 {[FindingStage.UNREVIEWED, Priority.LOW]}"]


def test_a_proven_finding_is_filed_unreviewed_and_proven_with_its_proof_posted() -> (
    None
):
    board = labelled_board()
    failing = runner(ProofOutcome.FAILS)

    ProvenFindingFiling(
        board,
        "A title",
        "A body",
        finding_why_section(),
        Priority.HIGH,
        move_suggestion(),
        finding_test(),
        failing,
    ).run()

    assert board.writes == [
        f"open_issue 1 {[FindingStage.UNREVIEWED, Priority.HIGH, Evidence.PROVEN]}",
        f"add_comment 1 {failing.outcome.proof().comment()}",
    ]


@pytest.mark.parametrize(
    "outcome, error",
    [(ProofOutcome.PASSES, PassingTestError), (ProofOutcome.BROKEN, BrokenTestError)],
)
def test_a_finding_whose_test_does_not_fail_is_not_filed(
    outcome: ProofOutcome, error: type[Exception]
) -> None:
    board = labelled_board()

    with pytest.raises(error):
        ProvenFindingFiling(
            board,
            "A title",
            "A body",
            finding_why_section(),
            Priority.HIGH,
            move_suggestion(),
            finding_test(),
            runner(outcome),
        ).run()

    assert board.writes == []


# %% filing on a fork


def test_a_finding_filed_on_a_fork_ends_with_the_move_command() -> None:
    board = labelled_board()
    suggestion = move_suggestion(ScratchGitHub.upstream)

    FindingFiling(
        board, "A title", "A body", finding_why_section(), Priority.LOW, suggestion
    ).run()

    assert board.writes[-1] == (
        f"set_issue_description 1 "
        f"{suggestion.append_once(finding_why_section().place_into_issue_text('A body'), 1)}"
    )


def test_a_finding_on_a_repository_that_is_no_fork_has_no_move_command() -> None:
    board = labelled_board()

    FindingFiling(
        board,
        "A title",
        "A body",
        finding_why_section(),
        Priority.LOW,
        move_suggestion(),
    ).run()

    assert board.descriptions[1] == finding_why_section().place_into_issue_text(
        "A body"
    )


def test_a_new_text_of_a_finding_on_a_fork_ends_with_the_move_command() -> None:
    board = IssuesInMemory({1: build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)})
    suggestion = move_suggestion(ScratchGitHub.upstream)

    FindingEdit(board, 1, None, "Corrected.", suggestion).run()

    assert board.writes == [
        f"set_issue_description 1 {suggestion.append_once('Corrected.', 1)}"
    ]


# %% why a finding matters


def test_a_finding_is_filed_with_its_why_after_its_text() -> None:
    board = labelled_board()

    FindingFiling(
        board,
        "A title",
        "A body",
        finding_why_section(),
        Priority.LOW,
        move_suggestion(),
    ).run()

    assert board.descriptions[1].startswith("A body")
    assert (
        WhyItMattersSection.from_marked_text(board.descriptions[1])
        == finding_why_section()
    )


def test_a_why_longer_than_a_why_may_be_is_refused() -> None:
    with pytest.raises(WhyTooLongError):
        WhyItMattersSection.from_text(
            "x" * (WhyItMattersSection.maximum_explanation_length + 1)
        )


def test_a_why_holding_no_text_is_refused() -> None:
    with pytest.raises(EmptyWhyError):
        WhyItMattersSection.from_text(" \n")


def test_a_why_placed_in_a_text_holding_one_replaces_it() -> None:
    body = finding_why_section().place_into_issue_text(
        WhyItMattersSection("The old reason.").place_into_issue_text("A body")
    )

    assert WhyItMattersSection.from_marked_text(body) == finding_why_section()
    assert body.count(WhyItMattersSection.workflow_section.start_marker) == 1


def test_a_finding_s_new_text_keeps_its_why() -> None:
    finding = build_finding(1, FindingStage.ACCEPTED, Priority.LOW)
    board = IssuesInMemory(
        {
            1: replace(
                finding,
                body=finding_why_section().place_into_issue_text("The old text."),
            )
        }
    )

    FindingEdit(board, 1, None, "The new text.", move_suggestion()).run()

    assert board.writes == [
        f"set_issue_description 1 {finding_why_section().place_into_issue_text('The new text.')}"
    ]


def test_explaining_a_finding_replaces_its_why_and_keeps_its_text() -> None:
    finding = build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)
    old = WhyItMattersSection("The old reason.").place_into_issue_text("The text.")
    board = IssuesInMemory({1: replace(finding, body=old)})

    FindingExplanation(board, 1, finding_why_section(), move_suggestion()).run()

    assert board.writes == [
        f"set_issue_description 1 {finding_why_section().place_into_issue_text('The text.')}"
    ]


def test_explaining_a_finding_on_a_fork_keeps_the_move_command_last() -> None:
    suggestion = move_suggestion(ScratchGitHub.upstream)
    finding = build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)
    old = suggestion.append_once(
        WhyItMattersSection("The old reason.").place_into_issue_text("The text."), 1
    )
    board = IssuesInMemory({1: replace(finding, body=old)})

    FindingExplanation(board, 1, finding_why_section(), suggestion).run()

    written = board.writes[0].removeprefix("set_issue_description 1 ")
    assert written.rstrip().endswith(suggestion.append_once("", 1).strip())
    assert WhyItMattersSection.from_marked_text(written) == finding_why_section()


def test_a_closed_finding_is_not_explained() -> None:
    board = IssuesInMemory(
        {1: Issue(1, "Finding 1", (FindingStage.INCORRECT,), IssueState.CLOSED)}
    )

    with pytest.raises(NotAFindingError):
        FindingExplanation(board, 1, finding_why_section(), move_suggestion()).run()

    assert board.writes == []


# %% prioritizing


def test_an_issue_without_a_stage_is_prioritized_as_an_unreviewed_finding() -> None:
    board = IssuesInMemory(
        {1: Issue(1, "An issue", ("bug",), IssueState.OPEN)},
        set(FindingLabel.every_label),
    )

    FindingPrioritization(board, 1, Priority.HIGH).run()

    assert board.writes == [f"add_labels 1 {[Priority.HIGH, FindingStage.UNREVIEWED]}"]


def test_a_new_priority_replaces_the_old_one_and_keeps_the_stage() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.ACCEPTED, Priority.LOW)},
        set(FindingLabel.every_label),
    )

    FindingPrioritization(board, 1, Priority.MEDIUM).run()

    assert board.writes == [
        f"add_labels 1 {[Priority.MEDIUM]}",
        f"remove_label 1 {Priority.LOW}",
    ]


def test_the_priority_a_finding_already_has_writes_nothing() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.UNREVIEWED, Priority.HIGH)},
        set(FindingLabel.every_label),
    )

    FindingPrioritization(board, 1, Priority.HIGH).run()

    assert board.writes == []


def test_prioritizing_creates_the_labels_the_repository_lacks() -> None:
    board = IssuesInMemory({1: Issue(1, "An issue", (), IssueState.OPEN)})

    FindingPrioritization(board, 1, Priority.LOW).run()

    created = [f"create_label {label}" for label in FindingLabel.every_label]
    assert board.writes == created + [
        f"add_labels 1 {[Priority.LOW, FindingStage.UNREVIEWED]}"
    ]


# %% listing


def accepted_on_github(issue: Issue) -> Issue:
    """:param issue: An unreviewed finding.
    :return: It, as the person leaves it by picking the accepted label on GitHub, the
        unreviewed label still on it."""
    return Issue(
        issue.number,
        issue.title,
        (*issue.labels, FindingStage.ACCEPTED),
        issue.state,
    )


def test_a_stage_the_person_picked_outranks_unreviewed() -> None:
    issue = accepted_on_github(build_finding(1, FindingStage.UNREVIEWED, Priority.HIGH))

    assert FindingStage.from_issue(issue) is FindingStage.ACCEPTED


@pytest.mark.parametrize(
    "picked, counted",
    [
        ((FindingStage.ACCEPTED, FindingStage.SHELVED), FindingStage.SHELVED),
        ((FindingStage.ACCEPTED, FindingStage.INCORRECT), FindingStage.INCORRECT),
        ((FindingStage.SHELVED, FindingStage.INCORRECT), FindingStage.INCORRECT),
    ],
    ids=["shelved over accepted", "incorrect over accepted", "incorrect over shelved"],
)
def test_of_two_stages_the_person_picked_the_more_cautious_counts(
    picked: tuple[FindingStage, FindingStage], counted: FindingStage
) -> None:
    issue = Issue(1, "Finding 1", (*picked, Priority.HIGH), IssueState.OPEN)

    assert FindingStage.from_issue(issue) is counted


def test_a_finding_accepted_on_github_is_listed_once_as_accepted() -> None:
    unreviewed = build_finding(1, FindingStage.UNREVIEWED, Priority.HIGH)
    board = IssuesInMemory({1: accepted_on_github(unreviewed)})

    listed = FindingListing(board, ScratchGitHub.owned).run().splitlines()

    assert listed == [
        f"{Priority.describe_finding(unreviewed, ScratchGitHub.owned)} ({FindingStage.ACCEPTED})"
    ]


def test_a_finding_accepted_on_github_is_summed_up_once_as_accepted() -> None:
    accepted = accepted_on_github(
        build_finding(1, FindingStage.UNREVIEWED, Priority.HIGH)
    )
    board = IssuesInMemory({1: accepted})

    lines = FindingsSummary(board, ScratchGitHub.owned).lines()

    assert lines == list_group_lines(FindingGroup.TO_PROVE, [accepted], Tone.NEWS)


def test_findings_are_listed_unreviewed_first_and_most_urgent_first() -> None:
    board = IssuesInMemory(
        {
            1: build_finding(1, FindingStage.ACCEPTED, Priority.CRITICAL),
            2: build_finding(2, FindingStage.UNREVIEWED, Priority.LOW),
            3: build_finding(3, FindingStage.UNREVIEWED, Priority.CRITICAL),
        }
    )

    listed = FindingListing(board, ScratchGitHub.owned).run().splitlines()

    assert [line.split()[0] for line in listed] == [
        ScratchGitHub.owned.issue_link(number) for number in (3, 2, 1)
    ]


def test_shelved_findings_are_listed_after_the_accepted() -> None:
    board = IssuesInMemory(
        {
            1: build_finding(1, FindingStage.SHELVED, Priority.CRITICAL),
            2: build_finding(2, FindingStage.ACCEPTED, Priority.LOW),
        }
    )

    listed = FindingListing(board, ScratchGitHub.owned).run().splitlines()

    assert [line.split()[0] for line in listed] == [
        ScratchGitHub.owned.issue_link(number) for number in (2, 1)
    ]


def test_a_listed_finding_shows_its_evidence() -> None:
    board = IssuesInMemory(
        {1: label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.LOW))}
    )

    listed = FindingListing(board, ScratchGitHub.owned).run()

    assert listed.endswith(f"({FindingStage.ACCEPTED}, {Evidence.PROVEN})")


# %% the person's decisions


def test_an_accepted_finding_keeps_its_priority() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.UNREVIEWED, Priority.MEDIUM)},
        set(FindingLabel.every_label),
    )

    FindingAcceptance(board, 1).run()

    assert board.writes == [
        f"add_labels 1 {[FindingStage.ACCEPTED]}",
        f"remove_label 1 {FindingStage.UNREVIEWED}",
    ]


def test_a_shelved_finding_can_be_accepted() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.SHELVED, Priority.MEDIUM)},
        set(FindingLabel.every_label),
    )

    FindingAcceptance(board, 1).run()

    assert board.writes == [
        f"add_labels 1 {[FindingStage.ACCEPTED]}",
        f"remove_label 1 {FindingStage.SHELVED}",
    ]


def test_accepting_what_is_no_unreviewed_finding_is_refused() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.ACCEPTED, Priority.MEDIUM)}
    )

    with pytest.raises(NotAFindingError):
        FindingAcceptance(board, 1).run()

    assert board.writes == []


def test_a_shelved_finding_stays_open_with_its_priority() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.ACCEPTED, Priority.HIGH)},
        set(FindingLabel.every_label),
    )

    FindingShelving(board, 1).run()

    assert board.writes == [
        f"add_labels 1 {[FindingStage.SHELVED]}",
        f"remove_label 1 {FindingStage.ACCEPTED}",
    ]


@pytest.mark.parametrize(
    "change, stage",
    [
        (FindingAcceptance, FindingStage.ACCEPTED),
        (FindingShelving, FindingStage.SHELVED),
    ],
    ids=["accepting", "shelving"],
)
def test_a_finding_in_the_stage_asked_for_is_refused_as_there_already(
    change: type[FindingChange], stage: FindingStage
) -> None:
    board = labelled_board(build_finding(94, stage, Priority.LOW))

    with pytest.raises(AlreadyInStageError) as refusal:
        change(board, 94).run()

    assert (refusal.value.stage, board.writes) == (stage, [])


def test_shelving_what_is_no_finding_is_refused() -> None:
    board = IssuesInMemory({1: Issue(1, "An issue", ("bug",), IssueState.OPEN)})

    with pytest.raises(NotAFindingError):
        FindingShelving(board, 1).run()

    assert board.writes == []


def test_a_rejected_finding_is_marked_incorrect_and_closed_with_its_reason() -> None:
    board = IssuesInMemory(
        {1: build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)},
        set(FindingLabel.every_label),
    )

    FindingRejection(board, 1, "Intended behaviour").run()

    assert board.writes == [
        f"add_labels 1 {[FindingStage.INCORRECT]}",
        f"remove_label 1 {FindingStage.UNREVIEWED}",
        "add_comment 1 Rejected: Intended behaviour",
        f"close_issue 1 {IssueStateReason.NOT_PLANNED}",
    ]


def test_rejecting_a_closed_finding_is_refused() -> None:
    board = IssuesInMemory(
        {1: Issue(1, "Finding 1", (FindingStage.ACCEPTED,), IssueState.CLOSED)}
    )

    with pytest.raises(NotAFindingError):
        FindingRejection(board, 1, "Done already").run()

    assert board.writes == []


# %% closing a fixed finding


def fix(
    merged: bool = True, base: str = RepositoriesByOwner.default_branch
) -> RestPullRequest:
    """
    :param merged: Whether it is merged.
    :param base: The branch it targets.
    :return: Pull request 157, named as a finding's fix.
    """
    state = PullRequestState.CLOSED if merged else PullRequestState.OPEN
    opened = pull_request(157, "fix", state=state, base=base)
    return replace(opened, merged=merged)


def build_closing(
    board: IssuesInMemory,
    settings: WorkflowSettings,
    outcome: ProofOutcome = ProofOutcome.PASSES,
    fixed_by: RestPullRequest | None = None,
) -> FindingClosing:
    """
    :param board: The findings, given the pull request named as the fix.
    :param settings: The workflow's settings.
    :param outcome: How the proof test fares on the default branch now.
    :param fixed_by: The pull request named as the fix, merged into the default branch
        when ``None``.
    :return: The closing of finding 1 as fixed by that pull request.
    """
    named = fix() if fixed_by is None else fixed_by
    board.pull_requests[named.number] = named
    return FindingClosing(
        board,
        1,
        runner(outcome),
        [settings.owner],
        RepositoriesByOwner.default_branch,
        named.number,
        EntriesInMemory(),
    )


def proven_accepted(settings: WorkflowSettings) -> IssuesInMemory:
    """
    :param settings: The workflow's settings.
    :return: A board with finding 1 accepted, proven, and its proof posted.
    """
    board = labelled_board(
        label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 1, settings.owner)
    return board


def test_a_fixed_finding_is_closed_as_completed_and_marked_as_a_session_s(
    settings: WorkflowSettings,
) -> None:
    board = proven_accepted(settings)

    build_closing(board, settings).run()

    assert [write.split()[0] for write in board.writes] == [
        "add_labels",
        "add_comment",
        "close_issue",
    ]
    assert board.writes[0] == f"add_labels 1 {[ClosedBy.SESSION]}"
    assert "#157" in board.writes[1]
    assert board.writes[2] == f"close_issue 1 {IssueStateReason.COMPLETED}"


def test_a_fixed_finding_s_close_is_entered_in_the_session_log(
    settings: WorkflowSettings,
) -> None:
    step = build_closing(proven_accepted(settings), settings)

    step.run()

    [entry] = step.log.entries
    assert f"finding #{step.number}" in entry
    assert f"#{step.fixed_by}" in entry


@pytest.mark.parametrize(
    "fixed_by",
    [fix(merged=False), fix(base="another-branch")],
    ids=["not merged", "merged elsewhere"],
)
def test_a_fix_not_merged_into_the_default_branch_closes_nothing(
    settings: WorkflowSettings, fixed_by: RestPullRequest
) -> None:
    board = proven_accepted(settings)

    with pytest.raises(FixNotMergedError):
        build_closing(board, settings, fixed_by=fixed_by).run()

    assert board.writes == []


@pytest.mark.parametrize(
    "outcome, error",
    [
        (ProofOutcome.FAILS, FindingStillFailsError),
        (ProofOutcome.BROKEN, BrokenTestError),
    ],
    ids=["still fails", "broken"],
)
def test_a_finding_whose_proof_does_not_pass_stays_open(
    settings: WorkflowSettings, outcome: ProofOutcome, error: type[Exception]
) -> None:
    board = proven_accepted(settings)

    with pytest.raises(error):
        build_closing(board, settings, outcome).run()

    assert board.writes == []


def test_an_unproven_finding_is_left_to_the_person(settings: WorkflowSettings) -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))

    with pytest.raises(UnprovenFindingCloseError):
        build_closing(board, settings).run()

    assert board.writes == []


@pytest.mark.parametrize("stage", [FindingStage.UNREVIEWED, FindingStage.SHELVED])
def test_a_finding_the_person_has_not_accepted_is_not_closed(
    settings: WorkflowSettings, stage: FindingStage
) -> None:
    board = labelled_board(label_proven(build_finding(1, stage, Priority.HIGH)))
    post_proof(board, 1, settings.owner)

    with pytest.raises(FindingNotAcceptedError):
        build_closing(board, settings).run()

    assert board.writes == []


# %% closing a session's own pull requests


def session_closing(
    board: IssuesInMemory, log: EntriesInMemory, description: str = "A body"
) -> SessionPullRequestClosing:
    """
    :param board: The issues and labels, given pull request #3.
    :param log: The session log.
    :param description: The description of pull request #3.
    :return: Closes pull request #3 as a session's.
    """
    board.pull_requests[3] = replace(pull_request(3, "branch-3"), body=description)
    return SessionPullRequestClosing(board, log)


@pytest.mark.parametrize("labelled", [True, False], ids=["label there", "label made"])
def test_a_session_s_pull_request_is_closed_marked_and_explained(
    labelled: bool,
) -> None:
    board = labelled_board() if labelled else IssuesInMemory({})
    session_closing(board, EntriesInMemory()).retire(3, "Replaced by #5.")

    made = [] if labelled else [f"create_label {ClosedBy.SESSION}"]
    assert board.writes == [
        *made,
        f"add_labels 3 {[ClosedBy.SESSION]}",
        "add_comment 3 Replaced by #5. Closed by a session on its own.",
    ]
    assert board.closed_pull_requests == [3]


def test_a_session_s_pull_request_close_is_entered_in_the_session_log() -> None:
    board = labelled_board()
    log = EntriesInMemory()

    session_closing(board, log).retire(3, "Replaced by #5.")

    [entry] = log.entries
    assert "#3" in entry
    assert "Replaced by #5." in entry


def test_the_issues_a_closed_pull_request_closes_lose_the_open_pull_request_label() -> (
    None
):
    fixed = build_finding(7, FindingStage.ACCEPTED, Priority.HIGH)
    board = IssuesInMemory(
        {7: replace(fixed, labels=(*fixed.labels, IssueLabel.PULL_REQUEST_OPENED))}
    )

    session_closing(
        board,
        EntriesInMemory(),
        f"A body\n\n{ClosingKeyword.FIXES.reference(7)}",
    ).retire(3, "Discarded.")

    assert IssueLabel.PULL_REQUEST_OPENED not in board.issue(7).labels


# %% commenting and editing


def test_a_finding_is_commented_on() -> None:
    board = IssuesInMemory({1: build_finding(1, FindingStage.ACCEPTED, Priority.HIGH)})

    FindingComment(board, 1, "Found a second instance.").run()

    assert board.writes == ["add_comment 1 Found a second instance."]


def test_a_finding_s_title_and_text_are_rewritten() -> None:
    board = IssuesInMemory({1: build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)})

    FindingEdit(
        board, 1, "A sharper title", "What was found, corrected.", move_suggestion()
    ).run()

    assert board.writes == [
        "set_issue_title 1 A sharper title",
        "set_issue_description 1 What was found, corrected.",
    ]


def test_only_what_is_given_is_rewritten() -> None:
    board = IssuesInMemory({1: build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)})

    FindingEdit(board, 1, None, "What was found, corrected.", move_suggestion()).run()

    assert board.writes == ["set_issue_description 1 What was found, corrected."]


def test_an_edit_changing_nothing_is_refused() -> None:
    board = IssuesInMemory({1: build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)})

    with pytest.raises(NothingToEditError):
        FindingEdit(board, 1, None, None, move_suggestion()).run()

    assert board.writes == []


def test_a_closed_finding_is_not_edited() -> None:
    board = IssuesInMemory(
        {1: Issue(1, "Finding 1", (FindingStage.INCORRECT,), IssueState.CLOSED)}
    )

    with pytest.raises(NotAFindingError):
        FindingEdit(board, 1, "A title", None, move_suggestion()).run()

    assert board.writes == []


def test_a_closed_finding_takes_a_correction() -> None:
    board = IssuesInMemory(
        {1: Issue(1, "Finding 1", (FindingStage.ACCEPTED,), IssueState.CLOSED)}
    )

    FindingComment(board, 1, "A correction").run()

    assert board.writes == ["add_comment 1 A correction"]


def test_an_issue_that_is_no_finding_is_not_commented_on() -> None:
    board = IssuesInMemory({1: Issue(1, "An issue", ("bug",), IssueState.OPEN)})

    with pytest.raises(NotAFindingError):
        FindingComment(board, 1, "More").run()

    assert board.writes == []


# %% proving


def test_proving_posts_the_proof_and_labels_the_finding_proven() -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    failing = runner(ProofOutcome.FAILS)

    FindingProving(board, 1, finding_test(), failing).run()

    assert board.writes == [
        f"add_comment 1 {failing.outcome.proof().comment()}",
        f"add_labels 1 {[Evidence.PROVEN]}",
    ]


def test_proving_an_unproven_finding_replaces_the_label() -> None:
    unproven = build_finding(1, FindingStage.UNREVIEWED, Priority.LOW)
    board = labelled_board(
        Issue(1, unproven.title, (*unproven.labels, Evidence.UNPROVEN), IssueState.OPEN)
    )
    failing = runner(ProofOutcome.FAILS)

    FindingProving(board, 1, finding_test(), failing).run()

    assert board.writes[1:] == [
        f"add_labels 1 {[Evidence.PROVEN]}",
        f"remove_label 1 {Evidence.UNPROVEN}",
    ]


def test_proving_with_a_test_that_does_not_fail_writes_nothing() -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))

    with pytest.raises(PassingTestError):
        FindingProving(board, 1, finding_test(), runner(ProofOutcome.PASSES)).run()

    assert board.writes == []


def test_proving_a_rejected_finding_is_refused_before_its_test_runs() -> None:
    rejected = build_finding(1, FindingStage.INCORRECT, Priority.HIGH)
    board = labelled_board(Issue(1, rejected.title, rejected.labels, IssueState.CLOSED))
    failing = runner(ProofOutcome.FAILS)

    with pytest.raises(NotAFindingError):
        FindingProving(board, 1, finding_test(), failing).run()

    assert failing.ran == []


def test_an_unprovable_finding_is_labelled_unproven_with_the_reason() -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))

    FindingUnproving(board, 1, "Needs a live server").run()

    assert board.writes == [
        "add_comment 1 Unproven: Needs a live server",
        f"add_labels 1 {[Evidence.UNPROVEN]}",
    ]


def test_a_proven_finding_cannot_be_marked_unproven() -> None:
    board = labelled_board(
        label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    )

    with pytest.raises(AlreadyProvenError):
        FindingUnproving(board, 1, "Needs a live server").run()

    assert board.writes == []


# %% rechecking


def test_a_recheck_runs_the_posted_test_again_and_writes_nothing(
    settings: WorkflowSettings,
) -> None:
    board = labelled_board(
        label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 1, settings.owner)
    failing = runner(ProofOutcome.FAILS)

    FindingRecheck(board, failing, [settings.owner], 1).run()

    assert (failing.ran, board.writes) == ([finding_test()], [])


def test_a_proof_whose_test_no_longer_fails_is_reported(
    settings: WorkflowSettings,
) -> None:
    board = labelled_board(
        label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 1, settings.owner)

    with pytest.raises(ProofNoLongerHoldsError):
        FindingRecheck(board, runner(ProofOutcome.PASSES), [settings.owner], 1).run()


def test_a_recheck_whose_test_never_ran_reports_it_broken(
    settings: WorkflowSettings,
) -> None:
    board = labelled_board(
        label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 1, settings.owner)

    with pytest.raises(BrokenTestError):
        FindingRecheck(board, runner(ProofOutcome.BROKEN), [settings.owner], 1).run()


def test_a_finding_labelled_proven_without_a_posted_proof_cannot_be_rechecked(
    settings: WorkflowSettings,
) -> None:
    board = labelled_board(
        label_proven(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    )

    with pytest.raises(MissingProofError):
        FindingRecheck(board, runner(ProofOutcome.FAILS), [settings.owner], 1).run()


def test_a_posted_proof_on_a_finding_not_labelled_proven_is_not_rechecked(
    settings: WorkflowSettings,
) -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.HIGH))
    post_proof(board, 1, settings.owner)

    with pytest.raises(MissingProofError):
        FindingRecheck(board, runner(ProofOutcome.FAILS), [settings.owner], 1).run()


# %% working on a finding


@dataclass(frozen=True)
class DescribedDraftsInMemory(DraftsAndStacksInMemory):
    """
    The stand-in, also keeping each draft's description.
    """

    descriptions: dict[int, str] = field(default_factory=dict)
    """
    Each draft's description, by number.
    """

    def open_draft(
        self, head: BranchName, base: BranchName, title: str, body: str
    ) -> int:
        number = super().open_draft(head, base, title, body)
        self.descriptions[number] = body
        return number


def draft_for_finding(
    work: WritePolicy,
    github: DescribedDraftsInMemory,
    board: IssuesInMemory,
    outcome: ProofOutcome,
    settings: WorkflowSettings,
) -> DescribedDraftOpening:
    """
    :param work: The rules of a checkout on a pushed work branch.
    :param github: The pull requests.
    :param board: The issues, finding #7 among them.
    :param outcome: How the finding's test fares when run again.
    :param settings: Whose proofs count.
    :return: The step opening a draft fixing finding #7.
    """
    return DescribedDraftOpening(
        DraftOpening(
            work,
            github,
            StackPlacement(github),
            PullRequestOpenedLabelling(board),
            "A title",
            "",
        ),
        DescriptionChange(
            change_details="A body",
            added_issues=(AddressedIssueNumber(7, IssueRelation.FIXES),),
        ),
        (WorkableFinding(FindingRecheck(board, runner(outcome), [settings.owner], 7)),),
    )


def test_a_draft_for_an_accepted_proven_finding_closes_it_when_merged(
    work: WritePolicy, settings: WorkflowSettings
) -> None:
    board = labelled_board(
        label_proven(build_finding(7, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 7, settings.owner)
    github = DescribedDraftsInMemory({})

    draft_for_finding(work, github, board, ProofOutcome.FAILS, settings).run()

    assert ClosingLines(github.descriptions[1]).issues() == [7]


def test_the_finding_a_draft_closes_is_labelled_as_having_a_pull_request(
    work: WritePolicy, settings: WorkflowSettings
) -> None:
    board = labelled_board(
        label_proven(build_finding(7, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 7, settings.owner)

    draft_for_finding(
        work, DescribedDraftsInMemory({}), board, ProofOutcome.FAILS, settings
    ).run()

    assert IssueLabel.PULL_REQUEST_OPENED in board.issue(7).labels


def test_a_draft_for_a_finding_accepted_on_github_is_opened(
    work: WritePolicy, settings: WorkflowSettings
) -> None:
    """
    Picking the accepted label on GitHub leaves the unreviewed one on, without the label
    workflow to remove it.
    """
    board = labelled_board(
        label_proven(
            accepted_on_github(build_finding(7, FindingStage.UNREVIEWED, Priority.HIGH))
        )
    )
    post_proof(board, 7, settings.owner)
    github = DescribedDraftsInMemory({})

    draft_for_finding(work, github, board, ProofOutcome.FAILS, settings).run()

    assert ClosingLines(github.descriptions[1]).issues() == [7]


def test_a_draft_for_a_finding_the_person_has_not_accepted_is_refused(
    work: WritePolicy, settings: WorkflowSettings
) -> None:
    board = labelled_board(
        label_proven(build_finding(7, FindingStage.UNREVIEWED, Priority.HIGH))
    )
    post_proof(board, 7, settings.owner)
    github = DescribedDraftsInMemory({})

    with pytest.raises(FindingNotAcceptedError):
        draft_for_finding(work, github, board, ProofOutcome.FAILS, settings).run()

    assert github.writes == []


def test_a_draft_for_an_unproven_finding_is_refused(
    work: WritePolicy, settings: WorkflowSettings
) -> None:
    board = labelled_board(build_finding(7, FindingStage.ACCEPTED, Priority.HIGH))
    github = DescribedDraftsInMemory({})

    with pytest.raises(MissingProofError):
        draft_for_finding(work, github, board, ProofOutcome.FAILS, settings).run()

    assert github.writes == []


def test_a_draft_for_a_finding_whose_test_now_passes_is_refused(
    work: WritePolicy, settings: WorkflowSettings
) -> None:
    board = labelled_board(
        label_proven(build_finding(7, FindingStage.ACCEPTED, Priority.HIGH))
    )
    post_proof(board, 7, settings.owner)
    github = DescribedDraftsInMemory({})

    with pytest.raises(ProofNoLongerHoldsError):
        draft_for_finding(work, github, board, ProofOutcome.PASSES, settings).run()

    assert github.writes == []


# %% the section


def label_unproven(issue: Issue) -> Issue:
    """:param issue: A finding.
    :return: It, labelled as no failing test could be written for it."""
    return Issue(
        issue.number, issue.title, (*issue.labels, Evidence.UNPROVEN), issue.state
    )


def list_group_lines(
    group: FindingGroup, issues: list[Issue], tone: Tone
) -> list[ReportLine]:
    """
    :param group: A group of findings.
    :param issues: The findings in it, in the order listed.
    :param tone: How they stand out.
    :return: The group's lines.
    """
    items = [
        ReportLine(
            Priority.describe_finding(issue, ScratchGitHub.owned),
            tone,
            emphases=Priority.emphases(issue),
        )
        for issue in issues
    ]
    return ReportGroup(group, items).lines()


def test_the_summary_names_each_finding_in_its_group_most_urgent_first() -> None:
    issues = {
        1: build_finding(1, FindingStage.UNREVIEWED, Priority.LOW),
        2: build_finding(2, FindingStage.UNREVIEWED, Priority.CRITICAL),
        3: label_proven(build_finding(3, FindingStage.ACCEPTED, Priority.HIGH)),
        4: build_finding(4, FindingStage.ACCEPTED, Priority.MEDIUM),
        5: label_unproven(build_finding(5, FindingStage.ACCEPTED, Priority.LOW)),
    }

    lines = FindingsSummary(IssuesInMemory(issues), ScratchGitHub.owned).lines()

    assert lines == [
        *list_group_lines(FindingGroup.UNREVIEWED, [issues[2], issues[1]], Tone.ACTION),
        *list_group_lines(FindingGroup.PROVEN, [issues[3]], Tone.NEWS),
        *list_group_lines(FindingGroup.TO_PROVE, [issues[4]], Tone.NEWS),
        *list_group_lines(FindingGroup.UNPROVABLE, [issues[5]], Tone.NEWS),
    ]


@pytest.mark.parametrize("priority", list(Priority))
def test_a_finding_s_priority_tag_is_shown_in_its_priority_s_style(
    priority: Priority,
) -> None:
    issue = build_finding(1, FindingStage.UNREVIEWED, priority)

    assert Priority.emphases(issue) == (
        Emphasis(f"[{priority.level}]", Highlight[priority._name_]),
    )


def test_the_summary_leaves_shelved_findings_out() -> None:
    board = IssuesInMemory({1: build_finding(1, FindingStage.SHELVED, Priority.HIGH)})

    assert FindingsSummary(board, ScratchGitHub.owned).lines() == []


def test_a_repository_without_findings_says_nothing() -> None:
    assert FindingsSummary(IssuesInMemory(), ScratchGitHub.owned).lines() == []


# %% closing on the person's word


def build_fix_recording(
    board: IssuesInMemory, fixed_by: RestPullRequest
) -> FindingFixRecording:
    """
    :param board: The findings, given the pull request named as the fix.
    :param fixed_by: The pull request named as the fix.
    :return: The closing of finding 1 on the person's word.
    """
    board.pull_requests[fixed_by.number] = fixed_by
    return FindingFixRecording(
        board,
        1,
        RepositoriesByOwner.default_branch,
        fixed_by.number,
        EntriesInMemory(),
    )


def test_a_finding_without_a_proof_is_closed_on_the_person_s_word() -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.LOW))

    build_fix_recording(board, fix()).run()

    assert board.writes[-1] == f"close_issue 1 {IssueStateReason.COMPLETED}"


def test_a_finding_whose_fix_is_not_merged_stays_open() -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.LOW))

    with pytest.raises(FixNotMergedError):
        build_fix_recording(board, fix(merged=False)).run()

    assert board.writes == []


# %% findings a description names without addressing them


def test_an_accepted_finding_only_named_is_remarked_on() -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.LOW))
    findings = UnaddressedFindings(board, ScratchGitHub.owned)
    named = f"Addresses {ScratchGitHub.owned}#1"

    assert "#1" in findings.remark_on(named, [])


@pytest.mark.parametrize(
    ("description", "addressed"),
    [("Addresses #1", [1]), ("Changes nothing named", []), ("After #2", [])],
)
def test_a_description_leaving_no_accepted_finding_open_is_not_remarked_on(
    description: str, addressed: list[int]
) -> None:
    board = labelled_board(build_finding(1, FindingStage.ACCEPTED, Priority.LOW))
    findings = UnaddressedFindings(board, ScratchGitHub.owned)

    assert findings.remark_on(description, addressed) is None
