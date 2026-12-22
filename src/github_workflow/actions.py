"""
Starting an Actions workflow of one of the owner's repositories by hand.
"""

from __future__ import annotations

from dataclasses import dataclass

from domain_model.git.revisions import BranchName
from domain_model.github.repository_client import DispatchableWorkflows
from domain_model.repository import Repository

from github_workflow.exceptions import UnknownWorkflowError
from github_workflow.workflow_step import WorkflowStep

# %% starting a workflow


@dataclass(frozen=True)
class WorkflowDispatch(WorkflowStep):
    """
    An Actions workflow of the owner's started on a branch, on the person's word.
    """

    workflows: DispatchableWorkflows
    """
    The repository's workflows.
    """

    repository: Repository
    """
    The repository.
    """

    workflow: str
    """
    The workflow's name, its file or its file's name.
    """

    branch: BranchName
    """
    The branch it runs on.
    """

    def run(self) -> str:
        """
        :raises UnknownWorkflowError: If the repository has no such workflow.
        """
        present = self.workflows.workflows()
        named = [
            workflow
            for workflow in present
            if self.workflow in (workflow.name, workflow.path, workflow.file_name)
        ]
        if not named:
            raise UnknownWorkflowError(
                self.workflow,
                self.repository,
                tuple(workflow.file_name for workflow in present),
            )
        self.workflows.dispatch_workflow(named[0], self.branch)
        return (
            f"started {named[0].name} on {self.branch}: {self.repository.actions_url}"
        )
