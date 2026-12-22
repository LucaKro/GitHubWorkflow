"""
What a session starts with, answered to the Claude Code hook: the notes and this
branch's progress written into ``CLAUDE.local.md``, the push hook into the checkout, and
one line per thing the session should know. Turning on the repository features the
workflow relies on is the only change it makes on GitHub.

Usage: ``python -m github_workflow.session_start [<hook event>]``, the event being
``SessionStart`` unless named.
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from domain_model.claude_code.hooks import HookValue
from domain_model.commands import CommandRunner

import github_workflow.report as report
from github_workflow.checkout import ProjectCheckout
from github_workflow.command_line import RunnableCommand
from github_workflow.environment import WorkflowVariable
from github_workflow.notes.branch import NotesBranch
from github_workflow.notes.document import NotesBlock
from github_workflow.notes.loading import NotesLoading
from github_workflow.project_tooling import ProjectTooling
from github_workflow.push_hook import PushHook
from github_workflow.remotes import OwnedRemotes
from github_workflow.report import SectionName
from github_workflow.report_lines import ReportLine, SessionStartReport, Speaker, Tone
from github_workflow.settings import WorkflowSettings

# %% the session start


@dataclass(frozen=True)
class SessionStart:
    """
    What a session in one checkout starts with.
    """

    checkout: ProjectCheckout
    """
    The checkout the session works in.
    """

    settings: WorkflowSettings
    """
    Whose repositories are written to, and where the notes live.
    """

    def report(self) -> list[ReportLine]:
        """
        Load the notes into ``CLAUDE.local.md``, compute the sections that read the
        owner's repository on GitHub, and install the checkout's push hook.

        :return: One line per thing the session should know.
        """
        sections = list(SectionName) if self.remotes.problem is None else []
        with ThreadPoolExecutor() as pool:
            notes = pool.submit(self.load_notes)
            computed = [pool.submit(self.section, name) for name in sections]
        installed = WorkflowVariable.INSTALLED.read()
        lines = [ReportLine(installed, Tone.NEWS)] if installed else []
        lines.append(notes.result())
        lines += PushHook(self.checkout, Path(sys.executable)).install()
        lines += ProjectTooling(self.checkout.root).lines()
        for section in computed:
            lines += section.result()
        return lines

    def section(
        self, name: SectionName, timeout_seconds: float = 30.0
    ) -> list[ReportLine]:
        """
        :param name: A section that reads the owner's repository on GitHub.
        :param timeout_seconds: How long the section may take before it is stopped.
        :return: Its lines, computed in a process of its own; one red line saying why
            when that process fails or runs out of time.
        """
        computed = CommandRunner(self.checkout.root).run(
            sys.executable,
            "-m",
            report.__name__,
            name,
            timeout_seconds=timeout_seconds,
        )
        if not computed.succeeded:
            return [
                ReportLine(
                    Speaker.WORKFLOW.says(
                        f"could not compute the {name} section: {computed.summary}"
                    ),
                    Tone.PROBLEM,
                )
            ]
        return [ReportLine.from_json(line) for line in computed.output.splitlines()]

    @cached_property
    def remotes(self) -> OwnedRemotes:
        """
        The checkout's remotes of the owner's.
        """
        return OwnedRemotes.read(self.checkout.git, self.settings)

    def load_notes(self) -> ReportLine:
        """
        Write the notes and this branch's progress into ``CLAUDE.local.md``.

        :return: What was loaded, or why nothing was.
        """
        remotes = self.remotes
        if remotes.problem is not None:
            return ReportLine(
                Speaker.WORKFLOW.says(
                    f"notes not loaded: {remotes.problem.error_message()}"
                ),
                Tone.NEWS,
            )
        save = RunnableCommand.NOTES_SAVE.usage()
        if NotesBlock.holds_unsaved_edits(self.checkout.claude_local_text):
            return ReportLine(
                Speaker.WORKFLOW.says(
                    f"notes not reloaded: {self.checkout.claude_local.name} holds "
                    f"edits not saved yet, kept as they are; save them with `{save}`"
                ),
                Tone.ACTION,
            )
        loaded = NotesLoading(
            self.checkout, NotesBranch.from_settings(remotes.chosen, self.settings)
        ).load()
        state = (
            ""
            if loaded.notes_branch_exists
            else " (not created yet: the first save creates it)"
        )
        progress_state = (
            f"; progress for {loaded.branch}: "
            f"{'loaded' if loaded.progress_exists else 'none yet'}"
            if loaded.branch
            else ""
        )
        return ReportLine(
            Speaker.WORKFLOW.says(f"notes from {loaded.source}{state}{progress_state}"),
            Tone.NEWS,
        )


# %% entry point


def main() -> None:
    """
    Print what the session starts with, as the hook's answer.
    """
    checkout = ProjectCheckout.from_directory_or_none(Path.cwd())
    if checkout is None:
        lines = [
            ReportLine(
                Speaker.WORKFLOW.says("not in a git checkout, so no notes were loaded"),
                Tone.NEWS,
            )
        ]
    else:
        lines = SessionStart(checkout, WorkflowSettings()).report()
    event = HookValue(sys.argv[1]) if sys.argv[1:] else HookValue.SESSION_START
    print(SessionStartReport(lines, event).to_json())


if __name__ == "__main__":
    main()
