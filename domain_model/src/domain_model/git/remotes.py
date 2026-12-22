"""
A checkout's remotes, their branches and what a fetch of them keeps, and every push,
built as a :class:`ProposedPush` so whether published history may be rewritten is
decided in one place.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, fields
from enum import StrEnum

from domain_model.git.commands import GitCommandResult, GitCommandRunner
from domain_model.class_property import classproperty
from domain_model.git.exceptions import (
    MalformedReferenceUpdateError,
    MalformedRepositoryBranchError,
)
from domain_model.git.options import (
    FetchOption,
    LsRemoteOption,
    PushOption,
    ReflogOption,
    ReflogReadingCommand,
    RemoteOption,
    RemoteReadingCommand,
    RemoteWritingCommand,
    SymbolicRefOption,
    UpdateRefOption,
)
from domain_model.git.references import ReferenceNamespace, SpecialReference
from domain_model.git.revisions import (
    BranchName,
    BranchTip,
    Commit,
    CommitHash,
    LocalBranch,
    Revision,
)
from domain_model.git.subcommands import GitSubcommand
from domain_model.repository import Repository

# %% remotes


class RemoteName(StrEnum):
    """
    The remote names tools give a meaning of their own.
    """

    ORIGIN = "origin"
    """
    The remote a clone starts with, as git names it.
    """

    UPSTREAM = "upstream"
    """
    The remote reaching the repository a fork was forked from, as ``gh repo fork``
    names it.
    """


@dataclass(frozen=True)
class Remote:
    """
    One remote of a checkout, and the GitHub repository it pushes to.
    """

    git: GitCommandRunner
    """
    Runs git in the checkout the remote belongs to.
    """

    name: str
    """
    The remote's name, under which the checkout keeps its remote-tracking branches.
    """

    push_url: str
    """
    The URL a push to it goes to.
    """

    repository: Repository | None
    """
    The repository the push URL names, ``None`` when it names none.
    """

    @classmethod
    def read_configured(cls, git: GitCommandRunner) -> list[Remote]:
        """
        :param git: Runs git in a checkout.
        :return: Every remote the checkout configures, in the order git lists them.
        """
        return [
            cls.from_push_url(
                git,
                name,
                git.run(
                    GitSubcommand.REMOTE,
                    RemoteReadingCommand.GET_URL,
                    RemoteOption.PUSH,
                    name,
                ),
            )
            for name in git.run(GitSubcommand.REMOTE).split()
        ]

    @classmethod
    def from_push_url(cls, git: GitCommandRunner, name: str, url: str) -> Remote:
        """
        :param git: Runs git in a checkout.
        :param name: The remote's name, or the URL git was given when the push names no
            remote.
        :param url: The URL a push to it goes to.
        :return: The remote, with the repository its URL names.
        """
        repository = (
            Repository.from_remote_url(url)
            if Repository.names_a_repository(url)
            else None
        )
        return cls(git, name, url, repository)

    @classmethod
    def configure(cls, git: GitCommandRunner, name: str, url: str) -> Remote:
        """
        Add a remote to a checkout.

        :param git: Runs git in the checkout.
        :param name: The remote's name.
        :param url: Where it is fetched from and pushed to.
        :return: The remote.
        :raises GitCommandFailed: If the checkout has a remote of that name.
        """
        git.run(GitSubcommand.REMOTE, RemoteWritingCommand.ADD, name, url)
        return cls.from_push_url(git, name, url)

    @property
    def location(self) -> str:
        """:return: How git is told to reach the remote."""
        return self.name

    def fetched_repository(self) -> Repository | None:
        """
        :return: The repository a fetch from the remote reaches, which a push need
            not; ``None`` when its URL names none.
        """
        url = self.git.run(
            GitSubcommand.REMOTE, RemoteReadingCommand.GET_URL, self.name
        )
        if not Repository.names_a_repository(url):
            return None
        return Repository.from_remote_url(url)

    def branch(self, name: BranchName) -> RemoteBranch:
        """
        :param name: A branch's name.
        :return: The branch of that name on this remote.
        """
        return RemoteBranch(self, name)

    def fetch(self, *branches: RemoteBranch) -> None:
        """
        Refresh what the checkout knows about the remote.

        :param branches: Branches of this remote to fetch; all of them when none is
            given.
        :raises GitCommandFailed: If the remote cannot be reached.
        """
        names = [branch.name for branch in branches]
        self.git.run(GitSubcommand.FETCH, FetchOption.QUIET, self.location, *names)

    def branch_tips(self) -> list[BranchTip]:
        """
        :return: Each branch the remote has, and the commit it is at, in the order the
            remote lists them.
        :raises GitCommandFailed: If the remote cannot be reached.
        """
        listed = self.git.run(
            GitSubcommand.LS_REMOTE, LsRemoteOption.HEADS, self.location
        )
        return [
            BranchTip(
                BranchName(reference.removeprefix(ReferenceNamespace.BRANCHES)),
                CommitHash(commit),
            )
            for commit, reference in (line.split() for line in listed.splitlines())
        ]

    def default_branch(self) -> RemoteBranch | None:
        """
        :return: The branch the remote's ``HEAD`` names, as the remote answers, or as
            last fetched when it cannot be reached; ``None`` when neither knows.
        """
        branches = ReferenceNamespace.BRANCHES
        head = SpecialReference.CHECKED_OUT
        listed = self.git.attempt(
            GitSubcommand.LS_REMOTE,
            LsRemoteOption.SYMBOLIC_REFERENCES,
            self.location,
            head,
        )
        for line in listed.output.splitlines() if listed.succeeded else []:
            target, _, name = line.partition("\t")
            if name == head and target.startswith(f"ref: {branches}"):
                return self.branch(BranchName(target.removeprefix(f"ref: {branches}")))
        tracking = f"{ReferenceNamespace.REMOTE_TRACKING_BRANCHES}{self.name}/"
        fetched = self.git.attempt(
            GitSubcommand.SYMBOLIC_REF, SymbolicRefOption.QUIET, f"{tracking}{head}"
        )
        if not fetched.succeeded:
            return None
        return self.branch(BranchName(fetched.output.removeprefix(tracking)))

    def delete_branches(self, tips: Sequence[BranchTip]) -> list[BranchName]:
        """
        Delete branches from the remote in one push, each only while it is still at the
        commit given.

        :param tips: Each branch to delete, and the commit it must still be at.
        :return: The branches not deleted, in the order given: those that moved, and
            those the remote refused.
        """
        if not tips:
            return []
        leases = [
            f"{PushOption.FORCE_WITH_LEASE}={tip.branch.reference}:{tip.commit}"
            for tip in tips
        ]
        deletions = [f":{tip.branch.reference}" for tip in tips]
        pushed = self.git.attempt(
            GitSubcommand.PUSH,
            PushOption.PORCELAIN,
            *leases,
            self.location,
            *deletions,
        )
        deleted = {
            columns[1].partition(":")[2]
            for columns in (
                line.split("\t") for line in pushed.standard_output.splitlines()
            )
            if len(columns) > 1 and columns[0] == PushFlag.DELETED
        }
        return [tip.branch for tip in tips if tip.branch.reference not in deleted]


@dataclass(frozen=True)
class UnconfiguredRemote(Remote):
    """
    A remote the checkout does not configure, reached by its URL, whose branches are
    fetched under its name all the same.
    """

    @property
    def location(self) -> str:
        return self.push_url


class CredentialRefusal(StrEnum):
    """
    The words of git's failures to reach a remote for lack of a credential.
    """

    NO_USERNAME = "could not read Username"
    """
    Nothing supplies a login over HTTPS.
    """

    NO_PASSWORD = "could not read Password"
    """
    Nothing supplies a password over HTTPS.
    """

    REJECTED = "Authentication failed"
    """
    The login supplied over HTTPS is not accepted.
    """

    NO_KEY = "Permission denied (publickey"
    """
    No SSH key is accepted.
    """

    @classmethod
    def explains(cls, error_output: str) -> bool:
        """
        :param error_output: What a failed git command said.
        :return: Whether it failed for lack of a credential.
        """
        return any(refusal in error_output for refusal in cls)


# %% a branch on a remote


class TrackingSetting(StrEnum):
    """
    The settings of a local branch naming the remote's branch it tracks.
    """

    REMOTE = "remote"
    """
    The remote's name, ``.`` for the checkout itself.
    """

    REFERENCE = "merge"
    """
    The branch's full reference on the remote.
    """


@dataclass(frozen=True)
class RepositoryBranch:
    """
    A branch of a GitHub repository, written ``owner/name:branch``.
    """

    repository: Repository
    """
    The repository.
    """

    branch: BranchName
    """
    Its branch.
    """

    @classproperty
    def separator(cls) -> str:
        """
        What stands between the repository and the branch, as GitHub writes a branch of
        another fork.
        """
        return ":"

    @classmethod
    def parse(cls, text: str) -> RepositoryBranch:
        """
        :param text: A branch of a repository, as ``owner/name:branch``.
        :return: It.
        :raises MalformedRepositoryBranchError: If it names no repository or no
            branch.
        """
        repository, separator, branch = text.partition(cls.separator)
        if not separator or not branch or not Repository.is_full_name(repository):
            raise MalformedRepositoryBranchError(text)
        return cls(Repository.parse(repository), BranchName(branch))

    @property
    def full_name(self) -> str:
        """
        The branch, as ``owner/name:branch``.
        """
        return f"{self.repository.full_name}{self.separator}{self.branch}"


class TrackingReferenceWrite(StrEnum):
    """
    How the reflog names a write of a remote-tracking branch from its remote, compared
    as the start of the entry.
    """

    FETCH = "fetch"
    """
    A fetch stored the branch.
    """

    PULL = "pull"
    """
    A pull stored the branch.
    """

    PUSH = "update by push"
    """
    A push sent the branch.
    """


@dataclass(frozen=True)
class RemoteBranch:
    """
    One branch on one remote, as the remote has it now.
    """

    remote: Remote
    """
    The remote it is on.
    """

    name: BranchName
    """
    The branch's name on the remote.
    """

    @classmethod
    def from_tracking_settings(cls, branch: LocalBranch) -> RemoteBranch | None:
        """
        :param branch: A branch of a checkout.
        :return: The remote's branch it is set to track, ``None`` when it tracks none,
            or one of the checkout's own.
        """
        remote_name = branch.read_setting(TrackingSetting.REMOTE)
        reference = branch.read_setting(TrackingSetting.REFERENCE)
        remote = next(
            (
                configured
                for configured in Remote.read_configured(branch.git)
                if configured.name == remote_name
            ),
            None,
        )
        if remote is None or reference is None:
            return None
        return remote.branch(
            BranchName(reference.removeprefix(ReferenceNamespace.BRANCHES))
        )

    @property
    def reference(self) -> str:
        """:return: The branch's full reference, as the remote has it."""
        return self.name.reference

    @property
    def tracking_branch(self) -> RemoteTrackingBranch:
        """:return: Where the checkout keeps the branch as last fetched."""
        return RemoteTrackingBranch(self)

    def fetch(self) -> GitCommandResult:
        """
        Fetch the branch into its remote-tracking branch, leaving ``FETCH_HEAD`` alone.

        :return: The finished fetch, whose failure is an expected outcome.
        """
        return self.remote.git.attempt(
            GitSubcommand.FETCH,
            FetchOption.QUIET,
            FetchOption.NO_WRITE_FETCH_HEAD,
            self.remote.location,
            f"+{self.reference}:{self.tracking_branch.revision_name}",
        )

    def tip(self) -> CommitHash | None:
        """
        :return: The commit the branch is at on the remote, ``None`` when the remote has
            no such branch.
        :raises GitCommandFailed: If the remote cannot be reached.
        """
        listed = self.remote.git.run(
            GitSubcommand.LS_REMOTE, self.remote.location, self.reference
        )
        return next(
            (
                CommitHash(commit)
                for commit, reference in (line.split() for line in listed.splitlines())
                if reference == self.reference
            ),
            None,
        )

    def exists(self) -> bool:
        """
        :return: Whether the remote has the branch.
        :raises GitCommandFailed: If the remote cannot be reached.
        """
        return self.tip() is not None

    def delete(self) -> GitCommandResult:
        """:return: The finished push deleting the branch, whose failure the caller
        reports."""
        return ProposedPush(self, None).publish()


@dataclass(frozen=True)
class RemoteTrackingBranch(Revision):
    """
    A branch of a remote as the checkout last fetched it, which may lag the remote or
    not exist yet.
    """

    branch: RemoteBranch
    """
    The branch on the remote.
    """

    @property
    def git(self) -> GitCommandRunner:
        """:return: Runs git in the checkout the branch was fetched into."""
        return self.branch.remote.git

    @property
    def revision_name(self) -> str:
        return (
            f"{ReferenceNamespace.REMOTE_TRACKING_BRANCHES}"
            f"{self.branch.remote.name}/{self.branch.name}"
        )

    def delete(self) -> None:
        """
        Forget the branch as last fetched, as when the remote no longer has it.
        """
        self.git.attempt(
            GitSubcommand.UPDATE_REF, UpdateRefOption.DELETE, self.revision_name
        )

    def recorded_commits(self) -> list[Commit]:
        """
        :return: Every commit its reflog says it was at, the latest first; none when it
            has no reflog, as after a clone.
        """
        reflog = self.git.attempt(
            GitSubcommand.REFLOG,
            ReflogReadingCommand.SHOW,
            ReflogOption.COMMITS,
            self.revision_name,
        )
        hashes = reflog.output.splitlines() if reflog.succeeded else []
        return [Commit(self.git, CommitHash(hash)) for hash in dict.fromkeys(hashes)]

    def was_fetched_or_pushed(self) -> bool:
        """:return: Whether a fetch, a pull or a push ever wrote it, as its reflog says."""
        reflog = self.git.attempt(
            GitSubcommand.REFLOG,
            ReflogReadingCommand.SHOW,
            ReflogOption.SUBJECTS,
            self.revision_name,
        )
        entries = reflog.output.splitlines() if reflog.succeeded else []
        writes = tuple(TrackingReferenceWrite)
        return any(entry.startswith(writes) for entry in entries)


# %% what a push is allowed to overwrite


class PushFlag(StrEnum):
    """
    The flag ``git push --porcelain`` starts each reference's line with.
    """

    DELETED = "-"
    """
    The reference was deleted.
    """


@dataclass(frozen=True)
class ProposedPush:
    """
    One publication, and whether it is authorised to overwrite what is published.

    Every push is built here, so whether history may be rewritten is decided once rather
    than at each call.
    """

    destination: RemoteBranch
    """
    The branch on the remote that the push changes.
    """

    source: Revision | None
    """
    What the branch is set to, ``None`` to delete it.
    """

    with_lease: bool = False
    """
    Whether published history may be overwritten, and then only if the remote is where
    this checkout last saw it.
    """

    sets_upstream: bool = False
    """
    Whether the local branch published then tracks the branch it was published to.
    """

    runs_push_hook: bool = True
    """
    Whether the checkout's ``pre-push`` hook may refuse the push.
    """

    @property
    def refspec(self) -> str:
        """:return: What the push publishes, as ``<source>:<destination>``."""
        source = "" if self.source is None else self.source.revision_name
        return f"{source}:{self.destination.reference}"

    def publish(self) -> GitCommandResult:
        """
        Run the push, forcing only where it says it is authorised.

        :return: The finished push, whose failure the caller reports rather than forces.
        """
        lease = [PushOption.FORCE_WITH_LEASE] if self.with_lease else []
        upstream = [PushOption.SET_UPSTREAM] if self.sets_upstream else []
        hook = [] if self.runs_push_hook else [PushOption.NO_VERIFY]
        remote = self.destination.remote
        return remote.git.attempt(
            GitSubcommand.PUSH,
            PushOption.QUIET,
            *lease,
            *upstream,
            *hook,
            remote.location,
            self.refspec,
        )


# %% what a push changes


@dataclass(frozen=True)
class ReferenceUpdate:
    """
    One reference a push is about to change, as git describes it to a ``pre-push``
    hook.
    """

    local_reference: str
    """
    The local reference pushed, ``(delete)`` when the push deletes the remote one.
    """

    local_commit: CommitHash
    """
    The commit pushed, all zeros when the push deletes.
    """

    remote_reference: str
    """
    The reference on the remote that the push changes.
    """

    remote_commit: CommitHash
    """
    The commit the remote reference is at, all zeros when it does not exist yet.
    """

    @classmethod
    def from_line(cls, line: str) -> ReferenceUpdate:
        """
        :param line: One line of a ``pre-push`` hook's input.
        :return: The update it describes.
        :raises MalformedReferenceUpdateError: If the line does not hold one field per
            attribute.
        """
        words = line.split()
        if len(words) != len(fields(cls)):
            raise MalformedReferenceUpdateError(line)
        local_reference, local_commit, remote_reference, remote_commit = words
        return cls(
            local_reference,
            CommitHash(local_commit),
            remote_reference,
            CommitHash(remote_commit),
        )
