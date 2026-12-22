"""
Loading the notes and a branch's progress into the notes block of ``CLAUDE.local.md``,
as a session starts and as it moves to another branch.
"""

from __future__ import annotations

from dataclasses import dataclass

from domain_model.git.revisions import BranchName

from github_workflow.checkout import ProjectCheckout
from github_workflow.command_line import PriorityLevel, RunnableCommand, WorkflowCommand
from github_workflow.locations import NotesFile
from github_workflow.notes.branch import NotesBranch
from github_workflow.notes.document import BlockRecord, NotesBlock, NotesSection
from github_workflow.notes.saving import NotesSave
from github_workflow.workflow_step import WorkflowStep

# %% loading


@dataclass(frozen=True)
class LoadedNotes:
    """
    What the notes block was written with.
    """

    source: str
    """
    Where the notes were read from.
    """

    branch: BranchName | None
    """
    The branch whose progress the block holds, ``None`` on a detached ``HEAD``.
    """

    notes_branch_exists: bool
    """
    Whether the notes branch is on GitHub yet.
    """

    progress_exists: bool
    """
    Whether progress was saved for the branch before.
    """


@dataclass(frozen=True)
class NotesLoading:
    """
    Writes the notes and the checked-out branch's progress into ``CLAUDE.local.md``.
    """

    checkout: ProjectCheckout
    """
    The checkout.
    """

    notes: NotesBranch
    """
    The branch the notes are read from.
    """

    def load(self) -> LoadedNotes:
        """
        Write the block, in place of the one the document holds.

        :return: What it was written with.
        """
        exists = self.notes.fetch()
        checked_out = self.checkout.working_tree.checked_out_branch()
        branch = None if checked_out is None else checked_out.name
        standing = self.notes.read(NotesFile.STANDING_NOTES) or ""
        sections = {NotesSection.STANDING_NOTES: standing.strip()}
        progress = self.notes.read(NotesFile.progress_file(branch)) if branch else None
        if branch:
            sections[NotesSection.BRANCH_PROGRESS] = (progress or "").strip()
        location = self.notes.branch
        source = f"{location.remote.repository.full_name}, branch {location.name}"
        block = NotesBlock(
            source,
            RunnableCommand.NOTES_SAVE.usage(),
            WorkflowCommand.command_line(),
            PriorityLevel.guide(),
            branch,
            sections,
        )
        self.checkout.claude_local.write_text(
            block.updated_document(self.checkout.claude_local_text)
        )
        self.checkout.exclude_claude_local()
        return LoadedNotes(source, branch, exists, bool(progress))


# %% following the checked-out branch


@dataclass(frozen=True)
class NotesFollowingStep(WorkflowStep):
    """
    A step that may check out another branch, after which the notes block holds that
    branch's progress; edits not saved yet are first saved for the branch they were made
    on.
    """

    loading: NotesLoading
    """
    Loads the block.
    """

    step: WorkflowStep
    """
    The step.
    """

    def run(self) -> str:
        done = self.step.run()
        checkout = self.loading.checkout
        document = checkout.claude_local_text
        checked_out = checkout.working_tree.checked_out_branch()
        branch = "" if checked_out is None else checked_out.name
        recorded = BlockRecord.BRANCH.read(document)
        if not NotesBlock.holds_block(document) or recorded in (None, branch):
            return done
        if NotesBlock.holds_unsaved_edits(document):
            NotesSave(checkout, self.loading.notes).run()
            done += f"; saved the notes edited on {recorded or 'a detached HEAD'}"
        self.loading.load()
        return (
            f"{done}; {checkout.claude_local.name} now holds the progress of "
            f"{branch or 'no branch'}: read it again before editing it"
        )
