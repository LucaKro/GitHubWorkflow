"""
Tests for :mod:`domain_model.github.issue_references`: bare issue numbers in Markdown
name their repository once the text moves to another.
"""

from __future__ import annotations

from domain_model.github.issue_references import IssueReferences
from domain_model.repository import Repository

from .dataset.locations import DatasetLocation

# %% qualifying references


def test_bare_numbers_outside_code_name_their_repository() -> None:
    relative = DatasetLocation.RELATIVE_REFERENCES.read_text()

    qualified = IssueReferences(relative).qualify(Repository("LucaKro", "cramera"))

    assert qualified == DatasetLocation.QUALIFIED_REFERENCES.read_text()


def test_text_without_bare_numbers_is_kept() -> None:
    text = "Nothing to see in AICOR-Solutions/cramera#7 or `#8`."

    assert IssueReferences(text).qualify(Repository("LucaKro", "cramera")) == text


def test_the_numbers_a_text_names_leave_out_code_and_other_repositories() -> None:
    text = "See #3 and #4, `#5`, other/project#6 and #3 again."

    assert IssueReferences(text).numbers() == [3, 4]


def test_a_repository_s_numbers_are_found_however_they_are_written() -> None:
    fork = Repository("an-owner", "project")
    text = f"#1, {fork}#2, {fork.issue_url(3)}, {fork.pull_request_url(4)}, other/x#5"

    assert IssueReferences(text).numbers_naming(fork) == {1, 2, 3, 4}
