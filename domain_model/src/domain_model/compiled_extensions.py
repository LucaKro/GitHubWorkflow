"""
The compiled extensions of a project's packages, which a build leaves beside the sources
and git does not track: those of an interpreter's installation supplied to a copy of the
project's tracked files.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from domain_model.commands import CommandRunner
from domain_model.environment import PythonVariable
from domain_model.locations import PackageLocation, PythonProjectFile
from domain_model.python_project import PackageDirectories

# %% what an extension is built from


class NativeSourceSuffix(StrEnum):
    """
    The endings of the files a compiled extension is built from.
    """

    C = ".c"
    """
    C.
    """

    C_HEADER = ".h"
    """
    A header of C or C++.
    """

    CPP = ".cpp"
    """
    C++.
    """

    CPP_SHORT = ".cc"
    """
    C++, by a shorter ending.
    """

    CPP_LETTERS = ".cxx"
    """
    C++, by another ending.
    """

    CPP_HEADER = ".hpp"
    """
    A header of C++.
    """

    CYTHON = ".pyx"
    """
    Cython.
    """

    CYTHON_HEADER = ".pxd"
    """
    Declarations shared between Cython files.
    """

    RUST = ".rs"
    """
    Rust.
    """

    FORTRAN = ".f90"
    """
    Fortran.
    """


class BuildInstructionFile(StrEnum):
    """
    The files, beside ``pyproject.toml``, telling how an extension is built.
    """

    SETUPTOOLS = "setup.py"
    """
    Setuptools' script.
    """

    CMAKE = "CMakeLists.txt"
    """
    CMake's.
    """

    CARGO = "Cargo.toml"
    """
    Rust's.
    """

    MESON = "meson.build"
    """
    Meson's.
    """


# %% one package


@dataclass(frozen=True)
class CopiedPackage:
    """
    A package in a copy of a project's tracked files.
    """

    project: Path
    """
    The root of the project it belongs to, in the copy.
    """

    directory: Path
    """
    Its directory, in the copy.
    """

    import_name: str
    """
    The name it is imported by.
    """

    def sources_match(self, installed: Path) -> bool:
        """
        :param installed: The directory the package is installed in.
        :return: Whether the installation was made from the same sources as the copy:
            for one in the project's own source tree, what its extensions are built
            from; for any other, the package's Python files.
        """
        within = self.directory.relative_to(self.project)
        root = installed.parents[len(within.parts) - 1]
        settings = (PythonProjectFile.PYPROJECT, BuildInstructionFile.SETUPTOOLS)
        is_source_tree = root / within == installed and any(
            (root / file).exists() for file in settings
        )
        files, copied, original = (
            (self.build_files(), self.project, root)
            if is_source_tree
            else (self.directory.rglob("*.py"), self.directory, installed)
        )
        return all(
            (original / file.relative_to(copied)).is_file()
            and (original / file.relative_to(copied)).read_bytes() == file.read_bytes()
            for file in files
        )

    def build_files(self) -> Iterator[Path]:
        """
        :return: The project's files its extensions are built from.
        """
        return (
            file
            for file in self.project.rglob("*")
            if file.is_file()
            and (
                file.suffix in list(NativeSourceSuffix)
                or file.name in list(BuildInstructionFile)
            )
        )


# %% supplying them


class PackageLocationKey(StrEnum):
    """
    The keys of what the script locating packages prints.
    """

    DIRECTORIES = "directories"
    """
    The directory of each package found, by its name.
    """

    SUFFIXES = "suffixes"
    """
    The endings of the compiled extensions the interpreter loads.
    """


@dataclass(frozen=True)
class InstalledPackages:
    """
    Where an interpreter has packages installed.
    """

    directories: dict[str, Path]
    """
    The directory of each package it has, by the name it is imported by.
    """

    extension_suffixes: tuple[str, ...]
    """
    The endings of the compiled extensions the interpreter loads.
    """

    @classmethod
    def locate(
        cls, python: str, packages: list[str], directory: Path
    ) -> InstalledPackages:
        """
        :param python: The interpreter.
        :param packages: The packages, by the names they are imported by.
        :param directory: A directory holding no package, which the interpreter runs in.
        :return: Those the interpreter has; none when it cannot be run.
        """
        ran = CommandRunner(directory).run(
            python,
            "-c",
            PackageLocation.PACKAGE_LOCATING_SCRIPT.read_text(),
            *packages,
            environment={PythonVariable.MODULE_SEARCH_PATH: ""},
        )
        if not ran.succeeded:
            return cls({}, ())
        located = json.loads(ran.output.splitlines()[-1])
        return cls(
            {
                name: Path(place)
                for name, place in located[PackageLocationKey.DIRECTORIES].items()
            },
            tuple(located[PackageLocationKey.SUFFIXES]),
        )

    def compiled_extensions(self, package: str) -> list[Path]:
        """
        :param package: A package, by the name it is imported by.
        :return: The compiled extensions inside it, relative to its directory.
        """
        directory = self.directories.get(package)
        if directory is None:
            return []
        return [
            file.relative_to(directory)
            for file in directory.rglob("*")
            if file.name.endswith(self.extension_suffixes)
        ]


@dataclass(frozen=True)
class ExtensionSupply:
    """
    The compiled extensions an interpreter's installation of a project has, put into a
    copy of the project's tracked files that hides that installation.
    """

    python: str
    """
    The interpreter the project is installed in.
    """

    files: Path
    """
    The root of the copy.
    """

    def packages(self) -> list[CopiedPackage]:
        """
        :return: The packages in the copy that are in no other package.
        """
        directories = PackageDirectories(self.files)
        projects = [self.files, *directories.workspace_members()]
        return [
            package
            for project, imported_from in zip(
                projects, directories.search_path(), strict=True
            )
            for package in self.packages_below(
                project, Path(imported_from), Path(imported_from), set(projects)
            )
        ]

    def packages_below(
        self, project: Path, root: Path, directory: Path, projects: set[Path]
    ) -> Iterator[CopiedPackage]:
        """
        :param project: The project searched.
        :param root: The directory its packages are imported from.
        :param directory: The directory searched, *root* or a namespace in it.
        :param projects: Every project of the copy, none of which is searched inside
            another.
        :return: The packages in it.
        """
        for child in sorted(directory.iterdir()):
            if not child.is_dir() or not child.name.isidentifier() or child in projects:
                continue
            if (child / PythonProjectFile.PACKAGE_MARKER).exists():
                name = ".".join(child.relative_to(root).parts)
                yield CopiedPackage(project, child, name)
                continue
            yield from self.packages_below(project, root, child, projects)

    def supply(self, empty_directory: Path) -> list[str]:
        """
        Copy each extension the copy lacks from the installation, for every package
        whose sources are the same there.

        :param empty_directory: A directory holding no package.
        :return: The packages whose installed extensions were left out, their sources
            being different.
        """
        packages = self.packages()
        names = [package.import_name for package in packages]
        installed = InstalledPackages.locate(self.python, names, empty_directory)
        left_out = []
        for package in packages:
            name = package.import_name
            lacking = [
                extension
                for extension in installed.compiled_extensions(name)
                if not (package.directory / extension).exists()
            ]
            if not lacking:
                continue
            if not package.sources_match(installed.directories[name]):
                left_out.append(name)
                continue
            for extension in lacking:
                destination = package.directory / extension
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(installed.directories[name] / extension, destination)
        return left_out
