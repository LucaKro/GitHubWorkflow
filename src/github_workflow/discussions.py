"""
Discussions posted through the repository's Actions: a session queues each post on the
notes branch, with the workflow posting it, since a cloud session cannot write
Discussions itself. Ideas and comments on them are posted this way, and the session log
is kept this way.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from domain_model.git.revisions import BranchName, TextFiles
from domain_model.github.discussions import (
    DefaultDiscussionCategory,
    DiscussionCategory,
)
from domain_model.github.repository_client import RepositoryDiscussions
from domain_model.repository import Repository

from github_workflow.checkout import ProjectCheckout
from github_workflow.exceptions import DiscussionsDisabledError
from github_workflow.locations import NotesFile, WorkflowTemplate
from github_workflow.notes.branch import NotesBranch
from github_workflow.workflow_step import SessionLog, WorkflowStep
from github_workflow.workflow_templates import NotesBranchWorkflow, PostingPlaceholder

# %% vocabulary


class DiscussionPostKey(StrEnum):
    """
    The keys of a queued post, as the posting script reads them.
    """

    CATEGORY = "category"
    """
    The category it is posted in, by name.
    """

    TITLE = "title"
    """
    Its title.
    """

    BODY = "body"
    """
    Its text, in Markdown.
    """

    KIND = "kind"
    """
    What it is, a new discussion when absent.
    """

    INTRODUCTION = "introduction"
    """
    The text a comment's discussion is started with when it does not exist yet.
    """

    NUMBER = "number"
    """
    The number of the discussion a numbered comment goes on.
    """


class DiscussionPostKind(StrEnum):
    """
    What a queued post is, other than a new discussion.
    """

    COMMENT = "comment"
    """
    A comment on the discussion its title names.
    """

    NUMBERED_COMMENT = "numbered-comment"
    """
    A comment on the discussion its number names.
    """


class DiscussionTitle(StrEnum):
    """
    The discussions the workflow keeps.
    """

    SESSION_LOG = "Session log"
    """
    What sessions did without asking, one comment per entry.
    """


# %% posts


class QueuedPost(ABC):
    """
    Something queued for the posting script to post to the repository's Discussions.
    """

    @abstractmethod
    def fields(self) -> dict[DiscussionPostKey, str | int]:
        """:return: The post's fields, by the key the posting script reads each by."""

    @property
    @abstractmethod
    def described(self) -> str:
        """
        What the post is, as the line queueing it names it.
        """

    def to_json(self) -> str:
        """:return: The post as the posting script reads it."""
        return json.dumps(self.fields(), indent=2)


@dataclass(frozen=True)
class DiscussionPost(QueuedPost):
    """
    One discussion to be posted.
    """

    category: DiscussionCategory
    """
    The category it is posted in.
    """

    title: str
    """
    Its title.
    """

    body: str
    """
    Its text, in Markdown.
    """

    def fields(self) -> dict[DiscussionPostKey, str | int]:
        return {
            DiscussionPostKey.CATEGORY: self.category,
            DiscussionPostKey.TITLE: self.title,
            DiscussionPostKey.BODY: self.body,
        }

    @property
    def described(self) -> str:
        return f"the discussion {self.title!r} in {self.category}"


@dataclass(frozen=True)
class DiscussionComment(DiscussionPost):
    """
    A comment on the oldest discussion titled :attr:`title` in :attr:`category`, which
    is started with :attr:`introduction` when there is none.
    """

    introduction: str
    """
    The text the discussion is started with when it does not exist yet.
    """

    def fields(self) -> dict[DiscussionPostKey, str | int]:
        return {
            **super().fields(),
            DiscussionPostKey.KIND: DiscussionPostKind.COMMENT,
            DiscussionPostKey.INTRODUCTION: self.introduction,
        }

    @property
    def described(self) -> str:
        return f"a comment on the discussion {self.title!r}"


@dataclass(frozen=True)
class NumberedDiscussionComment(QueuedPost):
    """
    A comment on the discussion :attr:`number` names.
    """

    number: int
    """
    The discussion's number.
    """

    body: str
    """
    The comment's text, in Markdown.
    """

    def fields(self) -> dict[DiscussionPostKey, str | int]:
        return {
            DiscussionPostKey.KIND: DiscussionPostKind.NUMBERED_COMMENT,
            DiscussionPostKey.NUMBER: self.number,
            DiscussionPostKey.BODY: self.body,
        }

    @property
    def described(self) -> str:
        return f"a comment on discussion #{self.number}"


@dataclass(frozen=True)
class DiscussionPosting:
    """
    Posts queued on the notes branch together with the Actions workflow that posts them
    whenever the branch is pushed.
    """

    notes: NotesBranch
    """
    The notes branch, which carries the posts and the workflow.
    """

    def queue(self, post: QueuedPost) -> None:
        """
        :param post: What to post, after those queued before it.
        """
        workflow = NotesBranchWorkflow.POSTING.files(
            self.notes.branch.name,
            {PostingPlaceholder.POSTS_DIRECTORY: str(NotesFile.DISCUSSION_POSTS)},
        )
        self.notes.fetch()
        self.notes.write(
            TextFiles(
                {
                    NotesFile.DISCUSSION_POSTS
                    / NotesBranch.queued_file_name(): post.to_json()
                }
            ).combine(workflow),
            f"Queue {post.described}",
        )


# %% ideas


@dataclass(frozen=True)
class DiscussionQueueing(WorkflowStep, ABC):
    """
    A post queued to be posted to the repository's Discussions.
    """

    discussions: RepositoryDiscussions
    """
    Says whether the repository has Discussions turned on.
    """

    posting: DiscussionPosting
    """
    Queues the post.
    """

    repository: Repository
    """
    The repository whose Discussions it is posted to.
    """

    post: QueuedPost
    """
    What is posted.
    """

    def run(self) -> str:
        """
        :raises DiscussionsDisabledError: If the repository has Discussions turned off.
        """
        if not self.discussions.discussions_enabled():
            raise DiscussionsDisabledError(self.repository)
        self.posting.queue(self.post)
        return (
            f"queued {self.post.described} for the discussions of {self.repository}; "
            f"the repository's Actions post it within a minute or two, as "
            f"github-actions[bot]"
        )


@dataclass(frozen=True)
class IdeaFiling(DiscussionQueueing):
    """
    An idea, not a finding, queued to be posted to the repository's Discussions.
    """

    post: DiscussionPost
    """
    The idea.
    """


@dataclass(frozen=True)
class IdeaCommenting(DiscussionQueueing):
    """
    A comment on an idea, or any other discussion, queued to be posted to it.
    """

    post: NumberedDiscussionComment
    """
    The comment.
    """


# %% the session log


@dataclass(frozen=True)
class DiscussionSessionLog(SessionLog):
    """
    The session log as a discussion of the repository's, one comment per entry, each
    with its time and the branch the session works on. Nothing is entered where the
    repository has Discussions turned off.
    """

    discussions: RepositoryDiscussions
    """
    Says whether the repository has Discussions turned on.
    """

    posting: DiscussionPosting
    """
    Queues the entries.
    """

    branch: BranchName | None
    """
    The branch the session works on, ``None`` when it works on none.
    """

    category: DiscussionCategory = DefaultDiscussionCategory.GENERAL
    """
    The category the log discussion is in.
    """

    title: str = DiscussionTitle.SESSION_LOG
    """
    The log discussion's title.
    """

    @classmethod
    def from_checkout(
        cls,
        discussions: RepositoryDiscussions,
        checkout: ProjectCheckout,
        notes: NotesBranch,
    ) -> DiscussionSessionLog:
        """
        :param discussions: Says whether the repository has Discussions turned on.
        :param checkout: The checkout the session works in.
        :param notes: The notes branch, which queues the entries.
        :return: The session log of a session working on the checked-out branch.
        """
        checked_out = checkout.working_tree.checked_out_branch()
        return cls(
            discussions,
            DiscussionPosting(notes),
            None if checked_out is None else checked_out.name,
        )

    def enter(self, action: str) -> None:
        if not self.discussions.discussions_enabled():
            return
        written = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        where = f" on `{self.branch}`" if self.branch else ""
        self.posting.queue(
            DiscussionComment(
                self.category,
                self.title,
                f"{written}{where}: {action}",
                WorkflowTemplate.SESSION_LOG_INTRODUCTION.read_text(),
            )
        )
