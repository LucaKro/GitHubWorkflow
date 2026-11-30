"""
Comments a review leaves on lines of a pull request's diff, and the lines of the diff
GitHub takes such a comment on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from domain_model.class_property import classproperty
from domain_model.github.exceptions import (
    MalformedLineCommentError,
    UncommentableLineError,
)
from domain_model.github.vocabulary import JSONModel, RestJSONKey

# %% the side of the diff


class DiffSide(StrEnum):
    """
    The side of a pull request's diff a line comment is on, as GitHub names it.
    """

    LEFT = "LEFT"
    """
    The base's version of the file: lines removed, and lines kept.
    """

    RIGHT = "RIGHT"
    """
    The head's version of the file: lines added, and lines kept.
    """


# %% a line comment


@dataclass(frozen=True)
class ReviewLineComment(JSONModel):
    """
    A comment of a review on one line, or a range of lines, of a file the pull request
    changes, opening a review thread of its own.
    """

    path: str
    """
    The file, relative to the repository's root.
    """

    line: int
    """
    The line it is on, the last one of a range, numbered in :attr:`side`'s version of
    the file.
    """

    body: str
    """
    The comment's text, in Markdown.
    """

    side: DiffSide = DiffSide.RIGHT
    """
    The version of the file the lines are numbered in.
    """

    start_line: int | None = None
    """
    The first line of a range, ``None`` for a comment on :attr:`line` alone.
    """

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ReviewLineComment:
        """
        :param data: A comment, in the shape GitHub's request for a review takes it.
        :return: The comment.
        :raises MalformedLineCommentError: If a field is missing or of the wrong kind,
            or the range ends before it starts.
        """
        if not isinstance(data, dict):
            raise MalformedLineCommentError("it is no object")
        for key in (RestJSONKey.PATH, RestJSONKey.BODY):
            if not isinstance(data.get(key), str):
                raise MalformedLineCommentError(f"{key} is no text")
        line = data.get(RestJSONKey.LINE)
        start_line = data.get(RestJSONKey.START_LINE)
        for key, number in (
            (RestJSONKey.LINE, line),
            (RestJSONKey.START_LINE, start_line),
        ):
            if not cls.is_line_number(number, optional=key is RestJSONKey.START_LINE):
                raise MalformedLineCommentError(f"{key} is no line number")
        if start_line is not None and start_line >= line:
            raise MalformedLineCommentError(
                f"{RestJSONKey.START_LINE} is not before {RestJSONKey.LINE}"
            )
        side = data.get(RestJSONKey.SIDE, DiffSide.RIGHT)
        if side not in tuple(DiffSide):
            raise MalformedLineCommentError(f"{RestJSONKey.SIDE} is neither side")
        return cls(
            data[RestJSONKey.PATH],
            line,
            data[RestJSONKey.BODY],
            DiffSide(side),
            start_line,
        )

    @staticmethod
    def is_line_number(value: Any, optional: bool) -> bool:
        """
        :param value: What a comment gives as a line.
        :param optional: Whether it may be left out.
        :return: Whether it is a positive whole number, or left out where it may be.
        """
        if value is None:
            return optional
        return type(value) is int and value > 0

    def to_json(self) -> dict[str, Any]:
        """:return: The comment, as GitHub's request for a review takes it."""
        payload: dict[str, Any] = {
            RestJSONKey.PATH: self.path,
            RestJSONKey.LINE: self.line,
            RestJSONKey.SIDE: self.side,
            RestJSONKey.BODY: self.body,
        }
        if self.start_line is None:
            return payload
        return {
            **payload,
            RestJSONKey.START_LINE: self.start_line,
            RestJSONKey.START_SIDE: self.side,
        }

    @property
    def lines(self) -> range:
        """
        Every line it is on.
        """
        return range(
            self.line if self.start_line is None else self.start_line, self.line + 1
        )


# %% the lines of a diff


@dataclass(frozen=True)
class ChangedFile(JSONModel):
    """
    A file a pull request changes, with the part of its diff GitHub shows.
    """

    path: str
    """
    The file, relative to the repository's root.
    """

    patch: str
    """
    Its diff's hunks, empty where GitHub shows none, as for a binary file.
    """

    @classproperty
    def hunk_header(cls) -> re.Pattern[str]:
        """
        A hunk's first line, giving where it starts in the base's and the head's
        versions of the file.
        """
        return re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ChangedFile:
        return cls(data[RestJSONKey.FILENAME], data.get(RestJSONKey.PATCH) or "")

    def commentable_lines(self, side: DiffSide) -> set[int]:
        """
        :param side: A version of the file.
        :return: The numbers, in that version, of the lines the diff shows in it.
        """
        shown: dict[DiffSide, set[int]] = {DiffSide.LEFT: set(), DiffSide.RIGHT: set()}
        left = right = 0
        for text in self.patch.splitlines():
            header = self.hunk_header.match(text)
            if header is not None:
                left, right = int(header.group(1)), int(header.group(2))
                continue
            if text.startswith(("-", " ")):
                shown[DiffSide.LEFT].add(left)
                left += 1
            if text.startswith(("+", " ")):
                shown[DiffSide.RIGHT].add(right)
                right += 1
        return shown[side]


@dataclass(frozen=True)
class PullRequestDiff:
    """
    The diff of a pull request, as the files it changes show it.
    """

    files: list[ChangedFile]
    """
    Every file it changes.
    """

    def check_commentable(self, comment: ReviewLineComment) -> None:
        """
        :param comment: A comment a review is to leave.
        :raises UncommentableLineError: If one of its lines is not in the diff.
        """
        shown = {
            line
            for changed in self.files
            if changed.path == comment.path
            for line in changed.commentable_lines(comment.side)
        }
        if not set(comment.lines) <= shown:
            raise UncommentableLineError(
                comment.path, comment.lines.start, comment.line, comment.side
            )
