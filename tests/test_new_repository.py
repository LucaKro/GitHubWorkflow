"""
Tests for :mod:`github_workflow.new_repository`: a project put on GitHub as a new
repository of the owner's.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from domain_model.environment import GitIdentityVariable
from domain_model.git.commands import GitCommandRunner
from domain_model.github.repository_client import RepositoryCreation
from domain_model.repository import Repository

from github_workflow.exceptions import (
    AlreadyARepositoryError,
    AssistantCreditError,
    ForeignRepositoryError,
)
from github_workflow.new_repository import ProjectPublication
from github_workflow.settings import WorkflowSettings

from .repositories_by_owner import RepositoriesByOwner

# %% helpers


@dataclass(frozen=True)
class BareRepositoryCreation(RepositoryCreation):
    """
    Creates the repository as a bare one on this machine.
    """

    location: Path
    """
    Where it is created.
    """

    def create_private(self) -> None:
        self.location.mkdir()
        GitCommandRunner(self.location).run("init", "--quiet", "--bare")


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Commits are authored by a person.
    """
    for variable in GitIdentityVariable:
        is_address = variable.endswith("EMAIL")
        value = "person@example.com" if is_address else "A Person"
        monkeypatch.setenv(variable, value)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """:return: A project in no repository, with a file and one not to be committed."""
    directory = tmp_path / "project"
    directory.mkdir()
    (directory / "README.md").write_text("A project\n")
    (directory / "secrets.txt").write_text("secret\n")
    return directory


def publication(
    project: Path, settings: WorkflowSettings, owner: str | None = None
) -> ProjectPublication:
    """
    :param project: The project's root.
    :param settings: The workflow's settings.
    :param owner: Whose repository it becomes, the owner's when ``None``.
    :return: Its publication, to a bare repository beside it.
    """
    bare = project.parent / "published.git"
    return ProjectPublication(
        Repository(owner or settings.owner, "project"),
        project,
        BareRepositoryCreation(bare),
        settings,
        "Start",
        [Path("README.md")],
        (str(bare),),
    )


# %% publishing


def test_a_project_is_pushed_with_the_files_named_alone(
    project: Path, settings: WorkflowSettings, person: None
) -> None:
    step = publication(project, settings)

    step.run()

    published = GitCommandRunner(step.creation.location)
    listed = published.run("ls-tree", "--name-only", step.first_branch)
    assert listed == "README.md"


def test_a_project_with_a_remote_is_refused(
    project: Path, settings: WorkflowSettings, person: None
) -> None:
    publication(project, settings).run()

    with pytest.raises(AlreadyARepositoryError):
        publication(project, settings).run()


def test_a_directory_inside_a_repository_is_refused(
    repositories: RepositoriesByOwner, owned_url: str, settings: WorkflowSettings
) -> None:
    inside = repositories.clone(owned_url, "mine").root / "inside"
    inside.mkdir()

    with pytest.raises(AlreadyARepositoryError):
        publication(inside, settings).run()


def test_somebody_else_s_repository_is_not_created(
    project: Path, settings: WorkflowSettings
) -> None:
    step = publication(project, settings, RepositoriesByOwner.foreign_owner)

    with pytest.raises(ForeignRepositoryError):
        step.run()

    assert not (project / ".git").exists()


def test_nothing_is_created_for_a_commit_crediting_an_assistant(
    project: Path,
    settings: WorkflowSettings,
    person: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for variable in GitIdentityVariable:
        if variable.endswith("EMAIL"):
            monkeypatch.setenv(variable, "assistant@anthropic.com")
    step = publication(project, settings)

    with pytest.raises(AssistantCreditError):
        step.run()

    assert not step.creation.location.exists()
