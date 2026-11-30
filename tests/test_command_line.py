"""
Tests for :mod:`github_workflow.command_line`: every command line the workflow runs is
declared once, and its parser, the lines naming it and who may run it follow from that.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from domain_model.github.exceptions import MalformedLineCommentError
from domain_model.github.review_comments import ReviewLineComment
from domain_model.locations import PathEnumeration

from github_workflow.command_line import (
    CommandOption,
    PersonRuns,
    PriorityLevel,
    RunnableCommand,
    SessionRunsOnPersonsWord,
)
from github_workflow.command_steps import CommandStep
from github_workflow.exceptions import (
    LineCommentsUnreadableError,
    MissingArgumentFileError,
    WorkflowMarkerError,
)
from github_workflow.findings import Priority
from github_workflow.markers import WorkflowMarker
from github_workflow.session import WorkflowSession
from github_workflow.settings import WorkflowSettings
from github_workflow.work import GitHubCopyMerge, PullRequestReview

from .repositories_by_owner import RepositoriesByOwner

# %% the parser


@pytest.mark.parametrize("command", list(RunnableCommand))
def test_every_command_is_parsed_under_its_words(command: RunnableCommand) -> None:
    required = [
        word
        for argument in command.arguments
        if argument.required or not argument.is_option
        for word in argument.format_usage((*argument.choices, "1")[0]).split()
    ]

    parsed = RunnableCommand.parser().parse_args([*command.words, *required])

    words = [word for word in (parsed.command, parsed.action) if word]
    assert RunnableCommand.from_words(words) is command


@pytest.mark.parametrize("command", list(RunnableCommand))
def test_every_command_has_the_class_building_its_step(
    command: RunnableCommand, tmp_path: Path, settings: WorkflowSettings
) -> None:
    arguments = argparse.Namespace(
        command=command.words[0], action=(command.words[1:] or [None])[0]
    )

    step = CommandStep.from_arguments(WorkflowSession(tmp_path, settings), arguments)

    assert step.command is command


# %% text the session supplies


def build_step(
    command: RunnableCommand, tmp_path: Path, settings: WorkflowSettings, forged: str
) -> CommandStep:
    """
    :param command: A command taking text for GitHub.
    :param tmp_path: Where the session's checkout and the body file are.
    :param settings: The workflow's settings.
    :param forged: The text given for every text argument, the body file's included.
    :return: What builds the command's step.
    """
    body_file = tmp_path / "body.md"
    body_file.write_text(forged)
    arguments = argparse.Namespace(
        command=command.words[0],
        action=(command.words[1:] or [None])[0],
        body_file=body_file,
        why_file=body_file,
        title=forged,
        reason=forged,
        message=forged,
    )
    return CommandStep.from_arguments(WorkflowSession(tmp_path, settings), arguments)


@pytest.mark.parametrize(
    "read",
    [
        lambda step: step.body,
        lambda step: step.title,
        lambda step: step.reason,
        lambda step: step.message,
        lambda step: step.why_it_matters_section,
    ],
    ids=["body file", "title", "reason", "message", "why file"],
)
def test_text_carrying_a_workflow_marker_is_refused(
    read: Callable[[CommandStep], str | None],
    tmp_path: Path,
    settings: WorkflowSettings,
) -> None:
    forged = WorkflowMarker("proof").line("{}")
    step = build_step(RunnableCommand.FINDING_COMMENT, tmp_path, settings, forged)

    with pytest.raises(WorkflowMarkerError):
        read(step)


def test_text_without_a_workflow_marker_is_read_as_given(
    tmp_path: Path, settings: WorkflowSettings
) -> None:
    text = "<!-- a comment of the person's own -->"
    step = build_step(RunnableCommand.FINDING_COMMENT, tmp_path, settings, text)

    assert (step.body, step.title, step.reason, step.message) == (text,) * 4


@pytest.mark.parametrize(
    "read",
    [lambda step: step.body, lambda step: step.why_it_matters_section],
    ids=["body file", "why file"],
)
def test_a_file_that_does_not_exist_is_refused(
    read: Callable[[CommandStep], str | None],
    tmp_path: Path,
    settings: WorkflowSettings,
) -> None:
    step = build_step(RunnableCommand.FINDING_COMMENT, tmp_path, settings, "text")
    step.arguments.body_file.unlink()

    with pytest.raises(MissingArgumentFileError):
        read(step)


# %% a review's line comments


class LineCommentsDataset(PathEnumeration):
    """
    Files of line comments ``review submit`` is given.
    """

    LISTED = Path(__file__).parent / "dataset" / "review" / "line_comments.json"
    """
    Two comments: one on a line of the head's version, one on a range of the base's.
    """

    UNREADABLE = (
        Path(__file__).parent / "dataset" / "review" / "unreadable_line_comments.json"
    )
    """
    One comment, not in a list.
    """

    MALFORMED = (
        Path(__file__).parent / "dataset" / "review" / "malformed_line_comments.json"
    )
    """
    A list holding one comment whose line is given as text.
    """


def review_step(
    comments_file: Path, tmp_path: Path, settings: WorkflowSettings
) -> CommandStep:
    """
    :param comments_file: What ``--comments-file`` is given.
    :param tmp_path: Where the session's checkout is.
    :param settings: The workflow's settings.
    :return: What builds the step of ``review submit`` given that file.
    """
    command = RunnableCommand.REVIEW_SUBMIT
    arguments = argparse.Namespace(
        command=command.words[0], action=command.words[1], comments_file=comments_file
    )
    return CommandStep.from_arguments(WorkflowSession(tmp_path, settings), arguments)


def test_a_review_s_line_comments_are_read_from_the_file(
    tmp_path: Path, settings: WorkflowSettings
) -> None:
    step = review_step(LineCommentsDataset.LISTED.value, tmp_path, settings)

    assert step.line_comments == [
        ReviewLineComment.from_json(entry)
        for entry in json.loads(LineCommentsDataset.LISTED.read_text())
    ]


def test_a_file_holding_a_malformed_line_comment_is_refused(
    tmp_path: Path, settings: WorkflowSettings
) -> None:
    step = review_step(LineCommentsDataset.MALFORMED.value, tmp_path, settings)

    with pytest.raises(MalformedLineCommentError):
        step.line_comments


def test_a_file_holding_no_list_of_line_comments_is_refused(
    tmp_path: Path, settings: WorkflowSettings
) -> None:
    step = review_step(LineCommentsDataset.UNREADABLE.value, tmp_path, settings)

    with pytest.raises(LineCommentsUnreadableError):
        step.line_comments


def test_review_submit_with_a_comments_file_submits_its_comments(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    checkout = repositories.clone(owned_url, "session")
    arguments = RunnableCommand.parser().parse_args(
        [
            *RunnableCommand.REVIEW_SUBMIT.words,
            "7",
            str(CommandOption.BODY_FILE),
            os.devnull,
            str(CommandOption.COMMENTS_FILE),
            str(LineCommentsDataset.LISTED.value),
        ]
    )

    step = WorkflowSession(checkout.root, settings).step(arguments)

    assert (type(step), step.number, step.line_comments) == (
        PullRequestReview,
        7,
        [
            ReviewLineComment.from_json(entry)
            for entry in json.loads(LineCommentsDataset.LISTED.read_text())
        ],
    )


# %% syncing with GitHub's copy


def test_sync_github_merges_github_s_copy(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    checkout = repositories.clone(owned_url, "session")
    arguments = RunnableCommand.parser().parse_args(
        [*RunnableCommand.SYNC.words, str(CommandOption.GITHUB)]
    )

    step = WorkflowSession(checkout.root, settings).step(arguments)

    assert type(step) is GitHubCopyMerge


# %% the interpreter tests run with


def interpreter_step(
    python: str, tmp_path: Path, settings: WorkflowSettings
) -> CommandStep:
    """
    :param python: What ``--python`` is given.
    :param tmp_path: Where the session's checkout is.
    :param settings: The workflow's settings.
    :return: What builds the step of ``finding prove`` given that interpreter.
    """
    command = RunnableCommand.FINDING_PROVE
    arguments = argparse.Namespace(
        command=command.words[0], action=command.words[1], python=python
    )
    return CommandStep.from_arguments(WorkflowSession(tmp_path, settings), arguments)


def test_a_relative_interpreter_is_made_absolute_from_where_the_command_runs(
    tmp_path: Path, settings: WorkflowSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    interpreter = tmp_path / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("")
    monkeypatch.chdir(tmp_path)

    step = interpreter_step(str(interpreter.relative_to(tmp_path)), tmp_path, settings)

    assert step.interpreter == str(interpreter)


def test_an_interpreter_named_without_a_path_is_kept(
    tmp_path: Path, settings: WorkflowSettings
) -> None:
    step = interpreter_step("python3", tmp_path, settings)

    assert step.interpreter == "python3"


def test_an_interpreter_path_naming_no_file_is_refused(
    tmp_path: Path, settings: WorkflowSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    step = interpreter_step(".venv/bin/python", tmp_path, settings)

    with pytest.raises(MissingArgumentFileError):
        step.interpreter


# %% lines naming a command


def test_a_line_names_the_arguments_asked_for_with_their_placeholders() -> None:
    line = RunnableCommand.SYNC.words_naming(CommandOption.ON)

    assert line == [*RunnableCommand.SYNC.words, f"{CommandOption.ON} <number>"]


def test_a_line_shows_a_value_given_in_place_of_the_placeholder() -> None:
    line = RunnableCommand.SYNC.words_naming(
        CommandOption.CONTINUE, values={CommandOption.CONTINUE: "a.py b.py"}
    )

    assert line == [*RunnableCommand.SYNC.words, f"{CommandOption.CONTINUE} a.py b.py"]


def test_a_line_naming_an_argument_the_command_lacks_is_refused() -> None:
    with pytest.raises(KeyError):
        RunnableCommand.PUSH.words_naming(CommandOption.TITLE)


# %% who runs a command


def test_a_session_describes_its_own_pull_request_on_its_own() -> None:
    assert RunnableCommand.DESCRIBE.runs_unasked(list(RunnableCommand.DESCRIBE.words))


def test_describing_another_pull_request_is_the_person_s_word() -> None:
    words = [*RunnableCommand.DESCRIBE.words, "12"]

    assert not RunnableCommand.DESCRIBE.runs_unasked(words)


@pytest.mark.parametrize(
    "command",
    [
        command
        for command in RunnableCommand
        if isinstance(command.authority, (SessionRunsOnPersonsWord, PersonRuns))
    ],
)
def test_a_command_on_the_person_s_word_is_never_run_unasked(
    command: RunnableCommand,
) -> None:
    assert not command.runs_unasked(list(command.words))


# %% priorities


@pytest.mark.parametrize("level", list(PriorityLevel))
def test_each_priority_level_has_its_label(level: PriorityLevel) -> None:
    assert Priority.at_level(level).level is level
