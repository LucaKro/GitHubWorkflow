"""
The files the tests read their payloads from, each named once.
"""

from __future__ import annotations

from pathlib import Path

from domain_model.locations import PathEnumeration


class DatasetLocation(PathEnumeration):
    """
    The recorded GitHub payloads the tests parse.
    """

    DIRECTORY = Path(__file__).parent
    """
    The directory holding every payload.
    """

    REST_PULL_REQUEST_MERGED = DIRECTORY / "rest-pull-request-merged.json"
    """
    A pull request as REST describes it once merged: closed, with a merge time.
    """

    REST_PULL_REQUEST_CLOSED_UNMERGED = (
        DIRECTORY / "rest-pull-request-closed-unmerged.json"
    )
    """
    A pull request as REST describes it once closed without merging.
    """

    RELATIVE_REFERENCES = DIRECTORY / "issue_references" / "relative.md"
    """
    Markdown naming issues of its own repository by bare number, in text, links, code
    and an HTML comment.
    """

    QUALIFIED_REFERENCES = DIRECTORY / "issue_references" / "qualified.md"
    """
    The same Markdown with each bare number in its text and links naming the repository
    too.
    """

    ISSUE_LABELLED = DIRECTORY / "events" / "issue_labelled.json"
    """
    The ``issues`` event of a label added to an issue.
    """

    STACK_CREATED = DIRECTORY / "stacks" / "create.json"
    """
    A stack of two pull requests, as creating it answered.
    """

    STACK_GROWN = DIRECTORY / "stacks" / "add.json"
    """
    The same stack with a third pull request put on top, as adding it answered.
    """

    STACK_READ = DIRECTORY / "stacks" / "get.json"
    """
    The same stack, read by its number.
    """

    STACKS_HOLDING_A_PULL_REQUEST = DIRECTORY / "stacks" / "find.json"
    """
    The stacks holding the stack's middle pull request: the stack itself.
    """

    STACKS_HOLDING_NOTHING = DIRECTORY / "stacks" / "find-none.json"
    """
    The stacks holding a pull request no stack holds: none.
    """

    STACKS_LISTED = DIRECTORY / "stacks" / "list.json"
    """
    Every stack in the repository, one page.
    """

    STACK_WITH_ITS_BOTTOM_MERGED = DIRECTORY / "stacks" / "find-bottom-merged.json"
    """
    The stack found by pull request, its bottom pull request merged.
    """

    PULL_REQUEST_FILES = DIRECTORY / "api" / "pull-request-files.json"
    """
    GitHub's page of the files a pull request changes: ``src/module.py``, whose one hunk
    starts at line 10 on both sides, removes a line and adds two, and ``logo.png``,
    whose diff GitHub does not show.
    """

    GRAPHQL_DATA = DIRECTORY / "api" / "graphql-data.json"
    """
    A GraphQL answer carrying data.
    """

    GRAPHQL_NO_DATA = DIRECTORY / "api" / "graphql-no-data.json"
    """
    A GraphQL response with neither data nor errors.
    """

    GRAPHQL_ERRORS = DIRECTORY / "api" / "graphql-errors.json"
    """
    A GraphQL answer carrying errors instead of data.
    """

    PAGE_ONE = DIRECTORY / "api" / "page-one.json"
    """
    The first page of a listing.
    """

    PAGE_TWO = DIRECTORY / "api" / "page-two.json"
    """
    The second and last page of the same listing.
    """

    JOB_LOG = DIRECTORY / "api" / "job-log.txt"
    """
    A job's log, as blob storage serves it.
    """

    REPOSITORY = DIRECTORY / "api" / "repository.json"
    """
    A repository as REST describes it: trunk as its default branch, issues and the
    deletion of merged branches off.
    """

    FORK = DIRECTORY / "api" / "fork.json"
    """
    A fork as REST describes it, naming the repository it was forked from.
    """

    WORKFLOWS = DIRECTORY / "api" / "workflows.json"
    """
    A repository's workflows, one of them off because the repository is a fork.
    """

    WORKFLOW_RUNS = DIRECTORY / "api" / "workflow-runs.json"
    """
    A branch's runs: one failed, one still going.
    """

    SEARCHED_PULL_REQUESTS = DIRECTORY / "api" / "searched-pull-requests.json"
    """
    Pull requests an issue search found: one merged, one open.
    """

    REFUSAL = DIRECTORY / "api" / "refusal.json"
    """
    The body of a refused call.
    """

    PENDING_REVIEW_REFUSAL = DIRECTORY / "api" / "pending-review-refusal.json"
    """
    The body of a review write refused while the account has a pending review on the
    pull request.
    """

    GH_STUB = DIRECTORY / "stubs" / "gh.sh"
    """
    A ``gh`` that only answers ``gh auth token``, with ``STUB_TOKEN``.
    """

    GRAPHQL_THREADS_PAGE_ONE = (
        DIRECTORY / "readers" / "graphql" / "threads-page-one.json"
    )
    """
    The first page of a pull request's review threads, with a next page.
    """

    GRAPHQL_THREADS_PAGE_TWO = (
        DIRECTORY / "readers" / "graphql" / "threads-page-two.json"
    )
    """
    The second and last page of the same pull request's review threads.
    """

    REST_PULLS_PAGE_ONE = DIRECTORY / "readers" / "rest" / "pulls-page-one.json"
    """
    The first page of a head-branch listing: the fork's closed pull request.
    """

    REST_PULLS_PAGE_TWO = DIRECTORY / "readers" / "rest" / "pulls-page-two.json"
    """
    The second page of the same listing: the fork's open pull request.
    """

    REST_PULL_REQUEST = DIRECTORY / "readers" / "rest" / "pull-request.json"
    """
    The fork's open pull request, read by its number.
    """

    REST_REVIEWS = DIRECTORY / "readers" / "rest" / "reviews.json"
    """
    Its submitted reviews.
    """

    REST_REVIEWS_WITH_PENDING = (
        DIRECTORY / "readers" / "rest" / "reviews-with-pending.json"
    )
    """
    A submitted review, and the reader's own pending one, which REST lists without a
    submission time.
    """

    REST_REVIEW_COMMENTS = DIRECTORY / "readers" / "rest" / "review-comments.json"
    """
    Every review comment on it.
    """

    REST_REVIEW_THREADS = DIRECTORY / "readers" / "rest" / "review-threads.json"
    """
    Its review threads, naming their comments.
    """

    REST_REVIEW_THREAD_WITHOUT_COMMENTS = (
        DIRECTORY / "readers" / "rest" / "review-thread-without-comments.json"
    )
    """
    A review thread naming no comments.
    """

    REST_CHECK_RUNS = DIRECTORY / "readers" / "rest" / "check-runs.json"
    """
    The check runs on its head commit: one passed, one unfinished.
    """

    REST_COMMIT_STATUS = DIRECTORY / "readers" / "rest" / "commit-status.json"
    """
    The commit statuses on its head commit: one failed.
    """

    REST_CHECK_RUNS_NONE = DIRECTORY / "readers" / "rest" / "check-runs-none.json"
    """
    No check runs on a commit.
    """

    REST_COMMIT_STATUS_NONE = DIRECTORY / "readers" / "rest" / "commit-status-none.json"
    """
    No commit statuses on a commit.
    """

    PULL_REQUEST_OPEN = DIRECTORY / "pull_requests" / "open.json"
    """
    An open draft pull request as REST reads it, conflicting with its base.
    """

    PULL_REQUEST_HEAD_REPOSITORY_DELETED = (
        DIRECTORY / "pull_requests" / "head-repository-deleted.json"
    )
    """
    The same pull request, its head repository deleted.
    """

    PULL_REQUEST_WITHOUT_DRAFT = DIRECTORY / "pull_requests" / "without-draft.json"
    """
    The same pull request, missing whether it is a draft.
    """

    PULL_REQUEST_HEAD_WITHOUT_COMMIT = (
        DIRECTORY / "pull_requests" / "head-without-commit.json"
    )
    """
    The same pull request, its head missing the commit it is at.
    """

    SLEEPING_SCRIPT = DIRECTORY / "commands" / "sleeps.py"
    """
    A Python script that sleeps far longer than any test waits for it.
    """

    CHECK_RUN_UNRECOGNISED_CONCLUSION = (
        DIRECTORY / "checks" / "check-run-unrecognised-conclusion.json"
    )
    """
    A rollup's check run, concluded in a way this package does not know.
    """

    WORKSPACE_PYPROJECT = DIRECTORY / "projects" / "workspace_pyproject.toml"
    """
    A uv workspace's settings, its members under ``packages``, one excluded.
    """

    JUNIT_REPORT_WITH_FAILURE = DIRECTORY / "pytest" / "report_with_failure.xml"
    """
    Pytest's JUnit XML report on two tests, one of which failed.
    """

    FAILING_TEST_FILE = DIRECTORY / "pytest" / "failing_case.py"
    """
    A test file whose one test fails.
    """

    INHERITED_MODULE_DIRECTORY = DIRECTORY / "pytest" / "inherited"
    """
    A directory holding a module no test run imports unless it is on the module search
    path.
    """

    SEARCH_PATH_TEST_FILE = DIRECTORY / "pytest" / "search_path_case.py"
    """
    A test file whose one test passes only when the module in
    :attr:`INHERITED_MODULE_DIRECTORY` cannot be imported.
    """

    CONVERSATION_PULL_REQUEST = DIRECTORY / "conversations" / "pull-request.json"
    """
    A pull request as the issues API reads it, its author mentioning itself in its
    description.
    """

    CONVERSATION_ISSUE_COMMENTS = DIRECTORY / "conversations" / "issue-comments.json"
    """
    The comments on it: a mention by someone else, one by its author, one by a deleted
    account, and one naming lookalikes of its author but not it.
    """

    CONVERSATION_REVIEWS = DIRECTORY / "conversations" / "reviews.json"
    """
    Its reviews: one submitted mentioning its author in another case, one pending.
    """

    CONVERSATION_REVIEW_COMMENTS = DIRECTORY / "conversations" / "review-comments.json"
    """
    The comments on its changes, one by its author mentioning itself in capitals.
    """

    DISCUSSION_PAGE_ONE = DIRECTORY / "conversations" / "discussion-page-one.json"
    """
    The first page of a discussion's comments, one with a reply mentioning its writer.
    """

    DISCUSSION_PAGE_TWO = DIRECTORY / "conversations" / "discussion-page-two.json"
    """
    The second and last page, a comment mentioning its writer.
    """

    ISSUE_SEARCH = DIRECTORY / "conversations" / "issue-search.json"
    """
    One page of an issue search, finding a pull request and an issue.
    """

    DISCUSSION_SEARCH = DIRECTORY / "conversations" / "discussion-search.json"
    """
    The one page of a discussion search, finding one discussion.
    """

    LOADED_MODULES_SCRIPT = DIRECTORY / "imports" / "loaded_modules.py"
    """
    A Python script importing the module its argument names, printing every module that
    loaded.
    """
