"""
Tests for :mod:`github_workflow.own_pull_request`: the work branch's own pull request
labelled, and its review threads listed, replied to and resolved, without asking.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import pytest
from domain_model.git.revisions import BranchName, CommitHash
from domain_model.github.pull_request_models import UpstreamPullRequestSnapshot
from domain_model.github.readers import PullRequestSource
from domain_model.github.repository_client import ForkCommenter, RerunnableWorkflows
from domain_model.github.rest_models import RestPullRequest, Workflow, WorkflowRun
from domain_model.github.review_models import (
    Author,
    BranchPullRequest,
    Review,
    ReviewThread,
    ThreadComment,
)
from domain_model.github.review_writers import ReviewThreadWriter
from domain_model.github.vocabulary import (
    PullRequestState,
    ReviewState,
    WorkflowRunConclusion,
    WorkflowRunStatus,
)
from domain_model.repository import Repository

from github_workflow.exceptions import (
    ForeignReviewAddressError,
    ForwardedReadNotStarted,
    ForwardedReadUnavailable,
    NoOpenPullRequestError,
    NothingToLabelError,
    PersonOnlyLabelError,
    ReviewThreadNotFoundError,
    UnknownLabelError,
    UnknownUpstreamCommentError,
    UnpushedWorkError,
)
from github_workflow.own_pull_request import (
    FailedJobsRerun,
    PullRequestLabelling,
    ReviewAddressing,
    ReviewReply,
    ReviewResolution,
    ReviewThreadListing,
    WorkBranchPullRequest,
)
from github_workflow.policy import WritePolicy
from github_workflow.pull_request_overview import PullRequestLabel
from github_workflow.upstream import UpstreamLabel
from github_workflow.upstream_reviews import UpstreamReviewRequest, UpstreamReviews
from github_workflow.workflow_templates import ForwardedSubject

from .issues_in_memory import IssuesInMemory
from .pull_requests import pull_request
from .scratch_github import ForkOf, ScratchGitHub
from .test_work import PullRequestsFromBranchesInMemory, work  # noqa: F401

# %% the work branch's pull request


def own(work: WritePolicy, *opened) -> WorkBranchPullRequest:  # noqa: F811
    """
    :param work: The rules of a clone on the pushed work branch ``feature``.
    :param opened: The pull requests opened from its branches.
    :return: The work branch's own pull request, among them.
    """
    return WorkBranchPullRequest(work, PullRequestsFromBranchesInMemory(list(opened)))


def test_a_branch_without_an_open_pull_request_has_none_to_write_to(
    work: WritePolicy,  # noqa: F811
) -> None:
    closed = pull_request(3, "feature", state=PullRequestState.CLOSED)

    with pytest.raises(NoOpenPullRequestError):
        own(work, closed).find()


# %% labels


def build_labelled_board() -> IssuesInMemory:
    """
    :return: A board whose repository has the labels ``bug-fix`` and ``api-break``.
    """
    return IssuesInMemory({}, {"bug-fix", "api-break"})


def test_labels_the_repository_has_are_added_to_the_pull_request(
    work: WritePolicy,  # noqa: F811
) -> None:
    board = build_labelled_board()

    PullRequestLabelling(
        own(work, pull_request(3, "feature")), board, ("bug-fix",), ()
    ).run()

    assert board.writes == [f"add_labels 3 {['bug-fix']}"]


def test_a_label_the_repository_lacks_is_refused_before_anything_is_written(
    work: WritePolicy,  # noqa: F811
) -> None:
    board = build_labelled_board()

    with pytest.raises(UnknownLabelError):
        PullRequestLabelling(
            own(work, pull_request(3, "feature")), board, ("made-up",), ()
        ).run()

    assert board.writes == []


def test_only_labels_the_pull_request_carries_are_removed(
    work: WritePolicy,  # noqa: F811
) -> None:
    board = build_labelled_board()
    carrying = replace(pull_request(3, "feature"), labels=("api-break",))

    PullRequestLabelling(own(work, carrying), board, (), ("api-break", "bug-fix")).run()

    assert board.writes == ["remove_label 3 api-break"]


def test_labelling_nothing_is_refused(work: WritePolicy) -> None:  # noqa: F811
    board = build_labelled_board()

    with pytest.raises(NothingToLabelError):
        PullRequestLabelling(own(work, pull_request(3, "feature")), board, (), ()).run()


@pytest.mark.parametrize(
    "added, removed",
    [((PullRequestLabel.SHELVED,), ()), ((), (PullRequestLabel.SHELVED,))],
    ids=["shelving", "unshelving"],
)
def test_shelving_is_left_to_the_person(
    work: WritePolicy, added: tuple[str, ...], removed: tuple[str, ...]  # noqa: F811
) -> None:
    board = IssuesInMemory({}, {PullRequestLabel.SHELVED})
    carrying = replace(pull_request(3, "feature"), labels=removed)

    with pytest.raises(PersonOnlyLabelError):
        PullRequestLabelling(own(work, carrying), board, added, removed).run()

    assert board.writes == []


# %% checks


@dataclass(frozen=True)
class RerunRecordingWorkflows(RerunnableWorkflows):
    """
    The runs given, recording which are run again.
    """

    runs: list[WorkflowRun]
    """
    The runs on the branch.
    """

    rerun: list[int] = field(default_factory=list)
    """
    The identifiers of those run again.
    """

    def workflows(self) -> list[Workflow]:
        return []

    def branch_runs(self, branch: BranchName) -> list[WorkflowRun]:
        return self.runs

    def rerun_failed_jobs(self, run: WorkflowRun) -> None:
        self.rerun.append(run.identifier)


def build_run(
    identifier: int, commit: str, conclusion: WorkflowRunConclusion | None
) -> WorkflowRun:
    """
    :param identifier: The run.
    :param commit: The commit it is on.
    :param conclusion: How it ended, ``None`` while it is running.
    :return: The run.
    """
    status = (
        WorkflowRunStatus.IN_PROGRESS
        if conclusion is None
        else WorkflowRunStatus.COMPLETED
    )
    return WorkflowRun(
        identifier,
        "ci.yml",
        CommitHash(commit),
        status,
        conclusion,
        ScratchGitHub.owned.workflow_run_url(identifier),
    )


def test_only_the_failed_runs_on_the_latest_commit_are_run_again(
    work: WritePolicy,  # noqa: F811
) -> None:
    latest, earlier = "a" * 40, "b" * 40
    workflows = RerunRecordingWorkflows(
        [
            build_run(1, latest, WorkflowRunConclusion.FAILURE),
            build_run(2, latest, WorkflowRunConclusion.TIMED_OUT),
            build_run(3, latest, WorkflowRunConclusion.SUCCESS),
            build_run(4, latest, None),
            build_run(5, earlier, WorkflowRunConclusion.FAILURE),
        ]
    )

    FailedJobsRerun(
        own(work, pull_request(3, "feature", commit=latest)), workflows
    ).run()

    assert workflows.rerun == [1, 2]


# %% review threads


def thread(first: int, resolved: bool = False) -> ReviewThread:
    """
    :param first: The identifier of its first comment.
    :param resolved: Whether it is resolved.
    :return: A thread on ``src/module.py``.
    """
    comment = ThreadComment(
        database_identifier=first,
        author=Author("a-reviewer"),
        body=f"Comment {first}.\nMore.",
        created_at="2026-11-04T10:00:00Z",
        url=f"{ScratchGitHub.owned.pull_request_url(3)}#discussion_r{first}",
    )
    return ReviewThread(
        identifier=f"thread-{first}",
        is_resolved=resolved,
        is_outdated=False,
        path="src/module.py",
        line=first,
        comments=[comment],
    )


@dataclass(frozen=True)
class ThreadsInMemory(PullRequestSource):
    """
    Answers every pull request with the threads given.
    """

    threads: list[ReviewThread] = field(default_factory=list)
    """
    The threads.
    """

    def resolve_pull_request_number(self, branch: str) -> int:
        raise NotImplementedError

    def read_current_state(
        self, pull_request_number: int
    ) -> UpstreamPullRequestSnapshot:
        return UpstreamPullRequestSnapshot(
            pull_request_number, "A title", "https://pull", [], self.threads, None
        )

    def choose(self, branch: str, pull_requests: list[BranchPullRequest]) -> int:
        raise NotImplementedError


@dataclass(frozen=True)
class ThreadWriterInMemory(ReviewThreadWriter):
    """
    Records every reply and resolution.
    """

    written: list[str] = field(default_factory=list)
    """
    Every write, in order.
    """

    def reply(self, number: int, thread: ReviewThread, body: str) -> str:
        self.written.append(f"reply {number} {thread.identifier} {body}")
        return "https://reply"

    def resolve(self, number: int, thread: ReviewThread) -> None:
        self.written.append(f"resolve {number} {thread.identifier}")


def threads(*listed: ReviewThread) -> ThreadsInMemory:
    """:param listed: The threads.
    :return: A source answering with them."""
    return ThreadsInMemory(list(listed))


def writer() -> ThreadWriterInMemory:
    """:return: A writer recording what it writes."""
    return ThreadWriterInMemory(None, ScratchGitHub.owned)


"""
The repository the owner's was forked from.
"""


@dataclass(frozen=True)
class UpstreamReviewsInMemory(UpstreamReviews):
    """
    Answers every request with the threads and reviews given, keeping the requests.
    """

    threads: list[ReviewThread] = field(default_factory=list)
    """
    The upstream pull request's threads.
    """

    reviews: list[Review] = field(default_factory=list)
    """
    Its reviews.
    """

    requests: list[UpstreamReviewRequest] = field(default_factory=list)
    """
    Every request, in order.
    """

    def read(self, request: UpstreamReviewRequest) -> UpstreamPullRequestSnapshot:
        self.requests.append(request)
        return UpstreamPullRequestSnapshot(
            9,
            "A title",
            ScratchGitHub.upstream.pull_request_url(9),
            self.reviews,
            self.threads,
            None,
        )


def opened_upstream(number: int) -> RestPullRequest:
    """:param number: A pull request.
    :return: It from the work branch, labelled as opened upstream."""
    return replace(
        pull_request(number, "feature"), labels=(UpstreamLabel.OPENED_UPSTREAM,)
    )


def test_unresolved_threads_are_listed_first_by_their_first_comment(
    work: WritePolicy,  # noqa: F811
) -> None:
    listing = ReviewThreadListing(
        own(work, pull_request(3, "feature")),
        threads(thread(8, True), thread(9)),
        ForkOf(None),
        UpstreamReviewsInMemory(),
    )

    listed = listing.run().splitlines()

    assert [line.split()[0] for line in listed] == ["9", "8"]


def test_a_thread_without_visible_comments_is_listed_beside_the_others(
    work: WritePolicy,  # noqa: F811
) -> None:
    visible, hidden = thread(9), replace(thread(8), comments=[])
    listing = ReviewThreadListing(
        own(work, pull_request(3, "feature")),
        threads(visible, hidden),
        ForkOf(None),
        UpstreamReviewsInMemory(),
    )

    assert listing.run().splitlines() == [
        ReviewThreadListing.describe_thread(visible),
        ReviewThreadListing.describe_thread(hidden),
    ]


def test_an_upstream_thread_without_visible_comments_is_listed_without_address(
    work: WritePolicy,  # noqa: F811
) -> None:
    hidden = replace(thread(77), comments=[])
    listing = ReviewThreadListing(
        own(work, opened_upstream(3)),
        threads(),
        ForkOf(ScratchGitHub.upstream),
        UpstreamReviewsInMemory([hidden]),
    )

    assert listing.run().splitlines()[-1] == ReviewThreadListing.describe_thread(hidden)


def test_the_upstream_pull_request_s_reviews_and_threads_follow_with_addresses(
    work: WritePolicy,  # noqa: F811
) -> None:
    upstream_thread = thread(77)
    review = Review(
        Author("upstream-reviewer"),
        ReviewState.CHANGES_REQUESTED,
        "Rename it.\nPlease.",
        "",
    )
    upstream = UpstreamReviewsInMemory([upstream_thread], [review])
    listing = ReviewThreadListing(
        own(work, opened_upstream(3)),
        threads(thread(8)),
        ForkOf(ScratchGitHub.upstream),
        upstream,
    )

    listed = listing.run().splitlines()

    assert listed[1:] == [
        f"upstream {ScratchGitHub.upstream}#9 {ScratchGitHub.upstream.pull_request_url(9)}:",
        f"review by upstream-reviewer ({ReviewState.CHANGES_REQUESTED}): Rename it.",
        f"{ReviewThreadListing.describe_thread(upstream_thread)} "
        f"{upstream_thread.comments[0].url}",
    ]
    assert [(request.upstream, request.branch) for request in upstream.requests] == [
        (ScratchGitHub.upstream, "feature")
    ]


@dataclass(frozen=True)
class UpstreamUnreadable(UpstreamReviews):
    """
    Can never read the pull request opened upstream, for the reason given.
    """

    unavailable: ForwardedReadUnavailable
    """
    Why.
    """

    def read(
        self, request: UpstreamReviewRequest
    ) -> UpstreamPullRequestSnapshot | ForwardedReadUnavailable:
        return self.unavailable


def test_the_own_threads_are_listed_with_why_upstream_was_not_read(
    work: WritePolicy,  # noqa: F811
) -> None:
    unavailable = ForwardedReadNotStarted(
        ForwardedSubject.UPSTREAM_REVIEWS, ScratchGitHub.owned, 90.0
    )
    listing = ReviewThreadListing(
        own(work, opened_upstream(3)),
        threads(thread(8)),
        ForkOf(ScratchGitHub.upstream),
        UpstreamUnreadable(unavailable),
    )

    listed = listing.run().splitlines()

    assert listed == [
        ReviewThreadListing.describe_thread(thread(8)),
        unavailable.line(),
    ]


def test_a_pull_request_not_opened_upstream_reads_nothing_upstream(
    work: WritePolicy,  # noqa: F811
) -> None:
    upstream = UpstreamReviewsInMemory([thread(77)])

    ReviewThreadListing(
        own(work, pull_request(3, "feature")),
        threads(),
        ForkOf(ScratchGitHub.upstream),
        upstream,
    ).run()

    assert upstream.requests == []


@dataclass(frozen=True)
class ForkCommentsInMemory(ForkCommenter):
    """
    The owner's repository, forked from the repository given, recording every comment
    written.
    """

    forked_from: Repository | None
    """
    The upstream, ``None`` for a repository that is no fork.
    """

    comments: list[tuple[int, str]] = field(default_factory=list)
    """
    Each comment's pull request and text.
    """

    def upstream(self) -> Repository | None:
        return self.forked_from

    def add_comment(self, number: int, body: str) -> str:
        self.comments.append((number, body))
        return "https://comment"


def test_an_addressed_upstream_comment_is_linked_on_the_own_pull_request(
    work: WritePolicy,  # noqa: F811
) -> None:
    comments = ForkCommentsInMemory(ScratchGitHub.upstream)
    address = f"{ScratchGitHub.upstream.pull_request_url(9)}#discussion_r77"

    ReviewAddressing(
        own(work, opened_upstream(3)),
        comments,
        address,
        "Renamed it.",
        UpstreamReviewsInMemory(),
    ).run()

    assert comments.comments == [(3, f"Addressed upstream: {address}\n\nRenamed it.")]


def upstream_thread(first: int) -> ReviewThread:
    """
    :param first: The identifier of its first comment.
    :return: A thread on the upstream's pull request #9.
    """
    found = thread(first)
    url = f"{ScratchGitHub.upstream.pull_request_url(9)}#discussion_r{first}"
    return replace(found, comments=[replace(found.comments[0], url=url)])


def test_an_upstream_comment_is_addressed_by_the_number_review_list_shows(
    work: WritePolicy,  # noqa: F811
) -> None:
    comments = ForkCommentsInMemory(ScratchGitHub.upstream)
    commented = upstream_thread(77)

    ReviewAddressing(
        own(work, opened_upstream(3)),
        comments,
        str(commented.comments[0].database_identifier),
        "Renamed it.",
        UpstreamReviewsInMemory([commented]),
    ).run()

    assert comments.comments == [
        (3, f"Addressed upstream: {commented.comments[0].url}\n\nRenamed it.")
    ]


def test_a_number_no_upstream_comment_has_is_refused(
    work: WritePolicy,  # noqa: F811
) -> None:
    comments = ForkCommentsInMemory(ScratchGitHub.upstream)

    with pytest.raises(UnknownUpstreamCommentError):
        ReviewAddressing(
            own(work, opened_upstream(3)),
            comments,
            "78",
            "x",
            UpstreamReviewsInMemory([upstream_thread(77)]),
        ).run()

    assert comments.comments == []


@pytest.mark.parametrize(
    "forked_from, address",
    [
        (
            ScratchGitHub.upstream,
            "https://github.com/someone-else/project/pull/9#discussion_r77",
        ),
        (None, f"{ScratchGitHub.upstream.pull_request_url(9)}#discussion_r77"),
    ],
    ids=["another repository", "no fork"],
)
def test_an_address_not_upstream_is_refused(
    work: WritePolicy, forked_from: Repository | None, address: str  # noqa: F811
) -> None:
    comments = ForkCommentsInMemory(forked_from)

    with pytest.raises(ForeignReviewAddressError):
        ReviewAddressing(
            own(work, opened_upstream(3)),
            comments,
            address,
            "x",
            UpstreamReviewsInMemory(),
        ).run()

    assert comments.comments == []


def test_a_thread_is_replied_to_by_its_first_comment(
    work: WritePolicy,  # noqa: F811
) -> None:
    written = writer()

    ReviewReply(
        own(work, pull_request(3, "feature")), threads(thread(9)), written, 9, "Done."
    ).run()

    assert written.written == [f"reply 3 {thread(9).identifier} Done."]


def test_a_thread_the_pull_request_lacks_is_refused(
    work: WritePolicy,
) -> None:  # noqa: F811
    with pytest.raises(ReviewThreadNotFoundError):
        ReviewReply(
            own(work, pull_request(3, "feature")), threads(thread(9)), writer(), 7, "x"
        ).run()


def test_a_thread_is_resolved_once_the_branch_is_pushed(
    work: WritePolicy,  # noqa: F811
) -> None:
    written = writer()

    ReviewResolution(
        own(work, pull_request(3, "feature")), threads(thread(9)), written, 9
    ).run()

    assert written.written == [f"resolve 3 {thread(9).identifier}"]


def test_a_thread_is_not_resolved_while_its_fix_is_unpushed(
    work: WritePolicy,  # noqa: F811
) -> None:
    work.checkout.git.run("commit", "--quiet", "--allow-empty", "--message", "Fix")
    written = writer()

    with pytest.raises(UnpushedWorkError):
        ReviewResolution(
            own(work, pull_request(3, "feature")), threads(thread(9)), written, 9
        ).run()

    assert written.written == []


def test_a_resolved_thread_is_left_alone(work: WritePolicy) -> None:  # noqa: F811
    written = writer()

    ReviewResolution(
        own(work, pull_request(3, "feature")), threads(thread(9, True)), written, 9
    ).run()

    assert written.written == []


def test_a_review_s_address_is_listed_and_addressed_by_its_number(
    work: WritePolicy,  # noqa: F811
) -> None:
    address = f"{ScratchGitHub.upstream.pull_request_url(9)}#pullrequestreview-5"
    review = Review(
        Author("upstream-reviewer"),
        ReviewState.CHANGES_REQUESTED,
        "Rename it.",
        "",
        address,
    )
    upstream = UpstreamReviewsInMemory([], [review])
    comments = ForkCommentsInMemory(ScratchGitHub.upstream)
    own_one = own(work, opened_upstream(3))

    listed = ReviewThreadListing(
        own_one, threads(), ForkOf(ScratchGitHub.upstream), upstream
    ).run()
    ReviewAddressing(own_one, comments, "5", "Renamed it.", upstream).run()

    assert listed.endswith(address)
    assert comments.comments == [(3, f"Addressed upstream: {address}\n\nRenamed it.")]
