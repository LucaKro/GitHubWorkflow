"""
Tests for :mod:`domain_model.shell`: a Bash command line split into the simple commands
it runs.
"""

from __future__ import annotations

import pytest

from domain_model.shell import CommandLine, ShellWord, SimpleCommand, Wrapper

# %% splitting a line


def test_a_line_is_split_at_its_operators():
    assert CommandLine("cd here && git log | head").simple_commands() == [
        SimpleCommand(["cd", "here"]),
        SimpleCommand(["git", "log"]),
        SimpleCommand(["head"]),
    ]


def test_a_substitution_s_command_is_split_out_too():
    commands = CommandLine("echo $(git push)").simple_commands()

    assert SimpleCommand(["git", "push"]) in commands


def test_a_substitution_inside_single_quotes_is_text():
    line = "echo 'see $(git push) and `gh` here'"

    assert CommandLine(line).simple_commands() == [
        SimpleCommand(["echo", "see $(git push) and `gh` here"])
    ]


def test_a_substitution_inside_double_quotes_is_still_split_out():
    commands = CommandLine('echo "it\'s `gh` here"').simple_commands()

    assert SimpleCommand(["gh"]) in commands


def test_a_substitution_keeps_the_single_quoted_words_of_its_command():
    commands = CommandLine("echo $(bash -c 'git push')").simple_commands()

    assert SimpleCommand(["bash", "-c", "git push"]) in commands


def test_a_redirection_s_target_is_no_word_of_the_command():
    assert CommandLine("git log > out.txt 2>&1").simple_commands() == [
        SimpleCommand(["git", "log"])
    ]


def test_a_here_document_no_shell_reads_is_data():
    line = "cat <<EOF\ngit push\nEOF"

    assert CommandLine(line).simple_commands() == [SimpleCommand(["cat"])]


def test_a_shell_reading_its_input_is_seen():
    assert CommandLine("echo x | bash").runs_input_through_a_shell()


# %% one simple command


def test_a_command_s_program_stands_past_its_assignments():
    command = SimpleCommand(["NAME=value", "git", "log"])

    assert (command.assignments, command.program, command.arguments) == (
        ["NAME=value"],
        "git",
        ["log"],
    )


def test_a_program_is_named_without_its_directory():
    assert SimpleCommand(["/usr/bin/git", "log"]).program == "git"


# %% the command a wrapper runs


@pytest.mark.parametrize(
    ("wrapper", "arguments", "start"),
    [
        (Wrapper.TIMEOUT, ["600", "make", "$OUT"], 1),
        (Wrapper.TIMEOUT, ["-s", "KILL", "-k", "5", "600", "make"], 5),
        (Wrapper.SUDO, ["-u", "someone", "make"], 2),
        (Wrapper.ENV, ["-C", "build", "A=1", "make"], 3),
        (Wrapper.NICE, ["-n", "10", "--", "make"], 3),
        (Wrapper.NOHUP, [], 0),
    ],
)
def test_a_wrapper_s_command_starts_past_its_options_and_operands(
    wrapper: Wrapper, arguments: list[str], start: int
):
    assert wrapper.command_start(arguments) == start


# %% what a word may expand to


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("$X", True),
        ("${X}", True),
        ("g$X", True),
        ("$X/git", True),
        ("/usr/bin/$X", True),
        ("{s+=$2}", False),
        ("$S/rootdoc", False),
        ("make$X", False),
    ],
)
def test_a_word_may_name_git_only_where_its_text_allows(word: str, expected: bool):
    assert ShellWord(word).may_name("git") is expected
