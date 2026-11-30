"""
Tests for :mod:`domain_model.github.review_comments`: a review's comments on lines of a
pull request's diff, and the lines the diff shows.
"""

from __future__ import annotations

import json

import pytest

from domain_model.github.exceptions import (
    MalformedLineCommentError,
    UncommentableLineError,
)
from domain_model.github.review_comments import (
    ChangedFile,
    DiffSide,
    PullRequestDiff,
    ReviewLineComment,
)
from domain_model.github.vocabulary import RestJSONKey

from .dataset.locations import DatasetLocation

# %% helpers


def changed_files() -> list[ChangedFile]:
    """:return: The files of the recorded page, parsed."""
    return [
        ChangedFile.from_json(entry)
        for entry in json.loads(DatasetLocation.PULL_REQUEST_FILES.read_text())
    ]


# %% the lines a diff shows


@pytest.mark.parametrize(
    "side, shown",
    [(DiffSide.RIGHT, {10, 11, 12, 13, 14}), (DiffSide.LEFT, {10, 11, 12, 13})],
    ids=["head", "base"],
)
def test_a_hunk_shows_its_kept_lines_and_those_it_changes_on_their_side(
    side: DiffSide, shown: set[int]
) -> None:
    [module, _] = changed_files()

    assert module.commentable_lines(side) == shown


def test_a_file_whose_diff_github_does_not_show_has_no_commentable_line() -> None:
    [_, logo] = changed_files()

    assert logo.commentable_lines(DiffSide.RIGHT) == set()


# %% checking a comment


def test_a_comment_on_a_range_the_diff_shows_is_commentable() -> None:
    comment = ReviewLineComment("src/module.py", 12, "Name it.", start_line=10)

    PullRequestDiff(changed_files()).check_commentable(comment)


@pytest.mark.parametrize(
    "comment",
    [
        ReviewLineComment("src/module.py", 15, "Outside the hunk."),
        ReviewLineComment("src/module.py", 14, "Base side.", DiffSide.LEFT),
        ReviewLineComment("src/module.py", 10, "Into the gap.", start_line=8),
        ReviewLineComment("src/unchanged.py", 1, "Not changed."),
    ],
    ids=["outside the hunk", "wrong side", "range leaving the hunk", "unchanged file"],
)
def test_a_comment_on_a_line_the_diff_does_not_show_is_refused(
    comment: ReviewLineComment,
) -> None:
    with pytest.raises(UncommentableLineError):
        PullRequestDiff(changed_files()).check_commentable(comment)


# %% as GitHub takes it


def test_a_comment_on_a_range_names_its_first_line_on_the_same_side() -> None:
    comment = ReviewLineComment("src/module.py", 12, "Name it.", DiffSide.LEFT, 10)

    assert comment.to_json() == {
        RestJSONKey.PATH: comment.path,
        RestJSONKey.LINE: comment.line,
        RestJSONKey.SIDE: comment.side,
        RestJSONKey.BODY: comment.body,
        RestJSONKey.START_LINE: comment.start_line,
        RestJSONKey.START_SIDE: comment.side,
    }


def test_a_comment_reads_back_as_it_was_written() -> None:
    comment = ReviewLineComment("src/module.py", 12, "Name it.", DiffSide.LEFT, 10)

    assert ReviewLineComment.from_json(comment.to_json()) == comment


def test_a_comment_without_a_side_is_on_the_head_s_version() -> None:
    comment = ReviewLineComment.from_json(
        {RestJSONKey.PATH: "a.py", RestJSONKey.LINE: 3, RestJSONKey.BODY: "Why?"}
    )

    assert comment.side is DiffSide.RIGHT


@pytest.mark.parametrize(
    "data",
    [
        {RestJSONKey.PATH: "a.py", RestJSONKey.LINE: "2", RestJSONKey.BODY: "Why?"},
        {RestJSONKey.PATH: "a.py", RestJSONKey.LINE: True, RestJSONKey.BODY: "Why?"},
        {RestJSONKey.PATH: "a.py", RestJSONKey.LINE: 0, RestJSONKey.BODY: "Why?"},
        {RestJSONKey.PATH: "a.py", RestJSONKey.LINE: 2},
        {
            RestJSONKey.PATH: "a.py",
            RestJSONKey.LINE: 2,
            RestJSONKey.START_LINE: 3,
            RestJSONKey.BODY: "Why?",
        },
        {
            RestJSONKey.PATH: "a.py",
            RestJSONKey.LINE: 2,
            RestJSONKey.START_LINE: 2,
            RestJSONKey.BODY: "Why?",
        },
        {
            RestJSONKey.PATH: "a.py",
            RestJSONKey.LINE: 2,
            RestJSONKey.SIDE: "MIDDLE",
            RestJSONKey.BODY: "Why?",
        },
        ["a.py", 2, "Why?"],
    ],
    ids=[
        "line as text",
        "line as a truth value",
        "line zero",
        "no body",
        "range ending before it starts",
        "range of one line",
        "no such side",
        "no object",
    ],
)
def test_a_comment_github_would_not_take_is_refused_when_read(data: object) -> None:
    with pytest.raises(MalformedLineCommentError):
        ReviewLineComment.from_json(data)
