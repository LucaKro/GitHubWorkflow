"""
Tests for :mod:`github_workflow.actions`: an Actions workflow started on a branch.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from domain_model.git.revisions import BranchName
from domain_model.github.repository_client import DispatchableWorkflows
from domain_model.github.rest_models import Workflow, WorkflowRun
from domain_model.github.vocabulary import WorkflowState

from github_workflow.actions import WorkflowDispatch
from github_workflow.exceptions import UnknownWorkflowError

from .scratch_github import ScratchGitHub

# %% starting one


@dataclass(frozen=True)
class DocumentationWorkflow(DispatchableWorkflows):
    """
    A repository with one workflow, recording where it is started.
    """

    started: list[tuple[str, BranchName]] = field(default_factory=list)
    """
    The file and branch of each start.
    """

    def workflows(self) -> list[Workflow]:
        path = ".github/workflows/docs.yml"
        return [Workflow("Build Documentation", path, WorkflowState.ACTIVE)]

    def branch_runs(self, branch: BranchName) -> list[WorkflowRun]:
        return []

    def dispatch_workflow(self, workflow: Workflow, branch: BranchName) -> None:
        self.started.append((workflow.file_name, branch))


@pytest.mark.parametrize("named", ["Build Documentation", "docs.yml"])
def test_a_workflow_is_started_by_its_name_or_its_file_s(named: str) -> None:
    workflows, branch = DocumentationWorkflow(), BranchName("docs")

    WorkflowDispatch(workflows, ScratchGitHub.owned, named, branch).run()

    assert workflows.started == [("docs.yml", branch)]


def test_a_workflow_the_repository_lacks_is_refused() -> None:
    workflows = DocumentationWorkflow()

    with pytest.raises(UnknownWorkflowError):
        WorkflowDispatch(
            workflows, ScratchGitHub.owned, "other.yml", BranchName("docs")
        ).run()

    assert workflows.started == []
