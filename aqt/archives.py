#!/usr/bin/env python
#
# Copyright (C) 2018 Linus Jahn <lnj@kaidan.im>
#               2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2020 Gamso
#               2021-2022 David Dalcino
#               2023 Alberto Mardegan
#               2024 tsteven4
#               2025 Alexandre 'Kidev' Poumaroux
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of
# this software and associated documentation files (the "Software"), to deal in
# the Software without restriction, including without limitation the rights to
# use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
# the Software, and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
# FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
# COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
# IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
import posixpath
from dataclasses import dataclass, field
from itertools import islice, zip_longest
from logging import getLogger
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from xml.etree.ElementTree import Element  # noqa

from defusedxml import ElementTree

from aqt.exceptions import (
    ArchiveChecksumError,
    ArchiveConnectionError,
    ArchiveDownloadError,
    ArchiveListError,
    ChecksumDownloadFailure,
    CliInputError,
    NoPackageFound,
)
from aqt.helper import Settings, effective_package_name, get_hash, getUrl, ssplit
from aqt.metadata import ArchiveId, MetadataFactory, QtRepoProperty, Version


@dataclass
class UpdateXmls:
    target_folder: str
    xml_text: str


@dataclass
class TargetConfig:
    version: str
    target: str
    arch: str
    os_name: str


@dataclass
class QtPackage:
    name: str
    base_url: str
    archive_path: str
    archive: str
    archive_install_path: str
    package_desc: str
    pkg_update_name: str
    version: Optional[Version] = field(default=None)

    def __repr__(self):
        v_info = f", version={self.version}" if self.version else ""
        return f"QtPackage(name={self.name}, archive={self.archive}{v_info})"

    def __str__(self):
        v_info = f", version={self.version}" if self.version else ""
        return (
            f"QtPackage(name={self.name}, url={self.archive_path}, archive={self.archive}, desc={self.package_desc}{v_info})"
        )


class ModuleToPackage:
    """
    Holds a mapping of module names to a list of Updates.xml PackageUpdate names.
    For example, we could have the following:
    {"qtcharts": ["qt.qt6.620.addons.qtcharts.arch", qt.qt6.620.qtcharts.arch", qt.620.addons.qtcharts.arch",])
    It also contains a reverse mapping of PackageUpdate names to module names, so that
    lookup of a package name and removal of a module name can be done in constant time.
    Without this reverse mapping, QtArchives._parse_update_xml would run at least one
    linear search on the forward mapping for each module installed.

    The list of PackageUpdate names consists of all the possible names for the PackageUpdate.
    The naming conventions for each PackageUpdate are not predictable, so we need to maintain
    a list of possibilities. While reading Updates.xml, if we encounter any one of the package
    names on this list, we can use it to install the package "qtcharts".

    Once we have installed the package, we need to remove the package "qtcharts" from this
    mapping, so we can keep track of what still needs to be installed.
    """

    def __init__(self, initial_map: Dict[str, List[str]]):
        self._modules_to_packages: Dict[str, List[str]] = initial_map
        self._packages_to_modules: Dict[str, str] = {
            value: key for key, list_of_values in initial_map.items() for value in list_of_values
        }

    def add(self, module_name: str, package_names: List[str]):
        self._modules_to_packages[module_name] = self._modules_to_packages.get(module_name, []) + package_names
        for package_name in package_names:
            assert package_name not in self._packages_to_modules, "Detected a package name collision"
            self._packages_to_modules[package_name] = module_name

    def remove_module_for_package(self, package_name: str):
        module_name = self._packages_to_modules[package_name]
        for package_name in self._modules_to_packages[module_name]:
            self._packages_to_modules.pop(package_name)
        self._modules_to_packages.pop(module_name)

    def has_package(self, package_name: str):
        return package_name in self._packages_to_modules

    def get_modules(self) -> Iterable[str]:
        return self._modules_to_packages.keys()

    def __len__(self) -> int:
        return len(self._modules_to_packages)

    def __format__(self, format_spec) -> str:
        return str(sorted(set(self._modules_to_packages.keys())))


@dataclass
class PackageUpdate:
    """
    Data class to hold package data.
    key is its name.
    """

    name: str
    display_name: str
    description: str
    release_date: str
    full_version: str
    dependencies: Iterable[str]
    auto_dependon: Iterable[str]
    downloadable_archives: Iterable[str]
    archive_install_paths: Iterable[str]
    default: bool
    virtual: bool
    base: str

    def __post_init__(self):
        for iter_of_str in self.dependencies, self.auto_dependon, self.downloadable_archives, self.archive_install_paths:
            assert isinstance(iter_of_str, Iterable) and not isinstance(iter_of_str, str)
        for _str in self.name, self.display_name, self.description, self.release_date, self.full_version, self.base:
            assert isinstance(_str, str)
        for boolean in self.default, self.virtual:
            assert isinstance(boolean, bool)

    @property
    def version(self):
        return Version.permissive(self.full_version)

    @property
    def effective_name(self) -> str:
        return effective_package_name(self.name)

    @property
    def arch(self):
        return self.effective_name.split(".")[-1]

    def is_base_package(self) -> bool:
        return self.effective_name in (
            f"qt.qt{self.version.major}.{self._version_str()}.{self.arch}",
            f"qt.{self._version_str()}.{self.arch}",
        )

    def _version_str(self) -> str:
        return ("{0.major}{0.minor}" if self.version == Version("5.9.0") else "{0.major}{0.minor}{0.patch}").format(
            self.version
        )


@dataclass(init=False)
class Updates:
    package_updates: List[PackageUpdate]

    def __init__(self) -> None:
        self.package_updates = []

    def extend(self, other):
        self.package_updates.extend(other.package_updates)

    @staticmethod
    def fromstring(base, update_xml_text: str):
        try:
            update_xml = ElementTree.fromstring(update_xml_text)
        except ElementTree.ParseError as perror:
            raise ArchiveListError(f"Downloaded metadata is corrupted. {perror}") from perror
        updates = Updates()
        extract_xpath = "Operations/Operation[@name='Extract']/Argument"
        for packageupdate in update_xml.iter("PackageUpdate"):
            pkg_name = updates._get_text(packageupdate.find("Name"))
            display_name = updates._get_text(packageupdate.find("DisplayName"))
            full_version = updates._get_text(packageupdate.find("Version"))
            package_desc = updates._get_text(packageupdate.find("Description"))
            release_date = updates._get_text(packageupdate.find("ReleaseDate"))
            dependencies = updates._get_list(packageupdate.find("Dependencies"))
            auto_dependon = updates._get_list(packageupdate.find("AutoDependOn"))
            archives = updates._get_list(packageupdate.find("DownloadableArchives"))
            archive_install_paths = updates._get_list(None)
            default = updates._get_boolean(packageupdate.find("Default"))
            virtual = updates._get_boolean(packageupdate.find("Virtual"))
            if packageupdate.find(extract_xpath) is not None:
                arc_args = map(
                    lambda x: x.text,
                    islice(packageupdate.iterfind(extract_xpath), 1, None, 2),
                )
                archives = ssplit(", ".join(arc_args))
                path_args = map(
                    lambda x: x.text.replace("@TargetDir@/", "", 1),
                    islice(packageupdate.iterfind(extract_xpath), 0, None, 2),
                )
                archive_install_paths = ssplit(", ".join(path_args))
            updates.package_updates.append(
                PackageUpdate(
                    pkg_name,
                    display_name,
                    package_desc,
                    release_date,
                    full_version,
                    dependencies,
                    auto_dependon,
                    archives,
                    archive_install_paths,
                    default,
                    virtual,
                    base,
                )
            )
        return updates

    def get(self, target: Optional[str] = None):
        if target is None:
            return self.package_updates
        for update in self.package_updates:
            if update.name == target:
                return update
        return None

    def get_from(self, arch: str, is_include_base: bool, target_packages: Optional[ModuleToPackage] = None):
        result = []
        for update in self.package_updates:
            # If we asked for `--noarchives`, we don't want the base module
            if not is_include_base and update.is_base_package():
                continue
            if target_packages is not None and not target_packages.has_package(update.effective_name):
                continue
            if arch in update.effective_name:
                result.append(update)
        return result

    def merge(self, other):
        self.package_updates.extend(other.package_updates)

    def get_depends(self, target: str) -> Iterable[str]:
        # initialize
        filo = [target]
        packages = []
        visited = []
        # dfs look-up
        while len(filo) > 0:
            next = filo.pop()
            packages.append(next)
            for entry in self.package_updates:
                if entry.name == next:
                    visited.append(next)
                    if entry.dependencies is not None:
                        for depend in entry.dependencies:
                            if depend not in visited:
                                filo.append(depend)
        return packages

    def _get_text(self, item: Optional[Element]) -> str:
        if item is not None and item.text is not None:
            return item.text
        return ""

    def _get_list(self, item: Optional[Element]) -> Iterable[str]:
        if item is not None and item.text is not None:
            return ssplit(item.text)
        else:
            return []

    def _get_boolean(self, item) -> bool:
        return bool("true" == item)


class QtArchives:
    """Download and hold Qt archive packages list.
    It access to download.qt.io site and get Update.xml file.
    It parse XML file and store metadata into list of QtPackage object.
    """

    def __init__(
        self,
        os_name: str,
        target: str,
        version_str: str,
        arch: str,
        base: str,
        subarchives: Optional[Iterable[str]] = None,
        modules: Optional[Iterable[str]] = None,
        all_extra: bool = False,
        is_include_base_package: bool = True,
        timeout=(5, 5),
    ):
        self.version: Version = Version(version_str)
        self.target: str = target
        self.arch: str = arch
        self.os_name: str = os_name
        self.all_extra: bool = all_extra
        self.base: str = base
        self.logger = getLogger("aqt.archives")
        self.archives: List[QtPackage] = []
        self.subarchives: Optional[Iterable[str]] = subarchives
        self.mod_list: Set[str] = set(modules or [])
        self.is_include_base_package: bool = is_include_base_package
        self.timeout = timeout
        self._skipped_module_repos: List[str] = []
        self._extension_versions = self._validate_extension_requests()
        try:
            self._get_archives()
        except ArchiveDownloadError as e:
            self.handle_missing_updates_xml(e)

    def _validate_extension_requests(self) -> Dict[str, str]:
        """Validate explicit versions before downloading any repository metadata."""
        known = QtRepoProperty.known_extensions(self.version)
        versions: Dict[str, str] = {}
        for module in sorted(self.mod_list):
            if "@" not in module:
                continue
            name, version_text = module.split("@", 1)
            threshold = known.get(name)
            if threshold is None or self.version < threshold:
                raise CliInputError(f"Extension version specifiers are not supported for '{name}' with Qt {self.version}.")
            try:
                version = Version(version_text)
                if version.prerelease or version.build or version.major != self.version.major or version.patch > 9:
                    raise ValueError
            except ValueError as e:
                raise CliInputError(
                    f"Invalid extension version in '{module}': expected {self.version.major}.<minor>.<revision> "
                    "with a single-digit revision."
                ) from e
            folder = f"{version.major}{version.minor}{version.patch}"
            if name in versions and versions[name] != folder:
                raise CliInputError(f"Cannot request multiple versions of extension '{name}' in one installation.")
            versions[name] = folder
        # An explicit version also satisfies an unqualified request for the same extension.
        self.mod_list.difference_update(versions)
        return versions

    def handle_missing_updates_xml(self, e: ArchiveDownloadError):
        msg = f"Failed to locate XML data for Qt version '{self.version}'."
        help_msg = f"Please use 'aqt list-qt {self.os_name} {self.target}' to show versions available."
        raise ArchiveListError(msg, suggested_action=[help_msg]) from e

    def should_filter_archives(self, package_name: str) -> bool:
        """
        This tells us, based on the PackageUpdate.Name property, whether or not the `self.subarchives`
        list should be used to filter out archives that we are not interested in.

        If `package_name` is a base module or a debug_info module, the `subarchives` list will apply to it.
        """
        return package_name in self._base_package_names() or "debug_info" in package_name

    def _version_str(self) -> str:
        return ("{0.major}{0.minor}" if self.version == Version("5.9.0") else "{0.major}{0.minor}{0.patch}").format(
            self.version
        )

    def _arch_ext(self) -> str:
        ext = QtRepoProperty.extension_for_arch(self.arch, self.version)
        return ("_" + ext) if ext else ""

    def _base_module_name(self) -> str:
        """
        This is the name for the base Qt module, whose PackageUpdate.Name property would be
        'qt.123.gcc_64' or 'qt.qt1.123.gcc_64' for Qt 1.2.3, for architecture gcc_64.
        """
        return "qt_base"

    def _base_package_names(self) -> Iterable[str]:
        """
        This is a list of all potential PackageUpdate.Name properties for the base Qt module,
        which would be 'qt.123.gcc_64' or 'qt.qt1.123.gcc_64' for Qt 1.2.3, for architecture gcc_64,
        or 'qt.123.src' or 'qt.qt1.123.src' for the source module.
        """
        return (
            f"qt.qt{self.version.major}.{self._version_str()}.{self.arch}",
            f"qt.{self._version_str()}.{self.arch}",
        )

    def _module_name_suffix(self, module: str) -> str:
        return f"{module}.{self.arch}"

    def _target_packages(self) -> ModuleToPackage:
        """Build mapping between module names and their possible package names"""
        if self.all_extra:
            return ModuleToPackage({})

        base_package = {self._base_module_name(): list(self._base_package_names())}
        target_packages = ModuleToPackage(base_package if self.is_include_base_package else {})

        for module in self.mod_list:
            if "@" in module:
                extension = module.split("@", 1)[0]
                target_packages.add(
                    module,
                    [f"extensions.{extension}.{self._version_str()}.{self._extension_versions[extension]}.{self.arch}"],
                )
                continue
            suffix = self._module_name_suffix(module)
            prefix = "qt.qt{}.{}.".format(self.version.major, self._version_str())
            basic_prefix = "qt.{}.".format(self._version_str())

            # All possible package name formats
            package_names = [
                f"{prefix}{suffix}",
                f"{basic_prefix}{suffix}",
                f"{prefix}addons.{suffix}",
                f"{basic_prefix}addons.{suffix}",
                f"extensions.{module}.{self._version_str()}.{self.arch}",
                f"{prefix}{module}.{self.arch}",  # Qt6.8+ format
                f"{basic_prefix}{module}.{self.arch}",  # Qt6.8+ format
                f"{prefix}addons.{module}.{self.arch}",  # Qt6.8+ addons format
                f"{basic_prefix}addons.{module}.{self.arch}",  # Qt6.8+ addons format
            ]

            target_packages.add(module, list(set(package_names)))  # Remove duplicates

        return target_packages

    def _get_archives(self):
        if self.version >= Version("6.8.0"):
            name = (
                f"qt{self.version.major}_{self._version_str()}"
                f"/qt{self.version.major}_{self._version_str()}{self._arch_ext()}"
            )
        else:
            name = f"qt{self.version.major}_{self._version_str()}{self._arch_ext()}"
        self._get_archives_base(name)

    def _resolve_os_segment(self) -> str:
        """Return the OS segment used in the repository path.

        Keeps current behavior but centralizes the decision for future changes.
        Examples:
         - windows -> windows_x86
         - linux -> linux_x64
         - linux_arm64 -> linux_arm64
         - windows_arm64 -> windows_arm64
         - android target (>= 6.7) -> all_os
        """
        os_name = self.os_name
        if self.target == "android" and self.version >= Version("6.7.0"):
            return "all_os"
        if os_name == "windows":
            return f"{os_name}_x86"
        if os_name not in {"linux_arm64", "all_os", "windows_arm64"}:
            return f"{os_name}_x64"
        return os_name

    def _main_repo_folder(self, os_segment: str, name: str) -> str:
        """Build the main repository folder path for Updates.xml."""
        return posixpath.join("online/qtsdkrepository", os_segment, self.target, name)

    def _get_archives_base(self, name):
        os_segment = self._resolve_os_segment()
        os_target_folder = self._main_repo_folder(os_segment, name)
        update_xml_url = posixpath.join(os_target_folder, "Updates.xml")
        update_xml_text = self._download_update_xml(update_xml_url)
        update_xmls = [UpdateXmls(os_target_folder, update_xml_text)]

        # Qt 6.12.1+ moves some modules into separate repositories (e.g qtlocation).
        if self.version >= Version("6.12.1"):
            update_xmls.extend(self._collect_module_repo_update_xmls(os_segment, name))

        # Qt 6.8+ introduces separate extension repositories.
        if self.version >= Version("6.8.0"):
            update_xmls.extend(self._collect_extension_update_xmls(os_segment))

        self._parse_update_xmls(update_xmls, self._target_packages())

    def _collect_module_repo_update_xmls(self, os_segment: str, name: str) -> List[UpdateXmls]:
        """Collect UpdateXmls of the per-module repositories next to the main one (Qt >= 6.12.1).

        Qt 6.12.1 moved modules such as qtlocation into folders like ``qt6_6121/qt6_6121_qtlocation``,
        next to the main repository ``qt6_6121/qt6_6121``.
        """
        parent, main_repo = posixpath.split(name)
        if not parent:
            return []
        parent_folder = self._main_repo_folder(os_segment, parent)
        metadata = MetadataFactory(ArchiveId("qt", self.os_name, self.target), base_url=self.base)
        try:
            module_repos = metadata.fetch_module_repo_folders(parent_folder, main_repo, self.timeout)
        except (ArchiveDownloadError, ArchiveConnectionError) as e:
            self._skip_module_repo(f"Cannot list the per module repositories in {parent_folder}: {e}")
            return []
        results: List[UpdateXmls] = []
        for folder in module_repos:
            module_folder = posixpath.join(parent_folder, folder)
            try:
                update_xml_text = self._download_update_xml(posixpath.join(module_folder, "Updates.xml"), True)
            except ArchiveChecksumError:
                raise
            except (ArchiveDownloadError, ArchiveConnectionError) as e:
                self._skip_module_repo(f"Cannot download Updates.xml of the module repository {folder}: {e}")
                continue
            if update_xml_text is None:
                self._skip_module_repo(f"Cannot download the checksum of Updates.xml of the module repository {folder}")
                continue
            if update_xml_text:
                self.logger.info("Found module repository {}".format(folder))
                results.append(UpdateXmls(module_folder, update_xml_text))
        return results

    def _skip_module_repo(self, reason: str) -> None:
        self.logger.warning("%s. Modules in it will not be installed.", reason)
        self._skipped_module_repos.append(reason)

    def _compute_extension_arch(self, os_segment: str) -> Optional[str]:
        """Normalize the arch segment for extension repositories (Qt >= 6.8).

        Returns None for versions where extensions are not used.
        """
        if self.version < Version("6.8.0"):
            return None
        arch = self.arch
        # windows -> strip win64_ and _cross_compiled
        if self.os_name == "windows":
            arch = arch.replace("win64_", "", 1).replace("_cross_compiled", "", 1)
        # windows_arm64 -> strip win64_
        elif self.os_name == "windows_arm64":
            arch = arch.replace("win64_", "", 1)
        # linux -> x86_64
        elif self.os_name == "linux":
            arch = "x86_64"
        # linux_arm64 -> arm64
        elif self.os_name == "linux_arm64":
            arch = "arm64"
        # all_os + android -> qt{major}_{version}_{abi}
        elif self.os_name == "all_os":
            if arch.startswith("android"):
                arch = "qt{}_{}_{}".format(self.version.major, self._version_str(), arch.replace("android_", "", 1))
        return arch

    def _collect_extension_update_xmls(self, os_segment: str) -> List[UpdateXmls]:
        """Collect UpdateXmls entries for known extensions for Qt >= 6.8.

        This function is resilient to missing extensions and can be easily
        extended by adding new names to the extensions list.
        """
        results: List[UpdateXmls] = []
        arch = self._compute_extension_arch(os_segment)
        if arch is None:
            return results
        known = QtRepoProperty.known_extensions(self.version)
        for ext, threshold in known.items():
            root = posixpath.join("online/qtsdkrepository", os_segment, "extensions", ext, self._version_str())
            if threshold is not None and self.version >= threshold:
                explicitly_requested = ext in self._extension_versions or ext in self.mod_list
                if not explicitly_requested and not self.all_extra:
                    continue
                if ext not in self._extension_versions:
                    host = "all_os" if os_segment == "all_os" else self.os_name
                    metadata = MetadataFactory(ArchiveId("qt", host, self.target), base_url=self.base)
                    try:
                        versions = metadata.fetch_extension_versions(self.version, ext)
                    except (ChecksumDownloadFailure, ArchiveDownloadError):
                        versions = {}
                    if not versions:
                        if explicitly_requested:
                            raise NoPackageFound(
                                f"No versions of extension '{ext}' were found for Qt {self.version}.",
                                suggested_action=self.help_msg([ext]),
                            )
                        continue
                    latest = max(versions)
                    self._extension_versions[ext] = versions[latest]
                    self.mod_list.discard(ext)
                    self.mod_list.add(f"{ext}@{latest}")
                    self.logger.info("Selected extension %s@%s", ext, latest)
                root = posixpath.join(root, self._extension_versions[ext])
            extensions_target_folder = posixpath.join(root, arch)
            extensions_xml_url = posixpath.join(extensions_target_folder, "Updates.xml")
            try:
                extensions_xml_text = self._download_update_xml(extensions_xml_url, True)
            except ArchiveDownloadError:
                # In case _download_update_xml failed to get the url because of no extension.
                continue
            else:
                if extensions_xml_text:
                    self.logger.info("Found extension {}".format(ext))
                    results.append(UpdateXmls(extensions_target_folder, extensions_xml_text))
        return results

    def _download_update_xml(self, update_xml_path: str, silent: bool = False) -> Optional[str]:
        """Hook for unit test."""
        if not Settings.ignore_hash:
            try:
                xml_hash: Optional[bytes] = get_hash(update_xml_path, Settings.hash_algorithm, self.timeout)
            except ChecksumDownloadFailure:
                if silent:
                    return None
                else:
                    self.logger.warning(
                        "Failed to download checksum for the file '{}'. This may happen on unofficial mirrors.".format(
                            update_xml_path
                        )
                    )
                    xml_hash = None
        else:
            xml_hash = None
        return getUrl(posixpath.join(self.base, update_xml_path), self.timeout, xml_hash)

    def _parse_update_xml(
        self, os_target_folder: str, update_xml_text: str, target_packages: Optional[ModuleToPackage]
    ) -> None:
        if not target_packages:
            target_packages = ModuleToPackage({})
        update_xml = Updates.fromstring(self.base, update_xml_text)
        base_url = self.base
        if self.all_extra:
            package_updates = update_xml.get_from(self.arch, self.is_include_base_package)
        else:
            package_updates = update_xml.get_from(self.arch, self.is_include_base_package, target_packages)
        for packageupdate in package_updates:
            if not self.all_extra:
                target_packages.remove_module_for_package(packageupdate.effective_name)
            should_filter_archives: bool = bool(self.subarchives) and self.should_filter_archives(
                packageupdate.effective_name
            )

            for archive, archive_install_path in zip_longest(
                packageupdate.downloadable_archives, packageupdate.archive_install_paths, fillvalue=""
            ):
                archive_name = archive.split("-", maxsplit=1)[0]
                if should_filter_archives and self.subarchives is not None and archive_name not in self.subarchives:
                    continue
                archive_path = posixpath.join(
                    # online/qtsdkrepository/linux_x64/desktop/qt5_5150/
                    os_target_folder,
                    # qt.qt5.5150.gcc_64/
                    packageupdate.name,
                    # 5.15.0-0-202005140804qtbase-Linux-RHEL_7_6-GCC-Linux-RHEL_7_6-X86_64.7z
                    packageupdate.full_version + archive,
                )
                self.archives.append(
                    QtPackage(
                        name=archive_name,
                        base_url=base_url,
                        archive_path=archive_path,
                        archive=archive,
                        archive_install_path=archive_install_path,
                        package_desc=packageupdate.description,
                        pkg_update_name=packageupdate.name,  # For testing purposes
                    )
                )

    def _parse_update_xmls(self, update_xmls: list[UpdateXmls], target_packages: Optional[ModuleToPackage]) -> None:
        if not target_packages:
            target_packages = ModuleToPackage({})
        for update_xml in update_xmls:
            self._parse_update_xml(update_xml.target_folder, update_xml.xml_text, target_packages)
        # if we have located every requested package, then target_packages will be empty
        if not self.all_extra and len(target_packages) > 0:
            message = f"The packages {target_packages} were not found while parsing XML of package information!"
            if self._skipped_module_repos:
                message += " Some module repositories were skipped:\n" + "\n".join(self._skipped_module_repos)
            raise NoPackageFound(message, suggested_action=self.help_msg(list(target_packages.get_modules())))

    def help_msg(self, missing_modules: Optional[List[str]] = None) -> List[str]:
        _missing_modules: List[str] = missing_modules or []
        base_cmd = f"aqt list-qt {self.os_name} {self.target}"
        arch = f"Please use '{base_cmd} --arch {self.version}' to show architectures available."
        mods = f"Please use '{base_cmd} --modules {self.version} <arch>' to show modules available."
        has_base_pkg: bool = self._base_module_name() in _missing_modules
        has_non_base_pkg: bool = len(list(_missing_modules)) > 1 or not has_base_pkg
        messages = []
        if has_base_pkg:
            messages.append(arch)
        if has_non_base_pkg:
            messages.append(mods)
        return messages

    def get_packages(self) -> List[QtPackage]:
        """
         It returns an archive package list.

        :return package list
        :rtype: List[QtPackage]
        """
        return self.archives

    def get_target_config(self) -> TargetConfig:
        """Get target configuration

        :return: configured target and its version with arch
        :rtype: TargetConfig object
        """
        return TargetConfig(str(self.version), self.target, self.arch, self.os_name)


class SrcDocExamplesArchives(QtArchives):
    """Hold doc/src/example archive package list."""

    def __init__(
        self,
        flavor: str,
        os_name,
        target,
        version,
        base,
        subarchives=None,
        modules=None,
        all_extra=False,
        is_include_base_package: bool = True,
        timeout=(5, 5),
    ):
        self.flavor: str = flavor
        self.target = target
        self.os_name = os_name
        self.base = base
        self.logger = getLogger("aqt.archives")
        super(SrcDocExamplesArchives, self).__init__(
            os_name,
            target,
            version,
            arch=self.flavor,
            base=base,
            subarchives=subarchives,
            modules=modules,
            all_extra=all_extra,
            is_include_base_package=is_include_base_package,
            timeout=timeout,
        )

    def _arch_ext(self) -> str:
        return "_" + QtRepoProperty.sde_ext(self.version)

    def _base_module_name(self) -> str:
        """
        This is the name for the base Qt Src/Doc/Example module, whose PackageUpdate.Name
        property would be 'qt.123.examples' or 'qt.qt1.123.examples' for Qt 1.2.3 examples.
        """
        return self.flavor  # src | doc | examples

    def _module_name_suffix(self, module: str) -> str:
        return f"{self.flavor}.{module}"

    def get_target_config(self) -> TargetConfig:
        """Get target configuration.

        :return tuple of three parameter, "src_doc_examples", target and arch
        """
        return TargetConfig("src_doc_examples", self.target, self.arch, self.os_name)

    def _get_archives(self):
        name = f"qt{self.version.major}_{self._version_str()}{self._arch_ext()}"
        self._get_archives_base(name)

    def help_msg(self, missing_modules: Optional[List[str]] = None) -> List[str]:
        _missing_modules: List[str] = missing_modules or []
        cmd_type = "example" if self.flavor == "examples" else self.flavor
        base_cmd = f"aqt list-{cmd_type} {self.os_name} {self.version}"
        mods = f"Please use '{base_cmd} --modules' to show modules available."
        has_non_base_pkg: bool = len(list(_missing_modules)) > 1
        messages = []
        if has_non_base_pkg:
            messages.append(mods)
        return messages


class ToolArchives(QtArchives):
    """Hold tool archive package list
    when installing mingw tool, argument would be
    ToolArchive(windows, desktop, mingw, 4.9.1-3)
    when installing ifw tool, argument would be
    ToolArchive(linux, desktop, ifw, "qt.tools.ifw.48")
    """

    def __init__(
        self,
        os_name: str,
        target: str,
        tool_name: str,
        base: str,
        arch: str = "",
        timeout: Tuple[float, float] = (5, 5),
    ):
        self.tool_name = tool_name
        self.os_name = os_name
        self.logger = getLogger("aqt.archives")
        super(ToolArchives, self).__init__(
            os_name=os_name,
            target=target,
            version_str="0.0.1",  # dummy value
            arch=arch,
            base=base,
            timeout=timeout,
        )

    def __str__(self):
        return f"ToolArchives(tool_name={self.tool_name}, version={self.version}, arch={self.arch})"

    def handle_missing_updates_xml(self, e: ArchiveDownloadError):
        msg = f"Failed to locate XML data for the tool '{self.tool_name}'."
        help_msg = f"Please use 'aqt list-tool {self.os_name} {self.target}' to show tools available."
        raise ArchiveListError(msg, suggested_action=[help_msg]) from e

    def _get_archives(self):
        os_segment = self._resolve_os_segment()
        os_target_folder = self._main_repo_folder(os_segment, self.tool_name)

        update_xml_url = posixpath.join(os_target_folder, "Updates.xml")
        try:
            update_xml_text = self._download_update_xml(update_xml_url)
        except ArchiveDownloadError as e:
            if self.tool_name == "tools_ifw":
                message = f"The package '{self.tool_name}' contains no downloadable archives for variant '{self.arch}'!"
                raise NoPackageFound(message, suggested_action=self.help_msg()) from e
            raise

        update_xmls = [UpdateXmls(os_target_folder, update_xml_text)]
        self._parse_update_xmls(update_xmls, None)

    def _main_repo_folder(self, os_segment: str, name: str) -> str:
        """Build the main repository folder path for Updates.xml."""
        # For IFW, variants live under 'ifw/<variant>'. The variant 'tools_ifw47' still
        # resides in the legacy place '.../desktop/tools_ifw' but we don't use it any
        # more. Unspecified version won't go here and won't fall back to any version,
        # but will include all versions.
        if name == "tools_ifw":
            ifw_version = self.arch.replace("qt.tools.ifw.", "tools_ifw_")
            os_target_folder = posixpath.join("online/qtsdkrepository", os_segment, "ifw", ifw_version)
            self._debug_repo_choice = "ifw"
        else:
            os_target_folder = posixpath.join("online/qtsdkrepository", os_segment, self.target, name)
            self._debug_repo_choice = "desktop"
        return os_target_folder

    def _parse_update_xml(self, os_target_folder: str, update_xml_text: str, *ignored: Any) -> None:
        update_xml = Updates.fromstring(self.base, update_xml_text)
        self._append_tool_update(os_target_folder, update_xml, self.arch)

    def help_msg(self, *args) -> List[str]:
        return [f"Please use 'aqt list-tool {self.os_name} {self.target} {self.tool_name}' to show tool variants available."]

    def get_target_config(self) -> TargetConfig:
        """Get target configuration.

        :return tuple of three parameter, "Tools", target and arch
        """
        return TargetConfig("Tools", self.target, self.arch, self.os_name)

    def _append_tool_update(self, os_target_folder, update_xml, target):
        packageupdate = update_xml.get(target)
        if packageupdate is None:
            message = f"The package '{self.arch}' was not found while parsing XML of package information!"
            raise NoPackageFound(message, suggested_action=self.help_msg())
        name = packageupdate.name
        named_version = packageupdate.full_version
        package_desc = packageupdate.description
        downloadable_archives = packageupdate.downloadable_archives
        archive_install_paths = packageupdate.archive_install_paths
        if not downloadable_archives:
            message = f"The package '{self.arch}' contains no downloadable archives!"
            raise NoPackageFound(message)
        for archive, archive_install_path in zip_longest(downloadable_archives, archive_install_paths, fillvalue=""):
            archive_path = posixpath.join(
                # online/qtsdkrepository/linux_x64/ifw/tools_ifw_47/
                os_target_folder,
                # qt.tools.ifw.47/
                name,
                # 4.7.0-0-202402231255ifw-linux-x64.7z
                f"{named_version}{archive}",
            )
            self.archives.append(
                QtPackage(
                    name=name,
                    base_url=self.base,
                    archive_path=archive_path,
                    archive=archive,
                    archive_install_path=archive_install_path,
                    package_desc=package_desc,
                    pkg_update_name=name,  # Redundant
                )
            )
