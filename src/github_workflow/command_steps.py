"""
The step each command line asks for, built by one class per command from the session it
runs in.
"""

from __future__ import annotations

import argparse
import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from domain_model.class_family import ClassFamily
from domain_model.class_property import classproperty
from domain_model.environment import ClaudeCodeVariable
from domain_model.github.discussions import (
    DefaultDiscussionCategory,
    DiscussionCategory,
)
from domain_model.github.repository_client import GitHubRepository
from domain_model.github.review_comments import ReviewLineComment
from domain_model.repository import Repository

from github_workflow.actions import WorkflowDispatch
from github_workflow.cleanup import (
    BranchCleanup,
    BranchDiscard,
    Cleanup,
    UnusedCloneRemoval,
)
from github_workflow.command_line import CommandOption, PriorityLevel, RunnableCommand
from github_workflow.exceptions import (
    LineCommentsUnreadableError,
    MissingArgumentFileError,
    WorkflowMarkerError,
)
from github_workflow.discussions import (
    DiscussionPost,
    DiscussionPosting,
    IdeaCommenting,
    IdeaFiling,
    NumberedDiscussionComment,
)
from github_workflow.findings import (
    FindingAcceptance,
    FindingClosing,
    FindingComment,
    FindingEdit,
    FindingExplanation,
    FindingFiling,
    FindingListing,
    FindingPrioritization,
    FindingProving,
    FindingRecheck,
    FindingRejection,
    FindingShelving,
    FindingUnproving,
    Priority,
    ProvenFindingFiling,
    WorkableFinding,
    FindingFixRecording,
    UnaddressedFindings,
)
from github_workflow.freshness import FreshenedStep
from github_workflow.label_events import (
    FindingAutomation,
    LabelsCompletedStep,
    PickedLabelCompletion,
)
from github_workflow.markers import WorkflowMarker
from github_workflow.new_repository import ProjectPublication
from github_workflow.notes.loading import NotesFollowingStep
from github_workflow.notes.saving import NotesSave
from github_workflow.plans import PlanFiling, WorkablePlan
from github_workflow.own_pull_request import (
    FailedJobsRerun,
    PullRequestLabelling,
    ReviewAddressing,
    ReviewReply,
    ReviewResolution,
    ReviewThreadListing,
)
from github_workflow.proofs import FindingTest
from github_workflow.pull_request_description import (
    AddressedIssueNumber,
    DescriptionChange,
    IssueRelation,
)
from github_workflow.pull_request_overview import (
    PullRequestDetails,
    PullRequestSignalReader,
)
from github_workflow.tags import (
    TagDismissal,
    TagFiling,
    TagListing,
    TagShowing,
    WaitingTags,
)
from github_workflow.upstream import (
    ForkMainSync,
    IssueMoveSuggestion,
    IssueUpstreamMove,
    TerminalConfirmation,
    UpstreamDescriptionCopy,
    UpstreamDescriptionUpdate,
    UpstreamProposal,
    UpstreamUpdateSuggestion,
    KnownIssueNumbers,
)
from github_workflow.work import (
    BaseMerge,
    BranchStart,
    BranchSwitch,
    BranchSync,
    CloneSync,
    CommitUndoing,
    CommitWork,
    DescribedDraftOpening,
    DescribedRewrite,
    DescriptionRewrite,
    DraftOpening,
    GitHubCopyMerge,
    MergeAbort,
    MergeCompletion,
    NotesSaving,
    PullRequestComment,
    PullRequestReview,
    PullRequestMerge,
    PushWork,
    Replacement,
    RepositoryCloning,
    StackPlacing,
    StackPruning,
    StackRemoval,
    WorkPrecondition,
)
from github_workflow.why_it_matters import WhyItMattersSection
from github_workflow.workflow_step import WorkflowStep

if TYPE_CHECKING:
    from github_workflow.session import WorkflowSession

# %% one command's step


@dataclass(frozen=True)
class CommandStep(ClassFamily, ABC):
    """
    Builds the step one command line asks for.
    """

    session: WorkflowSession
    """
    The checkout the command runs in.
    """

    arguments: argparse.Namespace
    """
    The parsed command line.
    """

    @classproperty
    @abstractmethod
    def command(cls) -> RunnableCommand:
        """
        The command whose step this builds.
        """

    @abstractmethod
    def step(self) -> WorkflowStep:
        """
        :return: The step the command line asks for.
        """

    def prepare_step(self) -> WorkflowStep:
        """
        :return: The step, run once what it relies on is up to date; the step itself
            unless the command relies on anything.
        """
        return self.step()

    @classmethod
    def from_arguments(
        cls, session: WorkflowSession, arguments: argparse.Namespace
    ) -> CommandStep:
        """
        :param session: The checkout the command runs in.
        :param arguments: A parsed command line.
        :return: What builds the step it asks for in that checkout.
        """
        words = [word for word in (arguments.command, arguments.action) if word]
        command = RunnableCommand.from_words(words)
        builder = next(
            builder
            for builder in cls.concrete_subclasses()
            if builder.command is command
        )
        return builder(session, arguments)

    @property
    def body(self) -> str | None:
        """
        :return: The text of the file ``--body-file`` names, ``None`` without one.
        :raises WorkflowMarkerError: If it carries a workflow marker.
        :raises MissingArgumentFileError: If the file does not exist.
        """
        file = self.arguments.body_file
        text = None if file is None else self.read_file(CommandOption.BODY_FILE, file)
        return self.refuse_markers(text, CommandOption.BODY_FILE)

    @property
    def body_for_board(self) -> str | None:
        """
        :return: :attr:`body`, for an issue on the repository ``--repository`` names,
            the checkout's without one.
        :raises UnknownIssueNumbersError: If it names a number alone that a fork does
            not have.
        """
        board = self.session.findings_board(self.arguments.repository)
        return KnownIssueNumbers(board.repository, board, board).refuse_unknown(
            self.body
        )

    @staticmethod
    def read_file(option: CommandOption, file: Path) -> str:
        """
        :param option: The option naming the file.
        :param file: The file it names.
        :return: The file's text.
        :raises MissingArgumentFileError: If the file does not exist, or is a
            directory.
        """
        if not file.exists() or file.is_dir():
            raise MissingArgumentFileError(option, file)
        return file.read_text()

    @property
    def interpreter(self) -> str:
        """
        :return: The interpreter ``--python`` names: a bare name as given, to be looked
            up where commands are, and a path made absolute.
        :raises MissingArgumentFileError: If a path names no file.
        """
        python = self.arguments.python
        if os.sep not in python:
            return python
        located = Path(python).absolute()
        if not located.is_file():
            raise MissingArgumentFileError(CommandOption.PYTHON, Path(python))
        return str(located)

    @property
    def why_it_matters_section(self) -> WhyItMattersSection | None:
        """
        :return: The why the file ``--why-file`` names holds, ``None`` without one.
        :raises WorkflowMarkerError: If it carries a workflow marker.
        :raises EmptyWhyError: If it holds no text.
        :raises WhyTooLongError: If it is longer than a why may be.
        :raises MissingArgumentFileError: If the file does not exist.
        """
        file = self.arguments.why_file
        if file is None:
            return None
        text = self.refuse_markers(
            self.read_file(CommandOption.WHY_FILE, file), CommandOption.WHY_FILE
        )
        return WhyItMattersSection.from_text(text)

    @property
    def description_change(self) -> DescriptionChange:
        """
        :return: What ``--body-file``, ``--why-file``, ``--plan``, ``--finding`` and
            ``--partly`` change in a pull request's description.
        :raises AddressedIssueLineError: If the body or the why names an addressed
            issue in a line only the workflow writes.
        :raises UnknownIssueNumbersError: If either names a number alone that a fork
            does not have.
        """
        github = self.session.github
        known = KnownIssueNumbers(github.repository, github, github)
        why = self.why_it_matters_section
        if why is not None:
            known.refuse_unknown(why.explanation)
            AddressedIssueNumber.refuse_reference_lines(
                why.explanation, CommandOption.WHY_FILE
            )
        added = [
            AddressedIssueNumber(number, relation)
            for numbers, relation in (
                (self.arguments.plan, IssueRelation.FIXES),
                (self.arguments.finding, IssueRelation.FIXES),
                (self.arguments.partly, IssueRelation.FIXES_IN_PART),
            )
            for number in numbers or ()
        ]
        return DescriptionChange(
            AddressedIssueNumber.refuse_reference_lines(
                known.refuse_unknown(self.body), CommandOption.BODY_FILE
            ),
            why,
            tuple(added),
        )

    def build_preconditions(
        self, change: DescriptionChange, built_on: str | None
    ) -> tuple[WorkPrecondition, ...]:
        """
        :param change: What the session changes in a pull request's description.
        :param built_on: The open pull request or branch the work builds on, ``None``
            for the default branch.
        :return: A check for every plan the change addresses, and one rerunning its
            proof for every finding.
        """
        session, plans = self.session, self.arguments.plan or ()
        checks = tuple(WorkablePlan(session.github, number) for number in plans)
        findings = [
            added.number for added in change.added_issues if added.number not in plans
        ]
        if not findings:
            return checks
        runner = session.proof_runner(self.interpreter, session.named_branch(built_on))
        authors = session.trusted_authors
        return checks + tuple(
            WorkableFinding(FindingRecheck(session.github, runner, authors, number))
            for number in findings
        )

    @property
    def unaddressed_findings(self) -> UnaddressedFindings:
        """
        Remarks on the accepted findings a description names without addressing them.
        """
        return UnaddressedFindings(self.session.github, self.session.remote.repository)

    @property
    def title(self) -> str | None:
        """
        :return: The text ``--title`` gives, ``None`` without one.
        :raises WorkflowMarkerError: If it carries a workflow marker.
        """
        return self.refuse_markers(self.arguments.title, CommandOption.TITLE)

    @property
    def reason(self) -> str | None:
        """
        :return: The text ``--reason`` gives, ``None`` without one.
        :raises WorkflowMarkerError: If it carries a workflow marker.
        """
        return self.refuse_markers(self.arguments.reason, CommandOption.REASON)

    @property
    def message(self) -> str | None:
        """
        :return: The commit message ``--message`` gives, ``None`` without one.
        :raises WorkflowMarkerError: If it carries a workflow marker.
        """
        return self.refuse_markers(self.arguments.message, CommandOption.MESSAGE)

    @staticmethod
    def refuse_markers(text: str | None, argument: CommandOption) -> str | None:
        """
        :param text: Text a session gives for GitHub, ``None`` for none.
        :param argument: The argument giving it.
        :return: The text.
        :raises WorkflowMarkerError: If it carries a workflow marker, which would pass
            for one of the workflow's own records.
        """
        if text is not None and WorkflowMarker.appears_in(text):
            raise WorkflowMarkerError(argument)
        return text

    @property
    def priority(self) -> Priority:
        """:return: The priority ``--priority`` names."""
        return Priority.at_level(PriorityLevel(self.arguments.priority))


# %% steps run once the branches are up to date


@dataclass(frozen=True)
class FreshenedCommandStep(CommandStep, ABC):
    """
    Builds a step run once the branches are brought up to date.
    """

    def prepare_step(self) -> WorkflowStep:
        """
        Unlike :meth:`CommandStep.prepare_step`, runs once the branches are up to date.
        """
        return FreshenedStep(self.session.freshening, self.step())


@dataclass(frozen=True)
class BranchChangingCommandStep(CommandStep, ABC):
    """
    Builds a step that may check out another branch.
    """

    def prepare_step(self) -> WorkflowStep:
        """
        Unlike :meth:`CommandStep.prepare_step`, the notes block follows to the branch
        the step checks out.
        """
        return NotesFollowingStep(self.session.notes_loading, self.step())


# %% branches


@dataclass(frozen=True)
class BranchStartStep(BranchChangingCommandStep):
    """
    Builds the step ``branch start`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.BRANCH_START

    def step(self) -> WorkflowStep:
        session = self.session
        return BranchStart(
            session.policy, self.arguments.name, self.arguments.on, session.github
        )


@dataclass(frozen=True)
class BranchSwitchStep(BranchChangingCommandStep):
    """
    Builds the step ``branch switch`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.BRANCH_SWITCH

    def step(self) -> WorkflowStep:
        return BranchSwitch(self.session.policy, self.arguments.name)


@dataclass(frozen=True)
class BranchDiscardStep(BranchChangingCommandStep):
    """
    Builds the step ``branch discard`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.BRANCH_DISCARD

    def step(self) -> WorkflowStep:
        session = self.session
        return BranchDiscard(
            session.policy,
            session.notes,
            session.github,
            session.session_closing,
            self.arguments.name,
        )


# %% committing, pushing and pull requests


@dataclass(frozen=True)
class CommitStep(CommandStep):
    """
    Builds the step ``commit`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.COMMIT

    def step(self) -> WorkflowStep:
        return CommitWork(self.session.policy, self.message, self.arguments.paths)


@dataclass(frozen=True)
class UncommitStep(CommandStep):
    """
    Builds the step ``uncommit`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.UNCOMMIT

    def step(self) -> WorkflowStep:
        return CommitUndoing(self.session.policy)


@dataclass(frozen=True)
class PushStep(FreshenedCommandStep):
    """
    Builds the step ``push`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.PUSH

    def step(self) -> WorkflowStep:
        return PushWork(self.session.policy)


@dataclass(frozen=True)
class DraftStep(FreshenedCommandStep):
    """
    Builds the step ``draft`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.DRAFT

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        replacement = (
            None
            if arguments.replaces is None
            else Replacement(arguments.replaces, session.session_closing)
        )
        draft = DraftOpening(
            session.policy,
            session.github,
            session.placement,
            session.issue_labels,
            self.title,
            "",
            arguments.on,
            session.description_ending,
            replacement,
            session.other_fork_bases,
        )
        change = self.description_change
        built_on = None if arguments.on is None else str(arguments.on)
        return DescribedDraftOpening(
            draft,
            change,
            self.build_preconditions(change, built_on),
            self.unaddressed_findings,
        )


@dataclass(frozen=True)
class SyncStep(CommandStep):
    """
    Builds the step ``sync`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.SYNC

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        if arguments.upstream:
            return ForkMainSync(session.policy, session.github)
        if arguments.base:
            return BaseMerge(
                session.policy,
                session.github,
                session.placement,
                session.retargeted_descriptions,
            )
        if arguments.clone is not None:
            return CloneSync(arguments.clone)
        if arguments.github:
            return GitHubCopyMerge(session.policy)
        if arguments.on is not None:
            return PullRequestMerge(session.policy, session.github, arguments.on)
        if arguments.resolved:
            return MergeCompletion(session.policy, arguments.resolved)
        if arguments.abort:
            return MergeAbort(session.policy)
        return BranchSync(session.policy, session.github)


@dataclass(frozen=True)
class StackOnStep(CommandStep):
    """
    Builds the step ``stack on`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.STACK_ON

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        return StackPlacing(
            session.placement,
            arguments.below,
            arguments.above,
            session.retargeted_descriptions,
        )


@dataclass(frozen=True)
class StackOffStep(CommandStep):
    """
    Builds the step ``stack off`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.STACK_OFF

    def step(self) -> WorkflowStep:
        session = self.session
        return StackRemoval(
            session.placement,
            session.policy.default_branch,
            self.arguments.number,
            session.retargeted_descriptions,
        )


@dataclass(frozen=True)
class StackPruneStep(CommandStep):
    """
    Builds the step ``stack prune`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.STACK_PRUNE

    def step(self) -> WorkflowStep:
        return StackPruning(
            self.session.placement, self.session.retargeted_descriptions
        )


@dataclass(frozen=True)
class NotesSaveStep(CommandStep):
    """
    Builds the step ``notes save`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.NOTES_SAVE

    def step(self) -> WorkflowStep:
        return NotesSaving(NotesSave(self.session.checkout, self.session.notes))


@dataclass(frozen=True)
class DescribeStep(FreshenedCommandStep):
    """
    Builds the step ``describe`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.DESCRIBE

    def step(self) -> WorkflowStep:
        session, number = self.session, self.arguments.number
        if number is None:
            number = session.work_branch_pull_request.find().number
        rewrite = DescriptionRewrite(
            session.github,
            number,
            None,
            self.title,
            session.description_ending,
            repository=session.remote.repository,
        )
        change = replace(
            self.description_change, dropped_issues=tuple(self.arguments.drop or ())
        )
        return DescribedRewrite(
            rewrite,
            change,
            session.issue_labels,
            self.build_preconditions(change, None),
            UpstreamUpdateSuggestion(session.github, session.remote.repository),
            self.unaddressed_findings,
        )

    def prepare_step(self) -> WorkflowStep:
        """
        Unlike :meth:`FreshenedCommandStep.prepare_step`, freshens the branches only
        when it rewrites the work branch's own pull request.
        """
        if self.arguments.number is not None:
            return self.step()
        return super().prepare_step()


@dataclass(frozen=True)
class LabelStep(CommandStep):
    """
    Builds the step ``label`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.LABEL

    def step(self) -> WorkflowStep:
        return PullRequestLabelling(
            self.session.work_branch_pull_request,
            self.session.github,
            tuple(self.arguments.add or ()),
            tuple(self.arguments.remove or ()),
        )


@dataclass(frozen=True)
class ChecksRerunStep(CommandStep):
    """
    Builds the step ``checks rerun`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.CHECKS_RERUN

    def step(self) -> WorkflowStep:
        return FailedJobsRerun(
            self.session.work_branch_pull_request, self.session.github
        )


@dataclass(frozen=True)
class DetailsStep(CommandStep):
    """
    Builds the step ``details`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.DETAILS

    def step(self) -> WorkflowStep:
        return PullRequestDetails(
            PullRequestSignalReader(self.session.github, self.session.thread_source),
            self.arguments.number,
        )


# %% findings


@dataclass(frozen=True)
class FindingFileStep(CommandStep):
    """
    Builds the step ``finding file`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_FILE

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        board = (
            session.findings_board(arguments.repository)
            if arguments.test is None
            else session.github
        )
        suggestion = IssueMoveSuggestion(board.repository, board)
        if arguments.test is None:
            return FindingFiling(
                board,
                self.title,
                self.body_for_board,
                self.why_it_matters_section,
                self.priority,
                suggestion,
            )
        return ProvenFindingFiling(
            board,
            self.title,
            self.body_for_board,
            self.why_it_matters_section,
            self.priority,
            suggestion,
            FindingTest.read(session.checkout, arguments.test),
            session.proof_runner(self.interpreter, session.default_branch()),
        )


@dataclass(frozen=True)
class FindingPrioritizeStep(CommandStep):
    """
    Builds the step ``finding prioritize`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_PRIORITIZE

    def step(self) -> WorkflowStep:
        github = self.session.github
        return FindingPrioritization(github, self.arguments.number, self.priority)


@dataclass(frozen=True)
class FindingListStep(CommandStep):
    """
    Builds the step ``finding list`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_LIST

    def step(self) -> WorkflowStep:
        board = self.session.findings_board(self.arguments.repository)
        return FindingListing(board, board.repository)

    def prepare_step(self) -> WorkflowStep:
        """
        Unlike :meth:`CommandStep.prepare_step`, runs once the labels picked on GitHub
        are completed.
        """
        board = self.session.findings_board(self.arguments.repository)
        return LabelsCompletedStep(PickedLabelCompletion(board), self.step())


@dataclass(frozen=True)
class FindingAcceptStep(CommandStep):
    """
    Builds the step ``finding accept`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_ACCEPT

    def step(self) -> WorkflowStep:
        github = self.session.github
        return FindingAcceptance(github, self.arguments.number)


@dataclass(frozen=True)
class FindingShelveStep(CommandStep):
    """
    Builds the step ``finding shelve`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_SHELVE

    def step(self) -> WorkflowStep:
        github = self.session.github
        return FindingShelving(github, self.arguments.number)


@dataclass(frozen=True)
class FindingRejectStep(CommandStep):
    """
    Builds the step ``finding reject`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_REJECT

    def step(self) -> WorkflowStep:
        github = self.session.github
        return FindingRejection(github, self.arguments.number, self.reason)


@dataclass(frozen=True)
class CommentStep(CommandStep):
    """
    Builds the step ``comment`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.COMMENT

    def step(self) -> WorkflowStep:
        return PullRequestComment(self.session.github, self.arguments.number, self.body)


@dataclass(frozen=True)
class ReviewSubmitStep(CommandStep):
    """
    Builds the step ``review submit`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.REVIEW_SUBMIT

    def step(self) -> WorkflowStep:
        return PullRequestReview(
            self.session.github, self.arguments.number, self.body, self.line_comments
        )

    @property
    def line_comments(self) -> list[ReviewLineComment]:
        """
        :return: The comments the file ``--comments-file`` lists, none without one.
        :raises MissingArgumentFileError: If the file does not exist.
        :raises LineCommentsUnreadableError: If it is no JSON list.
        :raises MalformedLineCommentError: If an entry is no comment GitHub takes.
        """
        file = self.arguments.comments_file
        if file is None:
            return []
        text = self.refuse_markers(
            self.read_file(CommandOption.COMMENTS_FILE, file),
            CommandOption.COMMENTS_FILE,
        )
        try:
            listed = json.loads(text)
        except json.JSONDecodeError as unreadable:
            raise LineCommentsUnreadableError(file, str(unreadable)) from unreadable
        if not isinstance(listed, list):
            raise LineCommentsUnreadableError(file, "it holds no list")
        return [ReviewLineComment.from_json(entry) for entry in listed]


@dataclass(frozen=True)
class FindingCommentStep(CommandStep):
    """
    Builds the step ``finding comment`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_COMMENT

    def step(self) -> WorkflowStep:
        board = self.session.findings_board(self.arguments.repository)
        return FindingComment(board, self.arguments.number, self.body)


@dataclass(frozen=True)
class FindingEditStep(CommandStep):
    """
    Builds the step ``finding edit`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_EDIT

    def step(self) -> WorkflowStep:
        board = self.session.findings_board(self.arguments.repository)
        return FindingEdit(
            board,
            self.arguments.number,
            self.title,
            self.body_for_board,
            IssueMoveSuggestion(board.repository, board),
        )


@dataclass(frozen=True)
class FindingExplainStep(CommandStep):
    """
    Builds the step ``finding explain`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_EXPLAIN

    def step(self) -> WorkflowStep:
        board = self.session.findings_board(self.arguments.repository)
        return FindingExplanation(
            board,
            self.arguments.number,
            self.why_it_matters_section,
            IssueMoveSuggestion(board.repository, board),
        )


@dataclass(frozen=True)
class FindingProveStep(CommandStep):
    """
    Builds the step ``finding prove`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_PROVE

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        return FindingProving(
            session.github,
            arguments.number,
            FindingTest.read(session.checkout, arguments.test),
            session.proof_runner(self.interpreter, session.named_branch(arguments.on)),
        )


@dataclass(frozen=True)
class FindingMarkUnprovenStep(CommandStep):
    """
    Builds the step ``finding mark-unproven`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_MARK_UNPROVEN

    def step(self) -> WorkflowStep:
        github = self.session.github
        return FindingUnproving(github, self.arguments.number, self.reason)


@dataclass(frozen=True)
class FindingRecheckStep(CommandStep):
    """
    Builds the step ``finding recheck`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_RECHECK

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        return FindingRecheck(
            session.github,
            session.proof_runner(self.interpreter, session.named_branch(arguments.on)),
            session.trusted_authors,
            arguments.number,
        )


@dataclass(frozen=True)
class FindingCloseStep(CommandStep):
    """
    Builds the step ``finding close`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_CLOSE

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        default_branch = session.default_branch()
        return FindingClosing(
            session.github,
            arguments.number,
            session.proof_runner(self.interpreter, default_branch),
            session.trusted_authors,
            default_branch,
            arguments.fixed_by,
            session.session_log,
        )


@dataclass(frozen=True)
class FindingMarkFixedStep(CommandStep):
    """
    Builds the step ``finding mark-fixed`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_MARK_FIXED

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        return FindingFixRecording(
            session.github,
            arguments.number,
            session.default_branch(),
            arguments.fixed_by,
            session.session_log,
        )


@dataclass(frozen=True)
class FindingAutomateStep(CommandStep):
    """
    Builds the step ``finding automate`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.FINDING_AUTOMATE

    def step(self) -> WorkflowStep:
        return FindingAutomation(self.session.checkout.root)


@dataclass(frozen=True)
class IdeaFileStep(CommandStep):
    """
    Builds the step ``idea file`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.IDEA_FILE

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        category = arguments.category or DefaultDiscussionCategory.IDEAS
        return IdeaFiling(
            session.github,
            DiscussionPosting(session.notes),
            session.remote.repository,
            DiscussionPost(DiscussionCategory(category), self.title, self.body),
        )


@dataclass(frozen=True)
class IdeaCommentStep(CommandStep):
    """
    Builds the step ``idea comment`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.IDEA_COMMENT

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        return IdeaCommenting(
            session.github,
            DiscussionPosting(session.notes),
            session.remote.repository,
            NumberedDiscussionComment(arguments.number, self.body),
        )


@dataclass(frozen=True)
class IdeaPlanStep(CommandStep):
    """
    Builds the step ``idea plan`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.IDEA_PLAN

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        return PlanFiling(
            session.github,
            session.github,
            DiscussionPosting(session.notes),
            session.remote.repository,
            arguments.number,
            self.title,
            self.body,
            self.why_it_matters_section,
        )


# %% tagged comments


@dataclass(frozen=True)
class TagListStep(CommandStep):
    """
    Builds the step ``tag list`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.TAG_LIST

    def step(self) -> WorkflowStep:
        session = self.session
        return TagListing(WaitingTags(session.fresh_tag_source, session.notes))


@dataclass(frozen=True)
class TagShowStep(CommandStep):
    """
    Builds the step ``tag show`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.TAG_SHOW

    def step(self) -> WorkflowStep:
        session = self.session
        return TagShowing(
            WaitingTags(session.tag_source, session.notes), self.arguments.tag
        )


@dataclass(frozen=True)
class TagFileStep(CommandStep):
    """
    Builds the step ``tag file`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.TAG_FILE

    def step(self) -> WorkflowStep:
        session, arguments = self.session, self.arguments
        board = session.findings_board(arguments.repository)
        return TagFiling(
            WaitingTags(session.tag_source, session.notes),
            arguments.tag,
            board,
            IssueMoveSuggestion(board.repository, board),
            arguments.title,
            self.body_for_board,
            self.why_it_matters_section,
            self.priority,
        )


@dataclass(frozen=True)
class TagDismissStep(CommandStep):
    """
    Builds the step ``tag dismiss`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.TAG_DISMISS

    def step(self) -> WorkflowStep:
        session = self.session
        return TagDismissal(
            WaitingTags(session.tag_source, session.notes), self.arguments.tag
        )


# %% cleaning up and other repositories


@dataclass(frozen=True)
class CleanupStep(CommandStep):
    """
    Builds the step ``cleanup`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.CLEANUP

    def step(self) -> WorkflowStep:
        session = self.session
        session.notes.fetch()
        clones = session.foreign_clones
        return Cleanup(
            BranchCleanup(
                session.remote,
                session.kept_branches,
                session.notes,
                session.session_log,
            ),
            None if clones is None else UnusedCloneRemoval(clones),
        )


@dataclass(frozen=True)
class CloneStep(CommandStep):
    """
    Builds the step ``clone`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.CLONE

    def step(self) -> WorkflowStep:
        repository = Repository.parse(self.arguments.repository)
        return RepositoryCloning(
            repository,
            self.session.clone_directory(repository),
            self.session.settings,
        )


@dataclass(frozen=True)
class DispatchStep(CommandStep):
    """
    Builds the step ``dispatch`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.DISPATCH

    def step(self) -> WorkflowStep:
        arguments = self.arguments
        github = self.session.findings_board(arguments.repository)
        return WorkflowDispatch(
            github,
            github.repository,
            arguments.workflow,
            arguments.on or github.default_branch(),
        )


@dataclass(frozen=True)
class RepositoryCreateStep(CommandStep):
    """
    Builds the step ``repository create`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.REPOSITORY_CREATE

    def step(self) -> WorkflowStep:
        repository = Repository.parse(self.arguments.repository)
        return ProjectPublication(
            repository,
            self.session.directory,
            GitHubRepository.from_environment(repository),
            self.session.settings,
            self.message,
            self.arguments.paths,
            repository.clone_addresses,
        )


@dataclass(frozen=True)
class UpstreamStep(CommandStep):
    """
    Builds the step ``upstream`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.UPSTREAM

    def step(self) -> WorkflowStep:
        fork = Repository.parse(self.arguments.repository)
        github = GitHubRepository.from_environment(fork)
        run_by_a_session = ClaudeCodeVariable.COMMAND_MARKER.read() is not None
        if self.arguments.update:
            return UpstreamDescriptionUpdate(
                fork,
                self.arguments.branch,
                github,
                UpstreamDescriptionCopy(
                    github,
                    fork,
                    GitHubRepository.from_environment,
                    TerminalConfirmation(),
                ),
                self.session.settings,
                run_by_a_session,
            )
        return UpstreamProposal(
            fork,
            self.arguments.branch,
            github,
            GitHubRepository.from_environment,
            self.session.settings,
            run_by_a_session,
            self.arguments.onto,
        )


@dataclass(frozen=True)
class IssueUpstreamStep(CommandStep):
    """
    Builds the step ``issue upstream`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.ISSUE_UPSTREAM

    def step(self) -> WorkflowStep:
        fork = Repository.parse(self.arguments.repository)
        github = GitHubRepository.from_environment(fork)
        return IssueUpstreamMove(
            fork,
            self.arguments.number,
            github,
            github,
            GitHubRepository.from_environment,
            self.session.settings,
            TerminalConfirmation(),
            run_by_a_session=ClaudeCodeVariable.COMMAND_MARKER.read() is not None,
            follows_template=self.arguments.follows_template,
            proof_authors={self.session.settings.owner, github.authenticated_login()},
        )


# %% review threads


@dataclass(frozen=True)
class ReviewListStep(CommandStep):
    """
    Builds the step ``review list`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.REVIEW_LIST

    def step(self) -> WorkflowStep:
        session = self.session
        return ReviewThreadListing(
            session.work_branch_pull_request,
            session.thread_source,
            session.github,
            session.upstream_reviews,
        )


@dataclass(frozen=True)
class ReviewAddressedStep(CommandStep):
    """
    Builds the step ``review addressed`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.REVIEW_ADDRESSED

    def step(self) -> WorkflowStep:
        session = self.session
        return ReviewAddressing(
            session.work_branch_pull_request,
            session.github,
            self.arguments.address,
            self.body,
            session.upstream_reviews,
        )


@dataclass(frozen=True)
class ReviewReplyStep(CommandStep):
    """
    Builds the step ``review reply`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.REVIEW_REPLY

    def step(self) -> WorkflowStep:
        session = self.session
        return ReviewReply(
            session.work_branch_pull_request,
            session.thread_source,
            session.review_writer,
            self.arguments.comment,
            self.body,
        )


@dataclass(frozen=True)
class ReviewResolveStep(CommandStep):
    """
    Builds the step ``review resolve`` asks for.
    """

    @classproperty
    def command(cls) -> RunnableCommand:
        return RunnableCommand.REVIEW_RESOLVE

    def step(self) -> WorkflowStep:
        session = self.session
        return ReviewResolution(
            session.work_branch_pull_request,
            session.thread_source,
            session.review_writer,
            self.arguments.comment,
        )
