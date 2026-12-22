"""
Tests for :mod:`github_workflow.labels` and the finding labels: GitHub accepts every
label the workflow creates.
"""

from __future__ import annotations

import pytest
from domain_model.github.labels import GitHubLabel

from github_workflow.findings import FindingLabel
from github_workflow.labels import IssueLabel, PullRequestLabel, UpstreamLabel

# %% descriptions


@pytest.mark.parametrize(
    "label",
    [*FindingLabel.every_label, *IssueLabel, *PullRequestLabel, *UpstreamLabel],
    ids=str,
)
def test_a_label_s_description_is_no_longer_than_github_accepts(
    label: GitHubLabel,
) -> None:
    assert len(label.description) <= GitHubLabel.longest_description
