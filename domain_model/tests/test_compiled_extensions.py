"""
Tests for :mod:`domain_model.compiled_extensions`: the packages of a project's copy, and
where an interpreter has them installed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from domain_model.compiled_extensions import ExtensionSupply, InstalledPackages

# %% the packages of a copy


def add_package(root: Path, *parts: str) -> Path:
    """
    :param root: The directory to add it below.
    :param parts: The package's directory below that.
    :return: The package's directory, made a package.
    """
    directory = root.joinpath(*parts)
    directory.mkdir(parents=True)
    (directory / "__init__.py").touch()
    return directory


def test_packages_are_named_past_the_namespaces_they_are_in(tmp_path: Path):
    member = tmp_path / "member-project"
    package = add_package(member, "src", "namespace", "events")
    add_package(package, "inner")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["member-project"]\n'
    )

    [found] = ExtensionSupply(sys.executable, tmp_path).packages()

    assert (found.project, found.directory, found.import_name) == (
        member,
        package,
        "namespace.events",
    )


# %% where they are installed


def test_an_interpreter_says_where_it_has_a_package(tmp_path: Path):
    located = InstalledPackages.locate(
        sys.executable, ["json", "missing.package"], tmp_path
    )

    assert located.directories == {"json": Path(json.__file__).parent}


def test_an_interpreter_that_cannot_run_has_no_package(tmp_path: Path):
    located = InstalledPackages.locate(str(tmp_path / "gone"), ["json"], tmp_path)

    assert located == InstalledPackages({}, ())
