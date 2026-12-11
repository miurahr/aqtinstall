import hashlib
import json
import os
import re
from itertools import groupby
from pathlib import Path
from typing import Dict, Iterable, List, Set

import pytest

from aqt.archives import ModuleToPackage, QtArchives, QtPackage, SrcDocExamplesArchives, ToolArchives, Updates
from aqt.exceptions import ArchiveConnectionError, ArchiveListError, NoPackageFound
from aqt.helper import Settings, retry_on_bad_connection
from aqt.metadata import QtRepoProperty, Version


@pytest.fixture(autouse=True)
def setup():
    Settings.load_settings(os.path.join(os.path.dirname(__file__), "data", "settings.ini"))


@pytest.mark.parametrize(
    "os_name, version, arch, datafile",
    [
        ("windows", "5.15.0", "win64_msvc2019_64", "windows-5150-update.xml"),
        ("windows", "5.15.0", "win64_mingw81", "windows-5150-update.xml"),
        ("windows", "5.14.0", "win64_mingw73", "windows-5140-update.xml"),
    ],
)
def test_parse_update_xml(monkeypatch, os_name, version, arch, datafile):
    def _mock(self, url):
        return (Path(__file__).parent / "data" / datafile).read_text("utf-8")

    monkeypatch.setattr(QtArchives, "_download_update_xml", _mock)

    qt_archives = QtArchives(os_name, "desktop", version, arch, Settings.baseurl)
    assert qt_archives.archives is not None

    # Get packages with all extra modules
    qt_archives_all_modules = QtArchives(
        os_name,
        "desktop",
        version,
        arch,
        base="https://example.com/",
        modules=["all"],
        all_extra=True,
    )
    assert qt_archives_all_modules.archives is not None

    # Extract all urls
    url_list = [item.archive_path for item in qt_archives.archives]
    url_all_modules_list = [item.archive_path for item in qt_archives_all_modules.archives]

    # Check the difference list contains only extra modules urls for target specified
    list_diff = [item for item in url_all_modules_list if item not in url_list]
    unwanted_targets = [item for item in list_diff if arch not in item]

    # Assert if list_diff contains urls without target specified
    assert unwanted_targets == []


@pytest.fixture()
def corrupt_xmlfile():
    return "<UnclosedTag></SomeOtherTag>"


@pytest.mark.parametrize(
    "archives_class, init_args",
    (
        (QtArchives, ("mac", "desktop", "1.2.3", "clang", Settings.baseurl)),
        (ToolArchives, ("mac", "desktop", "tools_qtifw", Settings.baseurl)),
    ),
)
def test_qtarchive_parse_corrupt_xmlfile(monkeypatch, corrupt_xmlfile, archives_class, init_args):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: corrupt_xmlfile)
    monkeypatch.setattr(
        "aqt.archives.get_hash", lambda *args, **kwargs: hashlib.sha256(bytes(corrupt_xmlfile, "utf-8")).hexdigest()
    )

    with pytest.raises(ArchiveListError) as error:
        archives_class(*init_args)
    assert error.type == ArchiveListError
    assert format(error.value) == "Downloaded metadata is corrupted. mismatched tag: line 1, column 15"


@pytest.mark.parametrize(
    "arch, requested_module_names, has_nonexistent_modules",
    (
        ("win32_mingw73", ("qtlottie", "qtcharts"), False),
        ("win32_mingw73", ("all",), False),
        ("win32_msvc2017", ("debug_info", "qtwebengine"), False),
        ("win64_mingw73", ("qtlottie", "qtcharts"), False),
        ("win64_msvc2015_64", ("debug_info", "qtnetworkauth"), False),
        ("win64_msvc2017_64", ("debug_info", "qtwebengine"), False),
        ("win64_msvc2017_64", ("all",), False),
        ("win32_mingw73", ("debug_info", "qtwebengine"), True),
        ("win64_mingw73", ("debug_info", "qtwebengine"), True),
        ("win64_msvc2015_64", ("qtwebengine", "nonexistent"), True),
    ),
)
def test_qt_archives_modules(monkeypatch, arch, requested_module_names, has_nonexistent_modules: bool):
    def _mock(self, *args):
        return (Path(__file__).parent / "data" / "windows-5140-update.xml").read_text("utf-8")

    monkeypatch.setattr(QtArchives, "_download_update_xml", _mock)

    expect_json = json.loads((Path(__file__).parent / "data" / "windows-5140-expect.json").read_text("utf-8"))
    expected = expect_json["modules_metadata_by_arch"][arch]
    base_expected = expect_json["qt_base_pkgs_by_arch"][arch]

    os_name, target, base, version = "windows", "desktop", "https://example.com", Version("5.14.0")
    qt_base = "QT-BASE"

    def locate_module_data(haystack: Iterable[Dict[str, str]], name: str) -> Dict[str, str]:
        if name == qt_base:
            return base_expected
        for mod_meta in haystack:
            if mod_meta["Name"] == f"qt.qt5.5140.{name}.{arch}":
                return mod_meta
        return {}

    def verify_qt_package_stride(pkgs: Iterable[QtPackage], expect: Dict[str, str]):
        # https://download.qt.io/online/qtsdkrepository/windows_x86/desktop/qt5_5140/
        # qt.qt5.5140.qtcharts.win32_mingw73/5.14.0-0-202108190846qtcharts-windows-win32_mingw73.7z

        url_begin = "online/qtsdkrepository/windows_x86/desktop/qt5_5140"
        expected_archive_url_pattern = re.compile(
            r"^" + re.escape(url_begin) + "/(" + expect["Name"] + ")/" + re.escape(expect["Version"]) + r"(.+\.7z)$"
        )

        expected_7z_files = set(expect["DownloadableArchives"])
        for pkg in pkgs:
            if not expect["Description"]:
                assert not pkg.package_desc
            else:
                assert pkg.package_desc == expect["Description"]
            url_match = expected_archive_url_pattern.match(pkg.archive_path)
            assert url_match
            mod_name, archive_name = url_match.groups()
            assert pkg.archive == archive_name
            assert archive_name in expected_7z_files
            expected_7z_files.remove(archive_name)
        assert len(expected_7z_files) == 0, "Actual number of packages was fewer than expected"

    if has_nonexistent_modules:
        expect_help = [f"Please use 'aqt list-qt {os_name} {target} --modules {version} <arch>' to show modules available."]
        for unexpected_module in requested_module_names:
            with pytest.raises(NoPackageFound) as e:
                mod_names = ("qtcharts", unexpected_module)
                QtArchives(os_name, target, str(version), arch, base, modules=mod_names)
            assert e.type == NoPackageFound
            assert unexpected_module in str(e.value), "Message should include the missing module"
            assert e.value.suggested_action == expect_help
        return

    is_all_modules = "all" in requested_module_names
    qt_pkgs = QtArchives(
        os_name, target, str(version), arch, base, modules=requested_module_names, all_extra=is_all_modules
    ).archives

    if is_all_modules:
        requested_module_names = [module["Name"].split(".")[-2] for module in expected]

    unvisited_modules = {*requested_module_names, qt_base}

    # This assumes that qt_pkgs are in a specific order
    for pkg_update_name, qt_packages in groupby(qt_pkgs, lambda x: x.pkg_update_name):
        match = re.match(r"^qt\.qt5\.5140(\.addons\.\w+|\.\w+|)\." + arch + r"$", pkg_update_name)
        assert match, f"QtArchive includes package named '{pkg_update_name}' with unexpected naming convention"
        mod_name = match.group(1)
        mod_name = mod_name[1:] if mod_name else qt_base
        assert mod_name in unvisited_modules
        unvisited_modules.remove(mod_name)
        expected_meta = locate_module_data(expected, mod_name)
        verify_qt_package_stride(qt_packages, expected_meta)

    assert len(unvisited_modules) == 0, f"Failed to produce packages for {unvisited_modules}"


@pytest.mark.parametrize(
    "tool_name, tool_variant_name, is_expect_fail",
    (
        ("tools_qtcreator", "qt.tools.qtcreator", False),
        ("tools_qtcreator", "qt.tools.qtcreatordbg", False),
        ("tools_qtcreator", "qt.tools.qtcreatordev", False),
        ("tools_qtcreator", "qt.tools.qtifw", True),
        ("tools_qtdesignstudio", "qt.tools.qtdesignstudio", False),
    ),
)
def test_tools_variants(monkeypatch, tool_name, tool_variant_name, is_expect_fail: bool):
    host, target, base = "mac", "desktop", "https://example.com"
    datafile = f"{host}-{target}-{tool_name}"

    def _mock(self, *args):
        return (Path(__file__).parent / "data" / f"{datafile}-update.xml").read_text("utf-8")

    monkeypatch.setattr(QtArchives, "_download_update_xml", _mock)

    if is_expect_fail:
        expect_help = [f"Please use 'aqt list-tool {host} {target} {tool_name}' to show tool variants available."]
        with pytest.raises(NoPackageFound) as e:
            ToolArchives(host, target, tool_name, base, arch=tool_variant_name)
        assert e.type == NoPackageFound
        assert tool_variant_name in str(e.value), "Message should include the missing variant"
        assert e.value.suggested_action == expect_help
        return

    expect_json = json.loads((Path(__file__).parent / "data" / f"{datafile}-expect.json").read_text("utf-8"))
    try:
        expect = next(x for x in expect_json["variants_metadata"] if x["Name"] == tool_variant_name)
    except StopIteration:
        raise Exception("Wrong test data.")
    expected_7z_files = set(expect["DownloadableArchives"])
    qt_pkgs = ToolArchives(host, target, tool_name, base, arch=tool_variant_name).archives
    url_begin = f"online/qtsdkrepository/mac_x64/{target}/{tool_name}"
    expected_archive_url_pattern = re.compile(
        r"^" + re.escape(url_begin) + "/(" + expect["Name"] + ")/" + re.escape(expect["Version"]) + r"(.+\.7z)$"
    )

    for pkg in qt_pkgs:
        if not expect["Description"]:
            assert not pkg.package_desc
        else:
            assert pkg.package_desc == expect["Description"]
        url_match = expected_archive_url_pattern.match(pkg.archive_path)
        assert url_match
        actual_variant_name, archive_name = url_match.groups()
        assert actual_variant_name == tool_variant_name
        assert pkg.archive == archive_name
        assert archive_name in expected_7z_files
        expected_7z_files.remove(archive_name)
    assert len(expected_7z_files) == 0, f"Failed to produce QtPackages for {expected_7z_files}"


def to_xml(package_updates: Iterable[Dict]) -> str:
    def wrap(tag: str, content: str, is_multiline: bool = True):
        newline = "\n" if is_multiline else ""
        return f"<{tag}>{newline}{content}{newline}</{tag}>"

    return wrap(
        "Updates",
        "\n".join(
            [
                wrap("PackageUpdate", "\n".join([wrap(key, value, False) for key, value in pu.items()]))
                for pu in package_updates
            ]
        ),
    )


# Test the helper class
def test_module_to_package():
    qt_base_names = ["qt.999.clang", "qt9.999.clang", "qt9.999.addon.clang"]
    qtcharts_names = ["qt.qt6.620.addons.qtcharts.arch", "qt.qt6.620.qtcharts.arch", "qt.620.addons.qtcharts.arch"]

    mapping = ModuleToPackage({"qt_base": qt_base_names})
    for package_name in qt_base_names:
        assert mapping.has_package(package_name), "Package must exist in reverse mapping"
    mapping.add("qtcharts", qtcharts_names)
    for package_name in qtcharts_names:
        assert mapping.has_package(package_name), "Package must exist in reverse mapping"
    assert mapping.has_package(qt_base_names[0]), "Mapping for existing packages must remain unaffected"

    mapping.remove_module_for_package(qt_base_names[0])
    for package_name in qt_base_names:
        assert not mapping.has_package(package_name), "None of the qt_base packages may remain after removal"
    assert len(mapping) == 1, "There must be one remaining module name"

    mapping.remove_module_for_package(qtcharts_names[2])
    for package_name in qtcharts_names:
        assert not mapping.has_package(package_name), "None of the qtcharts packages may remain after removal"
    assert len(mapping) == 0, "There must be no remaining module names"


qt_5140_xml_weird_module = """
<Updates>
 <PackageUpdate>
  <Name>qt.qt5.5140.qtcharts.win32_mingw73</Name>
  <DisplayName>Qt Charts</DisplayName>
  <Description>blah blah blah</Description>
  <Version>5.14.0-0-201912110700</Version>
  <ReleaseDate>2019-12-11</ReleaseDate>
  <Dependencies>qt.qt5.5140.doc.qtcharts, qt.qt5.5140.examples.qtcharts</Dependencies>
  <AutoDependOn/>
  <DownloadableArchives>weird-qtcharts.7z</DownloadableArchives>
  <UpdateFile CompressedSize="791213" OS="Any" UncompressedSize="8196243"/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5140.win32_mingw73</Name>
  <DisplayName>Mingw 32-bit</DisplayName>
  <Description>blah blah blah</Description>
  <Version>5.14.0-0-201912110700</Version>
  <ReleaseDate>2019-12-11</ReleaseDate>
  <Dependencies>qt.tools.qtcreator, qt.qt5.5140.doc, qt.qt5.5140.examples</Dependencies>
  <AutoDependOn/>
  <DownloadableArchives>qtbase-mingw.7z, other-mingw.7z</DownloadableArchives>
  <UpdateFile CompressedSize="81303586" OS="Any" UncompressedSize="540178217"/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5140.debug_info.win32_mingw73</Name>
  <DisplayName>Desktop Mingw 32-bit debug information files</DisplayName>
  <Description>Qt 5.14.0 debug information files for Desktop Mingw 32-bit</Description>
  <Version>5.14.0-0-201912110700</Version>
  <ReleaseDate>2019-12-11</ReleaseDate>
  <AutoDependOn>qt.qt5.5140.debug_info, qt.qt5.5140.win32_mingw73</AutoDependOn>
  <Dependencies>qt.qt5.5140.win32_mingw73</Dependencies>
  <DownloadableArchives>qtbase-debug_info.7z, weird-debug_info.7z, somethingELSE-debug_info.7z</DownloadableArchives>
  <UpdateFile CompressedSize="459720623" OS="Any" UncompressedSize="3579147640"/>
 </PackageUpdate>
</Updates>
"""
qt_doc_5152_xml_weird_module = """
<Updates>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc.qtcharts</Name>
  <DisplayName>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</DisplayName>
  <Description>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <DownloadableArchives>weird-qtcharts-docs.7z</DownloadableArchives>
  <UpdateFile UncompressedSize="16802053" OS="Any" CompressedSize="8714357"/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc</Name>
  <DisplayName>Qt 5.15.2 Documentation</DisplayName>
  <Description>Qt 5.15.2 documentation</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <Dependencies>qt.tools</Dependencies>
  <DownloadableArchives>tqtc-docs.7z, other-docs.7z</DownloadableArchives>
  <UpdateFile UncompressedSize="402906410" OS="Any" CompressedSize="134528625"/>
 </PackageUpdate>
</Updates>
"""
qt_doc_5152_xml_no_archives = """
<Updates>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc.qtcharts</Name>
  <DisplayName>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</DisplayName>
  <Description>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <Dependencies>lots.of.stuff</Dependencies>
  <DownloadableArchives/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc</Name>
  <DisplayName>Qt 5.15.2 Documentation</DisplayName>
  <Description>Qt 5.15.2 documentation</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <Dependencies>lots.more.stuff</Dependencies>
  <DownloadableArchives></DownloadableArchives>
 </PackageUpdate>
</Updates>
"""
qt_example_5152_xml_module = """
<Updates>
<PackageUpdate>
<Name>qt.qt5.5152.examples</Name>
<DisplayName>Qt 5.15.2 Examples</DisplayName>
<Description>Qt 5.15.2 Examples</Description>
<Version>5.15.2-0-202011130614</Version>
<ReleaseDate>2020-11-13</ReleaseDate>
<Dependencies>qt.tools</Dependencies>
<Virtual>true</Virtual>
<SortingPriority>1</SortingPriority>
<DownloadableArchives>tqtc-qt5-examples.7z, qtbase-examples.7z, qtdoc-examples.7z</DownloadableArchives>
<UpdateFile OS="Any" UncompressedSize="150199927" CompressedSize="112808235"/>
<SHA1>8bb69229612cc0ff129e854a9fa9834731fd584d</SHA1>
</PackageUpdate>
<PackageUpdate>
<Name>qt.qt5.5152.examples.qtcharts</Name>
<DisplayName>Examples for Qt 5.15.2 GPLv3 components (QtCharts)</DisplayName>
<Description>Examples for Qt 5.15.2 GPLv3 components (QtCharts)</Description>
<Version>5.15.2-0-202011130614</Version>
<ReleaseDate>2020-11-13</ReleaseDate>
<Virtual>true</Virtual>
<SortingPriority>1</SortingPriority>
<DownloadableArchives>qtcharts-examples.7z</DownloadableArchives>
<UpdateFile OS="Any" UncompressedSize="529204" CompressedSize="52228"/>
<SHA1>b40e53660ad4762c4867a4ebf9945029e988c01b</SHA1>
</PackageUpdate>
</Updates>
"""


def make_qt_archives(subarchives, modules, is_include_base) -> QtArchives:
    return QtArchives(
        "mac",
        "desktop",
        "5.14.0",
        "win32_mingw73",
        "www.example.com",
        subarchives,
        modules,
        "all" in modules,
        is_include_base,
    )


def make_doc_archives(subarchives, modules, is_include_base) -> SrcDocExamplesArchives:
    return SrcDocExamplesArchives(
        flavor="doc",
        os_name="mac",
        target="desktop",
        version="5.15.2",
        base="www.example.com",
        subarchives=subarchives,
        modules=modules,
        all_extra="all" in modules,
        is_include_base_package=is_include_base,
    )


def make_example_archives(subarchives, modules, is_include_base) -> SrcDocExamplesArchives:
    return SrcDocExamplesArchives(
        flavor="examples",
        os_name="linux",
        target="desktop",
        version="5.15.2",
        base="www.example.com",
        subarchives=subarchives,
        modules=modules,
        all_extra="all" in modules,
        is_include_base_package=is_include_base,
    )


@pytest.mark.parametrize(
    "subarchives, modules, is_include_base, xml, make_archives_fn, expect_archives",
    (
        (["qtbase"], [], True, qt_5140_xml_weird_module, make_qt_archives, {"qtbase-mingw.7z"}),
        # --archives should apply to debug_info and base, but not qtcharts module
        (
            ["qtbase"],
            ["all"],
            True,
            qt_5140_xml_weird_module,
            make_qt_archives,
            {"qtbase-mingw.7z", "qtbase-debug_info.7z", "weird-qtcharts.7z"},
        ),
        # don't allow archives from debug_info
        (
            ["qtbase"],
            ["qtcharts"],
            True,
            qt_5140_xml_weird_module,
            make_qt_archives,
            {"qtbase-mingw.7z", "weird-qtcharts.7z"},
        ),
        # don't include anything from base module
        (["qtbase"], [], False, qt_5140_xml_weird_module, make_qt_archives, set()),
        # --archives should apply to debug_info
        (
            ["qtbase"],
            ["all"],
            False,
            qt_5140_xml_weird_module,
            make_qt_archives,
            {"qtbase-debug_info.7z", "weird-qtcharts.7z"},
        ),
        # don't allow archives from debug_info
        (["qtbase"], ["qtcharts"], False, qt_5140_xml_weird_module, make_qt_archives, {"weird-qtcharts.7z"}),
        (["tqtc"], [], True, qt_doc_5152_xml_weird_module, make_doc_archives, {"tqtc-docs.7z"}),
        (
            ["tqtc"],
            ["all"],
            True,
            qt_doc_5152_xml_weird_module,
            make_doc_archives,
            {"tqtc-docs.7z", "weird-qtcharts-docs.7z"},
        ),
        (
            ["tqtc"],
            ["qtcharts"],
            True,
            qt_doc_5152_xml_weird_module,
            make_doc_archives,
            {"tqtc-docs.7z", "weird-qtcharts-docs.7z"},
        ),
        (["tqtc"], [], False, qt_doc_5152_xml_weird_module, make_doc_archives, set()),
        (["tqtc"], ["all"], False, qt_doc_5152_xml_weird_module, make_doc_archives, {"weird-qtcharts-docs.7z"}),
        (["tqtc"], ["qtcharts"], False, qt_doc_5152_xml_weird_module, make_doc_archives, {"weird-qtcharts-docs.7z"}),
        (["qtdoc"], ["qtcharts"], False, qt_example_5152_xml_module, make_example_archives, {"qtcharts-examples.7z"}),
        ([], [], True, qt_doc_5152_xml_no_archives, make_doc_archives, set()),
    ),
)
def test_archives_weird_module_7z_name(
    monkeypatch,
    subarchives: List[str],
    modules: List[str],
    is_include_base: bool,
    xml: str,
    make_archives_fn,
    expect_archives: Set[str],
):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args: xml)
    monkeypatch.setattr("aqt.archives.get_hash", lambda *args, **kwargs: hashlib.sha256(bytes(xml, "utf-8")).hexdigest())

    qt_archives = make_archives_fn(subarchives, modules, is_include_base)
    archives = {pkg.archive for pkg in qt_archives.archives}
    assert archives == expect_archives


@pytest.mark.parametrize(
    "in_file,expect_out_file",
    [
        ("windows-5140-update.xml", "windows-5140-expect.json"),
    ],
)
def test_parse_updates(in_file: str, expect_out_file: str):
    xml = (Path(__file__).parent / "data" / in_file).read_text("utf-8")
    expect_all = json.loads((Path(__file__).parent / "data" / expect_out_file).read_text("utf-8"))
    base = ""
    architectures = expect_all["architectures"]
    update_xml = Updates.fromstring(base, xml)
    expect_metadata = expect_all["modules_metadata_by_arch"]
    for arch in architectures:
        expect_update = expect_metadata[arch]
        updates = update_xml.get_from(arch, True)
        for entry in updates:
            for expect in expect_update:
                if expect["Name"] == entry.name:
                    assert entry.full_version == expect["Version"]
                    assert entry.release_date == expect["ReleaseDate"]
                    assert entry.description == expect["Description"]
                    count = 0
                    for item in entry.downloadable_archives:
                        count += 1
                        assert item in expect["DownloadableArchives"]
                    assert count == len(expect["DownloadableArchives"])
                    count = 0
                    for item in entry.auto_dependon:
                        count += 1
                        assert item in expect["AutoDependOn"]
                    assert count == len(expect["AutoDependOn"])
                    for item in entry.dependencies:
                        assert item in [expect["Dependencies"]]


@pytest.mark.parametrize(
    "target,base,in_file,tool_file,expect",
    [
        (
            "qt.qt6.620.qt5compat.android_armv7",
            "https://download.qt.io/online/qtsdkrepository/windows_x86/android/",
            "windows-620-android-armv7-update.xml",
            "windows-desktop-tools-qtcreator-updates.xml",
            "qt.tools.qtcreator",
        ),
    ],
)
def test_parse_and_get_packages(target: str, base, in_file: str, tool_file: str, expect: str):
    xml = (Path(__file__).parent / "data" / in_file).read_text("utf-8")
    tool = (Path(__file__).parent / "data" / tool_file).read_text("utf-8")
    update_xml = Updates.fromstring(base, xml)
    tool_xml = Updates.fromstring(base, tool)
    update_xml.merge(tool_xml)
    packages = update_xml.get_depends(target)
    assert expect in packages
    assert len(packages) == 5


@pytest.mark.parametrize(
    "target,in_file,expect_depend",
    [
        ("qt.qt5.5140.qtcharts.win32_mingw73", "windows-5140-update.xml", "qt.tools.win32_mingw730"),
    ],
)
def test_get_module_to_package(target: str, in_file: str, expect_depend: str):
    xml = (Path(__file__).parent / "data" / in_file).read_text("utf-8")
    base = ""
    update_xml = Updates.fromstring(base, xml)
    module = target.split(".")[-2]
    #
    packages = update_xml.get_depends(target)
    module_to_package = ModuleToPackage({module: packages})
    assert module_to_package.has_package(target)
    assert module_to_package.has_package(expect_depend)


@pytest.mark.parametrize(
    "qt_version, modules, message",
    [
        ("6.11.1", ["qtpdf@6.140.0"], "not supported"),
        ("6.12.0", ["qtdummyext@6.140.0"], "not supported"),
        ("6.12.0", ["qtcharts@6.140.0"], "not supported"),
        ("6.12.0", ["qtpdf@6.140.0", "qtpdf@6.150.0"], "multiple versions"),
        *[
            ("6.12.0", [f"qtpdf@{version}"], "Invalid extension version")
            for version in ["", "6.140", "6.140.0@6.150.0", "7.140.0", "6.140.10", "6.140.0-beta", "6.140.0+build"]
        ],
    ],
)
def test_extension_request_syntax(monkeypatch, qt_version, modules, message):
    from aqt.exceptions import CliInputError

    def unexpected_download(*args, **kwargs):
        pytest.fail("Invalid extension syntax must fail before downloading metadata")

    monkeypatch.setattr(QtArchives, "_download_update_xml", unexpected_download)
    with pytest.raises(CliInputError, match=message):
        QtArchives("windows", "desktop", qt_version, "win64_msvc2022_64", Settings.baseurl, modules=modules)


@pytest.mark.parametrize(
    "modules, all_extra, expected, discovery",
    [
        (["qtpdf@6.140.0"], False, {"qtpdf": "61400"}, set()),
        (["qtpdf"], False, {"qtpdf": "61500"}, {"qtpdf"}),
        (["qtwebengine", "qtpdf@6.140.0"], False, {"qtpdf": "61400", "qtwebengine": "61500"}, {"qtwebengine"}),
        (["qtpdf", "qtpdf@6.140.0"], False, {"qtpdf": "61400"}, set()),
        (["qtpdf@6.140.0", "qtpdf@6.140.0"], False, {"qtpdf": "61400"}, set()),
        (["all"], True, {"qtpdf": "61500", "qtwebengine": "61500"}, {"qtpdf", "qtwebengine"}),
        (["all", "qtpdf@6.140.0"], True, {"qtpdf": "61400", "qtwebengine": "61500"}, {"qtwebengine"}),
        ([], False, {}, set()),
    ],
)
def test_install_versioned_extensions(monkeypatch, modules, all_extra, expected, discovery):
    from aqt.metadata import MetadataFactory

    arch = "win64_msvc2022_64"
    discovered = []
    downloads = []

    def fetch_http(self, url, is_check_hash=True):
        assert self.base_url == "https://example.com/qt"
        assert not is_check_hash
        extension = url.split("/")[-3]
        assert extension in discovery
        discovered.append(extension)
        # Numeric ordering must win over lexicographic ordering (6.99.0 vs 6.150.0).
        return "".join(f'<a href="{v}/">{v}/</a>' for v in ["6990", "61400", "61500", "61500_backup", "71500"])

    def download(self, url, silent=False):
        downloads.append(url)
        if "/extensions/" not in url:
            name = f"qt.qt6.6120.{arch}"
        else:
            ext, qt_version, ext_version, ext_arch, filename = url.split("/")[-5:]
            assert qt_version == "6120"
            assert ext_version == expected[ext]
            assert ext_arch == "msvc2022_64"
            name = f"extensions.{ext}.6120.{ext_version}.{arch}"
        return f"""<Updates><PackageUpdate>
          <Name>{name}</Name><Version>6.12.0-123</Version>
          <Description>Test package</Description><DownloadableArchives>test.7z</DownloadableArchives>
        </PackageUpdate></Updates>"""

    monkeypatch.setattr(MetadataFactory, "fetch_http", fetch_http)
    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    archives = QtArchives(
        "windows", "desktop", "6.12.0", arch, "https://example.com/qt", modules=modules, all_extra=all_extra
    ).get_packages()
    assert set(discovered) == discovery
    assert len(discovered) == len(discovery)
    assert len(downloads) == len(expected) + 1
    assert len(archives) == len(expected) + 1
    for ext, version in expected.items():
        package_name = f"extensions.{ext}.6120.{version}.{arch}"
        package = next(p for p in archives if p.pkg_update_name == package_name)
        assert package.archive_path == (
            f"online/qtsdkrepository/windows_x86/extensions/{ext}/6120/{version}/msvc2022_64/"
            f"{package_name}/6.12.0-123test.7z"
        )


@pytest.mark.parametrize("threshold", [None, Version("6.14.0")])
@pytest.mark.parametrize("qualified", [False, True])
def test_install_unversioned_extension(monkeypatch, threshold, qualified):
    from aqt.exceptions import CliInputError
    from aqt.metadata import MetadataFactory, QtRepoProperty

    monkeypatch.setattr(QtRepoProperty, "known_extensions", lambda version: {"qtdummyext": threshold})

    def no_discovery(*args, **kwargs):
        pytest.fail("Unversioned extensions must not trigger version discovery")

    def download(self, url, silent=False):
        assert not qualified, "Invalid version specifier should fail before downloading metadata"
        if "/extensions/" not in url:
            return "<Updates/>"
        assert url.endswith("/extensions/qtdummyext/6120/msvc2022_64/Updates.xml")
        return """<Updates><PackageUpdate>
            <Name>extensions.qtdummyext.6120.win64_msvc2022_64</Name>
            <Version>6.12.0</Version><DownloadableArchives>dummy.7z</DownloadableArchives>
        </PackageUpdate></Updates>"""

    monkeypatch.setattr(MetadataFactory, "fetch_extension_versions", no_discovery)
    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    args = ("windows", "desktop", "6.12.0", "win64_msvc2022_64", Settings.baseurl)
    if qualified:
        with pytest.raises(CliInputError, match="not supported"):
            QtArchives(*args, modules=["qtdummyext@6.140.0"], is_include_base_package=False)
    else:
        archives = QtArchives(*args, modules=["qtdummyext"], is_include_base_package=False).get_packages()
        assert len(archives) == 1
        assert archives[0].pkg_update_name == "extensions.qtdummyext.6120.win64_msvc2022_64"


@pytest.mark.parametrize("missing", ["index", "versions", "architecture"])
@pytest.mark.parametrize("qualified", [False, True])
def test_missing_extension_version(monkeypatch, missing, qualified):
    from aqt.exceptions import ArchiveDownloadError
    from aqt.metadata import MetadataFactory

    def fetch_versions(*args):
        assert not qualified, "Explicit versions do not require directory discovery"
        if missing == "index":
            raise ArchiveDownloadError("Missing directory listing")
        return {} if missing == "versions" else {Version("6.140.0"): "61400"}

    def download(self, url, silent=False):
        if "/extensions/" in url:
            assert "/61400/" in url, "Never fall back to stale unversioned metadata"
        return "<Updates/>"

    monkeypatch.setattr(MetadataFactory, "fetch_extension_versions", fetch_versions)
    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    with pytest.raises(NoPackageFound, match="qtpdf"):
        QtArchives(
            "windows",
            "desktop",
            "6.12.0",
            "win64_msvc2022_64",
            Settings.baseurl,
            modules=["qtpdf@6.140.0" if qualified else "qtpdf"],
            is_include_base_package=False,
        )


@pytest.mark.parametrize(
    "modules,all_extra,connection_failure",
    [([], False, False), (["qt3d"], False, False), (["all"], True, False), (["qt3d"], False, True), (["all"], True, True)],
)
def test_install_split_windows_qt3d(monkeypatch, modules, all_extra, connection_failure):
    arch = "win64_msvc2022_64"
    root = "online/qtsdkrepository/windows_x86/desktop/qt6_6121/qt6_6121_msvc2022_64"
    base_package = f"qt.qt6.6121.{arch}"
    qt3d_package = f"qt.qt6.6121.addons.qt3d.{arch}"
    fallback = "https://fallback.example.com/qt"
    requests = []
    Settings.config.set("mirrors", "fallbacks", fallback)
    monkeypatch.setattr(QtRepoProperty, "known_extensions", lambda version: {})

    def download(self, url, silent=False):
        requests.append((self.base, url))
        if url == f"{root}/Updates.xml":
            package, archive = base_package, "qtbase-test.7z"
        else:
            assert url == f"{root}_qt3d/Updates.xml"
            if connection_failure and self.base == Settings.baseurl:
                raise ArchiveConnectionError("Primary split catalog is unreachable")
            package, archive = qt3d_package, "qt3d-test.7z"
        return f"""<Updates><PackageUpdate>
          <Name>{package}</Name><Version>6.12.1-123</Version>
          <DownloadableArchives>{archive}</DownloadableArchives>
          <Operations><Operation name="Extract">
            <Argument>@TargetDir@/6.12.1/msvc2022_64</Argument><Argument>{archive}</Argument>
          </Operation></Operations>
        </PackageUpdate></Updates>"""

    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    archives = retry_on_bad_connection(
        lambda base: QtArchives("windows", "desktop", "6.12.1", arch, base, modules=modules, all_extra=all_extra),
        Settings.baseurl,
    ).get_packages()

    catalog_paths = [f"{root}/Updates.xml"]
    if modules:
        catalog_paths.append(f"{root}_qt3d/Updates.xml")
    expected_requests = [(Settings.baseurl, path) for path in catalog_paths]
    if connection_failure:
        expected_requests.extend((fallback, path) for path in catalog_paths)
    assert requests == expected_requests

    assert archives[0].pkg_update_name == base_package
    if modules:
        assert len(archives) == 2
        assert archives[1].base_url == (fallback if connection_failure else Settings.baseurl)
        assert archives[1].archive_path == f"{root}_qt3d/{qt3d_package}/6.12.1-123qt3d-test.7z"
        assert archives[1].archive_install_path == "6.12.1/msvc2022_64"
    else:
        assert len(archives) == len(requests) == 1
