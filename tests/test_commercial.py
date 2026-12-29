import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import pytest

from aqt.commercial import CommercialInstaller, QtPackageInfo, QtPackageManager
from aqt.exceptions import DiskAccessNotPermitted
from aqt.helper import Settings, get_qt_account_path, get_qt_installer_name, get_qt_installers
from aqt.installer import Cli
from aqt.metadata import Version


class CompletedProcess:
    def __init__(self, args, returncode):
        self.args = args
        self.returncode = returncode
        self.stdout = None
        self.stderr = None


# Test data
MOCK_XML_RESPONSE = """<?xml version="1.0" encoding="UTF-8"?>
<availablepackages>
    <package name="qt.qt6.680.gcc_64" displayname="Desktop gcc" version="6.8.0-0-202312011"/>
    <package name="qt.qt6.680.addons.qtquick3d" displayname="Qt Quick 3D" version="6.8.0-0-202312011"/>
</availablepackages>"""

TEST_EMAIL = os.getenv("AQT_TEST_EMAIL")
TEST_PASSWORD = os.getenv("AQT_TEST_PASSWORD")


@pytest.fixture
def commercial_installer():
    return CommercialInstaller(
        target="desktop",
        arch="gcc_64",
        version="6.8.0",
        username=TEST_EMAIL,
        password=TEST_PASSWORD,
        output_dir="./test_output",
    )


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    "cmd, expected_arch, expected_err",
    [
        pytest.param(
            "install-qt-official desktop {} 6.8.0",
            {"windows": "win64_msvc2022_64", "linux": "linux_gcc_64", "mac": "clang_64"},
            "No Qt account credentials found",
        ),
    ],
)
def test_cli_login_qt_commercial(capsys, monkeypatch, cmd, expected_arch, expected_err):
    """Test commercial Qt installation command"""
    # Detect current platform
    current_platform = sys.platform.lower()
    arch = expected_arch[current_platform]
    cmd = cmd.format(arch)

    if get_qt_account_path().exists():
        os.remove(get_qt_account_path())

    cli = Cli()
    cli._setup_settings()
    cli.run(cmd.split())

    out, err = capsys.readouterr()
    assert expected_err in err or expected_err in out


def test_package_manager_init():
    """Test QtPackageManager initialization"""
    manager = QtPackageManager(
        arch="gcc_64",
        version=Version("6.8.0"),
        target="desktop",
        username=TEST_EMAIL,
        password=TEST_PASSWORD,
    )
    assert manager.arch == "gcc_64"
    assert str(manager.version) == "6.8.0"
    assert manager.target == "desktop"
    assert manager.username == TEST_EMAIL
    assert manager.password == TEST_PASSWORD


@pytest.mark.parametrize(
    "xml_content, expected_packages",
    [
        (
            MOCK_XML_RESPONSE,
            [
                QtPackageInfo(name="qt.qt6.680.gcc_64", displayname="Desktop gcc", version="6.8.0-0-202312011"),
                QtPackageInfo(name="qt.qt6.680.addons.qtquick3d", displayname="Qt Quick 3D", version="6.8.0-0-202312011"),
            ],
        )
    ],
)
def test_parse_packages_xml(xml_content: str, expected_packages: List[QtPackageInfo]):
    """Test parsing of package XML data"""
    manager = QtPackageManager(arch="gcc_64", version=Version("6.8.0"), target="desktop")
    manager._parse_packages_xml(xml_content)

    assert len(manager.packages) == len(expected_packages)
    for actual, expected in zip(manager.packages, expected_packages):
        assert actual.name == expected.name
        assert actual.displayname == expected.displayname
        assert actual.version == expected.version


def test_commercial_installer_auto_answers():
    """Test generation of auto-answer options"""
    auto_answers = CommercialInstaller.get_auto_answers()
    assert "OperationDoesNotExistError=Ignore" in auto_answers
    assert "OverwriteTargetDirectory=No" in auto_answers
    assert "telemetry-question=No" in auto_answers


@pytest.mark.parametrize(
    "installer_path, override, username, password, output_dir, no_unattended, expected_cmd",
    [
        (
            "/path/to/installer",
            None,
            "user",
            "pass",
            "./output",
            False,
            [
                "/path/to/installer",
                "--accept-licenses",
                "--accept-obligations",
                "--confirm-command",
                "--email",
                "user",
                "--pw",
                "pass",
                "--root",
                str(Path("./output").absolute()),
                "--auto-answer",
                CommercialInstaller.get_auto_answers(),
            ],
        ),
        (
            "/path/to/installer",
            ["--override", "arg1", "arg2"],
            None,
            None,
            None,
            True,
            ["/path/to/installer", "--override", "arg1", "arg2"],
        ),
    ],
)
def test_build_command(
    installer_path: str,
    override: Optional[List[str]],
    username: Optional[str],
    password: Optional[str],
    output_dir: Optional[str],
    no_unattended: bool,
    expected_cmd: List[str],
):
    """Test building of installer command"""
    cmd = CommercialInstaller.build_command(
        installer_path,
        override=override,
        username=username,
        password=password,
        output_dir=output_dir,
        no_unattended=no_unattended,
    )
    assert cmd == expected_cmd


@pytest.fixture(scope="module")
def get_qt_installers_once():
    cache = {}

    def _get():
        if "data" not in cache:
            cache["data"] = get_qt_installers()
        return cache["data"]

    return _get


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    "osarch, expected_suffix",
    [
        pytest.param("windows-x64", ".exe"),
        pytest.param("windows-arm64", ".exe"),
        pytest.param("linux-x64", ".run"),
        pytest.param("linux-arm64", ".run"),
        pytest.param("mac-x64", ".dmg"),
        pytest.param("mac-arm64", ".dmg"),
    ],
)
def test_commercial_installer_names(monkeypatch, get_qt_installers_once, osarch, expected_suffix):
    """Test installer names finder"""

    monkeypatch.setattr("aqt.helper.get_os_arch", lambda: osarch)
    monkeypatch.setattr("aqt.helper.get_qt_installers", lambda: get_qt_installers_once())

    installer_name = get_qt_installer_name()

    assert installer_name.endswith(expected_suffix)


@pytest.mark.parametrize(
    "modules, expected_command",
    [
        (None, ["install", "qt.qt6.680.gcc_64"]),
        (["qtquick3d"], ["install", "qt.qt6.680.gcc_64", "qt.qt6.680.addons.qtquick3d"]),
        (["all"], ["install", "qt.qt6.680.gcc_64", "qt.qt6.680.addons.qtquick3d"]),
    ],
)
def test_get_install_command(monkeypatch, modules: Optional[List[str]], expected_command: List[str]):
    """Test generation of install commands"""
    manager = QtPackageManager(arch="gcc_64", version=Version("6.8.0"), target="desktop")

    def mock_gather_packages(self, installer_path: str) -> None:
        self.packages = [
            QtPackageInfo(name="qt.qt6.680.gcc_64", displayname="Desktop gcc", version="6.8.0"),
            QtPackageInfo(name="qt.qt6.680.addons.qtquick3d", displayname="Qt Quick 3D", version="6.8.0"),
        ]

    monkeypatch.setattr(QtPackageManager, "gather_packages", mock_gather_packages)

    command = manager.get_install_command(modules, "./temp")
    assert command == expected_command


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    "cmd, arch_dict, details, expected_command",
    [
        (
            "install-qt-official desktop {} 6.8.1 --outputdir ./install-qt-official --email {} --pw {}",
            {"windows": "win64_msvc2022_64", "linux": "linux_gcc_64", "mac": "clang_64"},
            ["./install-qt-official", "qt6", "681"],
            "qt-unified-{}-x64-online.run --email ******** --pw ******** --root {} "
            "--accept-licenses --accept-obligations "
            "--confirm-command "
            "--auto-answer OperationDoesNotExistError=Ignore,OverwriteTargetDirectory=No,"
            "stopProcessesForUpdates=Cancel,installationErrorWithCancel=Cancel,installationErrorWithIgnore=Ignore,"
            "AssociateCommonFiletypes=Yes,telemetry-question=No install qt.{}.{}.{}",
        ),
        (
            "install-qt-official desktop {} 6.8.1 --outputdir ./install-qt-official --email {} --pw {}",
            {"windows": "win64_msvc2022_64", "linux": "linux_gcc_64", "mac": "clang_64"},
            ["./install-qt-official", "qt6", "681"],
            "qt-unified-{}-x64-online.run --email ******** --pw ******** --root {} "
            "--accept-licenses --accept-obligations "
            "--confirm-command "
            "--auto-answer OperationDoesNotExistError=Ignore,OverwriteTargetDirectory=Yes,"
            "stopProcessesForUpdates=Cancel,installationErrorWithCancel=Cancel,installationErrorWithIgnore=Ignore,"
            "AssociateCommonFiletypes=Yes,telemetry-question=No install qt.{}.{}.{}",
        ),
        (
            "install-qt linux desktop 6.8.1 {} --outputdir ./install-qt-flag --use-official-installer {} {}",
            {"windows": "win64_msvc2022_64", "linux": "linux_gcc_64", "mac": "clang_64"},
            ["./install-qt-official", "qt6", "681"],
            "{} --email ******** --pw ******** --root {} "
            "--accept-licenses --accept-obligations "
            "--confirm-command "
            "--auto-answer OperationDoesNotExistError=Ignore,OverwriteTargetDirectory=Yes,"
            "stopProcessesForUpdates=Cancel,installationErrorWithCancel=Cancel,installationErrorWithIgnore=Ignore,"
            "AssociateCommonFiletypes=Yes,telemetry-question=No install qt.{}.{}.{}",
        ),
    ],
)
def test_install_qt_commercial(
    capsys, tmp_path, monkeypatch, cmd: str, arch_dict: dict[str, str], details: list[str], expected_command: str
) -> None:
    """Test commercial Qt installation command"""

    def mock_safely_run(*args, **kwargs):
        return CompletedProcess(args=args[0], returncode=0)

    def mock_get_default_local_cache_path(*args, **kwargs):
        return tmp_path.joinpath("cache")

    monkeypatch.setattr("aqt.commercial.safely_run", mock_safely_run)
    monkeypatch.setattr("aqt.helper.get_default_local_cache_path", mock_get_default_local_cache_path)

    current_platform = sys.platform.lower()
    arch = arch_dict[current_platform]

    abs_out = Path(details[0]).absolute()

    # Get the email and password from the test parameters
    email = TEST_EMAIL
    password = TEST_PASSWORD

    formatted_cmd = cmd.format(arch, email, password)
    if expected_command.startswith("install-qt-official"):
        formatted_expected = expected_command.format(current_platform, abs_out, *details[1:], arch)
    else:
        formatted_expected = expected_command.format(get_qt_installer_name(), abs_out, *details[1:], arch)

    cli = Cli()
    cli._setup_settings()

    # First test the normal installation command
    try:
        cli.run(formatted_cmd.split())
    except AttributeError:
        out = " ".join(capsys.readouterr())
        assert str(out).find(formatted_expected) >= 0

    abs_out.joinpath(f"6.8.{str(details[2])[-1]}").mkdir(exist_ok=True, parents=True)

    # Create a new command with the temp directory
    new_cmd = (
        f"install-qt-official desktop {arch} 6.8.{str(details[2])[-1]} --outputdir {abs_out} --email {email} --pw {password}"
    )

    # This should raise DiskAccessNotPermitted only for the first test (680)
    if details[2] == "680":
        with pytest.raises(DiskAccessNotPermitted) as exc_info:
            cli.run(new_cmd.split())
        assert "Target directory" in str(exc_info.value)
        assert "already exists" in str(exc_info.value)
    else:
        cli.run(new_cmd.split())

    def modify_qt_config(content, endwith):
        """
        Takes content of INI file as string and returns modified content
        """
        lines = content.splitlines()
        in_qt_commercial = False
        modified = []

        for line in lines:
            if line.strip() == "[qtofficial]":
                in_qt_commercial = True

            if endwith is not None and endwith in ["Yes", "No"] and "overwrite_target_directory : " in line:
                line = f"overwrite_target_directory : {endwith}"
            elif in_qt_commercial and "overwrite_target_directory : No" in line:
                line = "overwrite_target_directory : Yes"
            elif in_qt_commercial and "overwrite_target_directory : Yes" in line:
                line = "overwrite_target_directory : No"

            modified.append(line)

        return "\n".join(modified) + "\n"

    script_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(script_dir, "../aqt/settings.ini")

    with open(config_path, "r") as f:
        content = f.read()

    if expected_command.startswith("install-qt-official"):
        modified_content = modify_qt_config(content, None)
    else:
        modified_content = modify_qt_config(content, "No")

    with open(config_path, "w") as f:
        f.write(modified_content)
        Settings._initialize()

    shutil.rmtree(abs_out)


@pytest.mark.parametrize(
    "args, expected_error",
    [
        (["list-qt-official", "--bad-flag"], "usage: aqt [-h] [-c CONFIG]"),
    ],
)
def test_list_qt_commercial_errors(capsys, args, expected_error):
    """Test error handling in list-qt-official command"""
    cli = Cli()
    with pytest.raises(SystemExit):
        cli.run(args)
    _, err = capsys.readouterr()
    assert expected_error in err


def test_list_qt_official_missing_installer(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr("aqt.helper.get_default_local_temp_path", lambda: tmp_path)
    monkeypatch.setattr("aqt.helper.get_os_arch", lambda: "mac-arm64")
    monkeypatch.setattr("aqt.helper.get_qt_installers", lambda: {})

    assert Cli().run(["list-qt-official", "wasm"]) == 1

    _, err = capsys.readouterr()
    assert "No Qt installer found for mac-arm64" in err
    assert "KeyError" not in err
    assert "PLEASE FILE A BUG REPORT" not in err


@pytest.mark.parametrize("search_term", [None, "wasm", r"qt\.qt6\."])
def test_list_qt_official_package_search(monkeypatch, search_term):
    calls = []

    def mock_search(self, args):
        calls.append((args.search_term, args.email, args.pw))

    monkeypatch.setattr(Cli, "run_list_qt_commercial", mock_search)
    args = ["list-qt-official", "--email", "user@example.com", "--pw", "test-password"]
    if search_term is not None:
        args.append(search_term)
    assert Cli().run(args) == 0
    assert calls == [(search_term, "user@example.com", "test-password")]


def test_commercial_installer_failure_does_not_log_success(monkeypatch, tmp_path, caplog):
    installer_path = tmp_path / "tmp" / "qt-online-installer"
    monkeypatch.setattr("aqt.helper.get_default_local_temp_path", lambda: tmp_path / "tmp")
    monkeypatch.setattr("aqt.helper.get_default_local_cache_path", lambda: tmp_path / "cache")
    monkeypatch.setattr("aqt.commercial.get_qt_installer_name", lambda: "qt-online-installer")
    monkeypatch.setattr("aqt.commercial.download_installer", lambda *args, **kwargs: None)
    monkeypatch.setattr("aqt.commercial.prepare_installer", lambda *args, **kwargs: installer_path)

    def fail_run(cmd, timeout):
        raise subprocess.CalledProcessError(3, cmd)

    monkeypatch.setattr("aqt.commercial.safely_run", fail_run)

    installer = CommercialInstaller(
        target="",
        arch="",
        version=None,
        username="user@example.com",
        password="secret",
        output_dir=str(tmp_path / "qt"),
        override=["install", "qt.qt6.680.clang_64"],
    )
    with caplog.at_level(logging.INFO):
        with pytest.raises(subprocess.CalledProcessError) as exc:
            installer.install()

    assert exc.value.returncode == 3
    assert "Installation failed:" in caplog.text
    assert "Qt installation completed successfully" not in caplog.text


def test_commercial_installer_success_logs_completion(monkeypatch, tmp_path, caplog):
    installer_path = tmp_path / "tmp" / "qt-online-installer"
    monkeypatch.setattr("aqt.helper.get_default_local_temp_path", lambda: tmp_path / "tmp")
    monkeypatch.setattr("aqt.helper.get_default_local_cache_path", lambda: tmp_path / "cache")
    monkeypatch.setattr("aqt.commercial.get_qt_installer_name", lambda: "qt-online-installer")
    monkeypatch.setattr("aqt.commercial.download_installer", lambda *args, **kwargs: None)
    monkeypatch.setattr("aqt.commercial.prepare_installer", lambda *args, **kwargs: installer_path)
    monkeypatch.setattr("aqt.commercial.safely_run", lambda cmd, timeout: None)

    installer = CommercialInstaller(
        target="",
        arch="",
        version=None,
        username="user@example.com",
        password="secret",
        output_dir=str(tmp_path / "qt"),
        override=["install", "qt.qt6.680.clang_64"],
    )
    with caplog.at_level(logging.INFO):
        installer.install()

    assert "Qt installation completed successfully" in caplog.text


def test_cli_official_commands_propagate_subprocess_errors(monkeypatch, tmp_path, capsys):
    installer_path = tmp_path / "tmp" / "qt-online-installer"
    monkeypatch.setattr("aqt.helper.get_default_local_temp_path", lambda: tmp_path / "tmp")
    monkeypatch.setattr("aqt.helper.get_default_local_cache_path", lambda: tmp_path / "cache")
    monkeypatch.setattr("aqt.installer.get_qt_installer_name", lambda: "qt-online-installer")
    monkeypatch.setattr("aqt.installer.download_installer", lambda *args, **kwargs: None)
    monkeypatch.setattr("aqt.installer.prepare_installer", lambda *args, **kwargs: installer_path)
    monkeypatch.setattr("aqt.commercial.get_qt_installer_name", lambda: "qt-online-installer")
    monkeypatch.setattr("aqt.commercial.download_installer", lambda *args, **kwargs: None)
    monkeypatch.setattr("aqt.commercial.prepare_installer", lambda *args, **kwargs: installer_path)

    def fail_save_output(cmd, timeout):
        raise subprocess.CalledProcessError(127, cmd, output="stdout diag", stderr="missing lib")

    def fail_run(cmd, timeout):
        raise subprocess.CalledProcessError(3, cmd)

    monkeypatch.setattr("aqt.installer.safely_run_save_output", fail_save_output)
    monkeypatch.setattr("aqt.commercial.safely_run", fail_run)

    assert Cli().run(["list-qt-official", "wasm"]) == 1
    _, err = capsys.readouterr()
    assert "stdout diag" in err
    assert "missing lib" in err
    assert "PLEASE FILE A BUG REPORT" not in err

    assert (
        Cli().run(
            [
                "install-qt-official",
                "--email",
                "user@example.com",
                "--pw",
                "secret",
                "--override",
                "install",
                "pkg",
            ]
        )
        == 1
    )
    _, err = capsys.readouterr()
    assert "PLEASE FILE A BUG REPORT" not in err
    assert "Qt installation completed successfully" not in err


def test_install_qt_official_early_error_with_missing_temp_dir(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("aqt.helper.get_default_local_temp_path", lambda: tmp_path / "nonexistent")
    assert Cli().run(["install-qt-official"]) == 1
    _, err = capsys.readouterr()
    assert "target, arch, and version are required" in err
    assert "PLEASE FILE A BUG REPORT" not in err
