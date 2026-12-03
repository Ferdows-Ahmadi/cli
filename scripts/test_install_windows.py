"""Offline integration and mocked-transport tests for the Windows installer."""

import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "install.ps1"
ARCHIVE = "proofline-x86_64-pc-windows-msvc.tar.gz"
POWERSHELL = (
    os.environ.get("PROOFLINE_POWERSHELL")
    or shutil.which("powershell.exe")
    or shutil.which("pwsh")
)


@unittest.skipUnless(POWERSHELL and shutil.which("tar"), "PowerShell and tar are required")
class WindowsInstaller(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="proofline installer ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = self.root / "release files"
        self.release.mkdir()
        self.temp = self.root / "temporary staging"
        self.temp.mkdir()
        self.install = self.root / "installed tools"
        self.executable = self.install / "proofline.exe"
        self.test_driver = self.root / "fixture driver.ps1"
        self.test_driver.write_text(
            r"""[CmdletBinding()]
param([string] $Version, [string] $InstallDir, [string] $ReleaseDirectory)
. $env:PROOFLINE_INSTALLER_TEST_SOURCE
if ($env:FIXTURE_LOG) {
    $fixtureRealToolLookup = ${function:Get-ProoflineTool}
    function Get-ProoflineTool([string] $Name) {
        if ($Name -in @('curl', 'curl.exe')) { return 'fixture-curl' }
        & $fixtureRealToolLookup $Name
    }
    function Invoke-ProoflineCurl([string] $Curl, [string[]] $Arguments) {
        if ($Arguments[0] -cne '--disable' -or
            $Arguments[([array]::IndexOf($Arguments, '--proto') + 1)] -cne '=https' -or
            $Arguments[([array]::IndexOf($Arguments, '--proto-redir') + 1)] -cne '=https' -or
            $Arguments[([array]::IndexOf($Arguments, '--tlsv1.2'))] -cne '--tlsv1.2') {
            throw 'Missing transport restrictions.'
        }
        $out = $Arguments[([array]::IndexOf($Arguments, '--output') + 1)]
        $url = $Arguments[-1]
        Add-Content -LiteralPath $env:FIXTURE_LOG -Value $url -Encoding Ascii
        if ($url -eq 'https://api.github.com/repos/prooflinedev/cli/releases/latest') {
            [IO.File]::WriteAllText($out, $env:FIXTURE_METADATA)
        } else {
            $asset = $url -split '/'
            if ($env:FIXTURE_FAIL -and ($asset[-1] -ne 'SHA256SUMS')) {
                [IO.File]::WriteAllText($out, 'partial download')
                return [int] $env:FIXTURE_FAIL
            }
            $source = Join-Path (Join-Path $env:FIXTURE_RELEASE $asset[-2]) $asset[-1]
            if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { return 22 }
            Copy-Item -LiteralPath $source -Destination $out
        }
        return 0
    }
}
Install-Proofline @PSBoundParameters
""",
            encoding="utf-8",
        )

    def fixture(self, contents, *, name="proofline.exe", checksum="valid", release=None):
        release = release or self.release
        archive = release / ARCHIVE
        with tarfile.open(archive, "w:gz") as tar:
            entry = tarfile.TarInfo(name)
            entry.size = len(contents)
            tar.addfile(entry, io.BytesIO(contents))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        line = f"{digest}  {ARCHIVE}\n"
        cases = {
            "valid": f"{'0' * 64}  proofline-other.tar.gz\n{line}",
            "binary": f"{digest.upper()} *{ARCHIVE}\n",
            "mismatch": f"{'0' * 64}  {ARCHIVE}\n",
            "missing": f"{digest}  {ARCHIVE}.backup\n",
            "duplicate": line * 2,
        }
        (release / "SHA256SUMS").write_text(cases[checksum], encoding="ascii")

    def run_installer(
        self, *options, local=True, extra_environment=None, install_dir=None, public_entry=False
    ):
        destination = install_dir or self.install
        use_mock = extra_environment and extra_environment.get("FIXTURE_LOG")
        entry = SCRIPT if public_entry or (os.name == "nt" and not use_mock) else self.test_driver
        result = subprocess.run(
            [
                POWERSHELL,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(entry),
                "-InstallDir",
                str(destination),
                *(["-ReleaseDirectory", str(self.release)] if local else []),
                *options,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env={
                **os.environ,
                "TEMP": str(self.temp),
                "TMP": str(self.temp),
                "TMPDIR": str(self.temp),
                "PROOFLINE_INSTALLER_TEST_SOURCE": str(SCRIPT),
                **(extra_environment or {}),
            },
        )
        self.assertEqual(list(self.temp.iterdir()), [], result.stderr)
        if destination.is_dir():
            self.assertEqual(set(destination.iterdir()), {destination / "proofline.exe"}, result.stderr)
        return result

    @unittest.skipIf(os.name == "nt", "Requires a non-Windows host")
    def test_public_installer_rejects_non_windows(self):
        self.fixture(b"valid release fixture")
        result = self.run_installer(
            public_entry=True,
            extra_environment={"OS": "Windows_NT", "PROCESSOR_ARCHITECTURE": "AMD64"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("This installer supports Windows x64 only.", result.stderr)
        self.assertFalse(self.install.exists())

    def test_install_and_upgrade_in_path_with_spaces(self):
        for content, checksum in [(b"fixture version 1", "valid"), (b"fixture version 2", "binary")]:
            self.fixture(content, checksum=checksum)
            result = self.run_installer()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.executable.read_bytes(), content)
            self.assertIn("PATH was not changed", result.stdout)

    def test_rejects_bad_checksums_without_replacing(self):
        self.install.mkdir()
        self.executable.write_bytes(b"old executable")
        for checksum in ("mismatch", "missing", "duplicate"):
            with self.subTest(checksum=checksum):
                self.fixture(b"bad update", checksum=checksum)
                result = self.run_installer()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("SHA256SUMS", result.stderr)
                self.assertEqual(self.executable.read_bytes(), b"old executable")

    def test_rejects_wrong_archive_without_creating_install_directory(self):
        self.fixture(b"not proofline", name="subdirectory/proofline.exe")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must contain only the root-level", result.stderr)
        self.assertFalse(self.install.exists())

    def test_extraction_limit_accepts_boundary_and_preserves_install_on_overflow(self):
        limit = 64 * 1024 * 1024
        self.fixture(b"a" * limit)
        boundary = self.run_installer()
        self.assertEqual(boundary.returncode, 0, boundary.stderr)
        self.assertEqual(self.executable.stat().st_size, limit)
        before = hashlib.sha256(self.executable.read_bytes()).hexdigest()

        self.fixture(b"b" * (limit + 1))
        oversized = self.run_installer()
        self.assertNotEqual(oversized.returncode, 0)
        self.assertIn("64 MiB extraction limit", oversized.stderr)
        self.assertEqual(self.executable.stat().st_size, limit)
        self.assertEqual(hashlib.sha256(self.executable.read_bytes()).hexdigest(), before)

    def test_rejects_empty_executable(self):
        self.fixture(b"")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nonempty regular proofline.exe", result.stderr)
        self.assertFalse(self.install.exists())

    def test_local_install_and_explicit_version_are_incompatible(self):
        self.fixture(b"fixture")
        result = self.run_installer("-Version", "0.3.9")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not both", result.stderr)
        self.assertFalse(self.install.exists())

    @unittest.skipUnless(os.name == "nt", "Windows file-sharing semantics")
    def test_locked_executable_is_preserved_on_windows(self):
        self.install.mkdir()
        self.executable.write_bytes(b"old executable")
        self.fixture(b"new executable")
        # The handle denies delete sharing on Windows, like a running executable.
        with self.executable.open("rb") as locked:
            result = self.run_installer()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Close running Proofline", result.stderr)
            self.assertEqual(locked.read(), b"old executable")
        self.assertEqual(self.executable.read_bytes(), b"old executable")

    def mock_environment(self, **overrides):
        return {
            "FIXTURE_LOG": str(self.root / "requests.txt"),
            "FIXTURE_RELEASE": str(self.release),
            "FIXTURE_METADATA": json.dumps({"tag_name": "v1.2.3"}),
            **overrides,
        }

    def mock_release(self, tag):
        directory = self.release / tag
        directory.mkdir()
        self.fixture(tag.encode(), release=directory)
        return directory

    def test_latest_and_pinned_use_one_official_release(self):
        env = self.mock_environment()
        for args, tag in [((), "v1.2.3"), (("-Version", "2.3.4"), "v2.3.4")]:
            with self.subTest(tag=tag):
                self.mock_release(tag)
                log = Path(env["FIXTURE_LOG"])
                log.write_text("", encoding="ascii")
                destination = self.root / tag
                result = self.run_installer(*args, local=False, extra_environment=env,
                                            install_dir=destination)
                self.assertEqual(result.returncode, 0, result.stderr)
                base = f"https://github.com/prooflinedev/cli/releases/download/{tag}"
                requests = [f"{base}/SHA256SUMS", f"{base}/{ARCHIVE}"]
                if not args:
                    requests.insert(0, "https://api.github.com/repos/prooflinedev/cli/releases/latest")
                self.assertEqual(log.read_text().splitlines(), requests)
                self.assertEqual((destination / "proofline.exe").read_bytes(), tag.encode())

    def test_invalid_latest_metadata_is_rejected(self):
        for metadata in ('{', '{}', '[]', '[{"tag_name":"v1.2.3"}]', '{"tag_name":123}', '{"tag_name":"v1.2.3-rc1"}'):
            with self.subTest(metadata=metadata):
                result = self.run_installer(local=False, extra_environment=self.mock_environment(
                    FIXTURE_METADATA=metadata))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("release metadata", result.stderr)
                self.assertFalse(self.install.exists())

    def test_unavailable_release_asset_does_not_change_existing_installation(self):
        release = self.mock_release("v1.2.3")
        (release / ARCHIVE).unlink()
        self.install.mkdir()
        self.executable.write_bytes(b"old executable")
        result = self.run_installer(local=False, extra_environment=self.mock_environment())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Release file unavailable", result.stderr)
        self.assertEqual(self.executable.read_bytes(), b"old executable")

    def test_network_and_partial_download_failures_preserve_installation(self):
        self.mock_release("v1.2.3")
        self.install.mkdir()
        self.executable.write_bytes(b"old executable")
        for exit_code in ("6", "18", "28"):
            with self.subTest(exit_code=exit_code):
                result = self.run_installer(local=False, extra_environment=self.mock_environment(
                    FIXTURE_FAIL=exit_code))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"curl exit {exit_code}", result.stderr)
                self.assertEqual(self.executable.read_bytes(), b"old executable")

    def test_corrupt_archive_with_correct_hash_is_rejected(self):
        damaged = b"not a tar or gzip file"
        (self.release / ARCHIVE).write_bytes(damaged)
        digest = hashlib.sha256(damaged).hexdigest()
        (self.release / "SHA256SUMS").write_text(f"{digest}  {ARCHIVE}\n", encoding="ascii")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must contain only the root-level", result.stderr)
        self.assertFalse(self.install.exists())

    def test_missing_offline_assets_are_reported(self):
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Offline release file is missing", result.stderr)
        self.assertFalse(self.install.exists())

    def test_missing_dependency_error(self):
        command = (". $env:PROOFLINE_INSTALLER_TEST_SOURCE; "
                   "Get-ProoflineTool 'proofline-test-nonexistent-curl.exe'")
        result = self.run_console(command)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot find", result.stderr)
        self.assertIn("on PATH", result.stderr)

    def test_invalid_default_destination_is_rejected(self):
        command = ("$ErrorActionPreference = 'Stop'; "
                   ". $env:PROOFLINE_INSTALLER_TEST_SOURCE; "
                   "Install-Proofline -ReleaseDirectory $env:FIXTURE_DIR")
        for path in ("", "relative-folder", "C:drive-relative"):
            with self.subTest(path=path):
                result = self.run_console(command, {"LOCALAPPDATA": path,
                                                   "FIXTURE_DIR": str(self.release)})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("LOCALAPPDATA must be an absolute Windows directory", result.stderr)

    def test_destination_cannot_be_created_under_a_file(self):
        self.fixture(b"valid")
        parent = self.root / "not a folder"
        parent.write_text("keep me")
        result = self.run_installer(install_dir=parent / "child")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot create installation folder", result.stderr)
        self.assertEqual(parent.read_text(), "keep me")

    @unittest.skipUnless(os.name == "nt" and os.environ.get("PROOFLINE_TEST_USER_PATH") == "1",
                         "Windows ACL integration requires an explicitly disposable Windows user")
    def test_windows_acl_denial_preserves_existing_file(self):
        self.install.mkdir()
        self.executable.write_bytes(b"old executable")
        self.fixture(b"verified replacement")
        who = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True)
        sid = "*" + re.search(r"S-1-(?:[0-9]+-)*[0-9]+", who).group()
        subprocess.run(["icacls", str(self.install), "/deny", f"{sid}:(WD,AD)"], check=True)
        try:
            result = self.run_installer()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("check folder permissions", result.stderr)
            self.assertEqual(self.executable.read_bytes(), b"old executable")
        finally:
            subprocess.run(["icacls", str(self.install), "/remove:d", sid], check=True)

    def test_identical_reinstall_does_not_replace_executable(self):
        self.fixture(b"same executable")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.executable.stat().st_mtime_ns
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already installed", result.stdout)
        self.assertEqual(before, self.executable.stat().st_mtime_ns)

    def run_console(self, command, environment=None):
        return subprocess.run(
            [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "PROOFLINE_INSTALLER_TEST_SOURCE": str(SCRIPT),
                 **(environment or {})},
        )

    def test_path_normalization_preserves_original_and_avoids_duplicates(self):
        result = self.run_console(
            r"""$ErrorActionPreference = 'Stop'
. $env:PROOFLINE_INSTALLER_TEST_SOURCE
$env:PROOFLINE_EXAMPLE = 'C:\Outer Folder'
$original = '"%PROOFLINE_EXAMPLE%\bin\";C:\Something'
$same = Get-ProoflinePathValue $original 'c:\outer folder\BIN' -ExpandEntries
if ($same -cne $original) { throw "PATH changed: $same" }
$literal = Get-ProoflinePathValue $original 'c:\outer folder\BIN'
if ($literal -cne "$original;c:\outer folder\BIN") { throw "Unexpected expansion: $literal" }
$next = Get-ProoflinePathValue $original 'D:\Another'
if ($next -cne "$original;D:\Another") { throw "Wrong append: $next" }
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == "nt" and os.environ.get("PROOFLINE_TEST_USER_PATH") == "1",
                         "User registry integration requires an explicitly disposable Windows user")
    def test_user_path_updates_registry_once(self):
        # CI Windows user is disposable. Restore the exact original value and type.
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            try:
                original = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                original = None
            try:
                initial = r"%SystemRoot%\fixture"
                winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, initial)
                self.fixture(b"fixture")
                for _ in range(2):
                    result = self.run_installer("-AddToPath")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("User PATH is configured", result.stdout)
                    self.assertEqual(winreg.QueryValueEx(key, "Path"),
                                     (f"{initial};{self.install}", winreg.REG_EXPAND_SZ))
                literal = r"%PROOFLINE_TEST_DIR%"
                for registry_kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    with self.subTest(registry_kind=registry_kind):
                        winreg.SetValueEx(key, "Path", 0, registry_kind, literal)
                        result = self.run_installer(
                            "-AddToPath", extra_environment={"PROOFLINE_TEST_DIR": str(self.install)}
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        wanted = literal if registry_kind == winreg.REG_EXPAND_SZ else f"{literal};{self.install}"
                        self.assertEqual(winreg.QueryValueEx(key, "Path"), (wanted, registry_kind))
            finally:
                if original is None:
                    winreg.DeleteValue(key, "Path")
                else:
                    text, kind = original
                    winreg.SetValueEx(key, "Path", 0, kind, text)

    @unittest.skipUnless(os.name == "nt", "Windows installer publication mutex")
    def test_concurrent_installations_publish_a_complete_file(self):
        self.fixture(b"complete executable")
        args = [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
                "-InstallDir", str(self.install), "-ReleaseDirectory", str(self.release)]
        env = {**os.environ, "TEMP": str(self.temp), "TMP": str(self.temp),
               "TMPDIR": str(self.temp), "PROOFLINE_INSTALLER_TEST_SOURCE": str(SCRIPT)}
        with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as a:
            with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as b:
                try:
                    for process in (a, b):
                        _, stderr = process.communicate(timeout=40)
                        self.assertEqual(process.returncode, 0, stderr)
                finally:
                    for process in (a, b):
                        if process.poll() is None:
                            process.kill()
        self.assertEqual(self.executable.read_bytes(), b"complete executable")
        self.assertEqual(list(self.install.iterdir()), [self.executable])
        self.assertEqual(list(self.temp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
