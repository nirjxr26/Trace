"""Both installers must not report success for a host that failed verification.

Neither propagated `trace doctor`'s exit status: a failing doctor became a log line and the
installer finished with exit 0. Semantic codes 9, 10 and 12 exist precisely to distinguish
device-preflight outcomes, and both scripts flattened all of them — during the one
procedure most likely to run unattended on a fresh box.

These assert the scripts' own text, because executing an installer would download, install
and modify PATH. The PowerShell parser is available on this host, so install.ps1 is also
parsed for real.
"""

import re
from pathlib import Path

import pytest

PS1 = Path(__file__).resolve().parents[2] / "install.ps1"
SH = Path(__file__).resolve().parents[2] / "install.sh"


def test_the_powershell_installer_parses() -> None:
    import sys

    if sys.platform != "win32":
        pytest.skip("the PowerShell parser is not available here")
    pwsh = pytest.importorskip("subprocess")
    script = (
        "$errs=$null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{PS1}', [ref]$null, [ref]$errs) | Out-Null; "
        "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Output $_.Message }; exit 1 }; exit 0"
    )
    result = pwsh.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_a_failing_doctor_is_not_swallowed(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    marker = "doctor }" if "doctor }" in text else "doctor;"
    block = text[text.index(marker) : text.index(marker) + 900]
    assert "Database unreachable" not in block, (
        f"{name} reports an unreachable database it never diagnosed - doctor also fails on an "
        "unverifiable ledger, a writable source and unknown write protection"
    )
    assert "did not pass" in block, f"{name} must say the check did not pass, not guess at a cause"


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_a_failing_doctor_reaches_the_exit_status(script: Path, name: str) -> None:
    """The flag is set in the doctor block; something must consume it."""
    text = script.read_text(encoding="utf-8")
    assert "DoctorFailed" in text or "DOCTOR_FAILED" in text, f"{name} records no doctor failure"
    assert re.search(r'if .*(DoctorFailed|DOCTOR_FAILED).*?exit\s+["$]', text, re.S), (
        f"{name} records the failure but never exits non-zero for it"
    )


def test_the_powershell_failure_path_exits_with_the_child_code() -> None:
    text = PS1.read_text(encoding="utf-8")
    assert "$script:LastChildExit = $code" in text, "install.ps1 never records the failing child's code"
    assert re.search(r"function Stop-TraceInstall.*?exit \$code", text, re.S), (
        "Stop-TraceInstall still flattens every failure to exit 1"
    )


def test_the_shell_failure_path_exits_with_the_child_code() -> None:
    body = _shell_function_body("trace_fail")
    assert '"${2:-$?}"' in body, "trace_fail never captures the failing command's code"
    assert 'exit "$TRACE_FAIL_CODE"' in body, "trace_fail still flattens every failure to exit 1"


def test_the_powershell_installer_rejects_unknown_flags() -> None:
    """A typo'd flag was ignored, so `--purge-date` installed the default ref and
    `--uninstall --purge-data` silently dropped the data removal. install.sh exits 2."""
    text = PS1.read_text(encoding="utf-8")
    assert "UnknownFlags" in text, "unknown flags must be collected"
    assert re.search(r"UnknownFlags\.Count -gt 0.*?exit 2", text, re.S), "and must exit 2 like install.sh"
    assert "Unknown flag" in text, "and must say which flag was wrong"


def test_the_shell_installer_rejects_unknown_flags() -> None:
    """The behaviour install.ps1 now matches."""
    text = SH.read_text(encoding="utf-8")
    assert re.search(r"Unknown flag.*?exit 2", text, re.S), text[:0]


@pytest.mark.parametrize(
    ("script", "name", "flag"),
    [(PS1, "install.ps1", "DoctorFailed"), (SH, "install.sh", "DOCTOR_FAILED")],
    ids=["ps1", "sh"],
)
def test_a_doctor_failure_is_actually_recorded(script: Path, name: str, flag: str) -> None:
    """The flag must be set in the catch/else branch, not merely declared."""
    text = script.read_text(encoding="utf-8")
    marker = "doctor }" if "doctor }" in text else "doctor;"
    block = text[text.index(marker) : text.index(marker) + 900]
    value = r"\$?true" if flag.startswith("Doctor") else "1"
    assert re.search(rf"{flag}\s*=\s*{value}", block), f"{name} never sets {flag} when doctor fails"


def test_a_successful_doctor_still_reports_success() -> None:
    """The failure path must not have broken the working one."""
    ps_text = PS1.read_text(encoding="utf-8")
    assert "[OK] Database verified and up to date." in ps_text
    sh_text = SH.read_text(encoding="utf-8")
    assert "[OK] Database verified and up to date." in sh_text


def _shell_function_body(name: str) -> str:
    text = SH.read_text(encoding="utf-8")
    start = text.index(f"{name}() {{")
    return text[start : text.index("\n}", start)]


def test_the_shell_runner_keeps_the_command_it_was_given() -> None:
    body = _shell_function_body("trace_run")
    assert not re.search(r"^\s*shift\b", body, re.M), (
        "trace_run shifts its first argument away, so every call site runs '-m' or "
        "'curl' instead of the command and a fresh machine can never build its virtualenv"
    )


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_a_virtual_environment_without_pip_is_bootstrapped(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert "-m pip --version" in text, f"{name} never checks whether the new environment has pip"
    assert "-m ensurepip --upgrade" in text, (
        f"{name} never bootstraps pip; 'python -m venv' succeeds without it wherever "
        "python3-venv is absent, and every later pip call then dies on 'No module named pip'"
    )


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_a_failed_pip_self_upgrade_does_not_abort_the_install(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    upgrade = text.index("requirements-pip.txt")
    locked = text.index("-r requirements.txt")
    assert upgrade < locked, f"{name} installs locked dependencies before upgrading pip"
    assert "Could not upgrade pip" in text[upgrade:locked], (
        f"{name} kills the install when the pip self-upgrade cannot reach an index, even "
        "though the bundled pip installs the locked set"
    )


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_both_installers_announce_the_same_live_line(script: Path, name: str) -> None:
    assert "Installing Trace v" in script.read_text(encoding="utf-8"), f"{name} never shows the live install line"


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_only_the_editable_install_is_retried(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    hashed = text.index("--require-hashes")
    editable = text.index("-e .")
    assert hashed < editable, f"{name} installs the editable package before the locked set"
    assert text.find("of 3 failed") > editable, (
        f"{name} does not retry the editable install; Windows refuses to rewrite a running "
        "trace.exe and pip has already uninstalled the previous one by then, so the host is "
        "left with no package at all"
    )
    assert "of 3 failed" not in text[hashed:editable], f"{name} retries the hash-verified install"


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_neither_installer_still_carries_animation(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    for token in ("Start-Job", "SpinMessage", "DotFrames", "trace_spin", "trace_animate", "38;2;"):
        assert token not in text, f"{name} still carries animation machinery: {token}"


@pytest.mark.parametrize(
    ("script", "name", "printed"),
    [
        (PS1, "install.ps1", 'Write-Output ("Installing Trace v{0}"'),
        (SH, "install.sh", "printf 'Installing Trace v%s"),
    ],
    ids=["ps1", "sh"],
)
def test_the_installing_line_is_not_indented(script: Path, name: str, printed: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert printed in text, f"{name} must print the installing line with no leading indent"
    assert f'"  {printed}"' not in text, f"{name} indents the installing line inside the literal"
    assert f"'  {printed}" not in text, f"{name} indents the installing line inside the literal"
    assert any(line.startswith(printed) for line in text.splitlines()), (
        f"{name} indents the statement that prints the installing line"
    )


def test_the_pip_self_upgrade_is_hash_locked() -> None:
    lock = Path(__file__).resolve().parents[2] / "requirements-pip.txt"
    text = lock.read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"pip==26\.2\.1\s+\\\n\s+--hash=sha256:[0-9a-f]{64}", text), (
        f"the pip bootstrap pin must carry the wheel sha256, not just a version: {text!r}"
    )
    for script, name in ((PS1, "install.ps1"), (SH, "install.sh")):
        body = script.read_text(encoding="utf-8")
        assert re.search(r"--require-hashes[^\n]*requirements-pip\.txt", body), (
            f"{name} upgrades pip without --require-hashes against the locked file, so a "
            "typo'd or renamed pin downloads an unverified wheel"
        )


def test_the_shell_picker_forwards_only_the_flags_that_were_set() -> None:
    text = SH.read_text(encoding="utf-8")
    assert "${TRACE_REINSTALL:+" not in text, (
        "`${VAR:+...}` expands whenever the variable holds any value, so TRACE_REINSTALL='0' "
        "still appended --reinstall: every pick re-installed into a source the same run had "
        "just wiped"
    )
    assert "${VERBOSE:+" not in text, (
        "VERBOSE='0' still appended --verbose; a flag must be forwarded because it was set, "
        "not because the variable exists"
    )
    assert 'set -- --version "$TRACE_SEL"' in text
    assert 'set -- "$@" --reinstall' in text
    assert 'set -- "$@" --verbose' in text
    assert 'sh "$0" "$@"' in text


def test_the_shell_installer_never_streams_an_archive_into_tar() -> None:
    text = SH.read_text(encoding="utf-8")
    assert not re.search(r"curl[^\n|]*\|[^\n|]*tar", text), (
        "curl | tar extracts whatever the stream happened to contain: a truncation or a "
        "swapped artifact installs with nothing to compare against"
    )
    download = text.index('-o "$ARCHIVE_FILE"')
    verify = text.index('trace_sha256_file "$ARCHIVE_FILE"')
    extract = text.index('tar -xz --strip-components=1 -C "$WORK_ROOT" -f "$ARCHIVE_FILE"')
    assert download < verify < extract, "the archive must be downloaded to a file, verified, and only then extracted"


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_a_pinned_release_forces_the_verified_path(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert re.search(r"command -v git[^\n]*TRACE_RELEASE_SHA256", text) or re.search(
        r"\$GitCmd\s+-and\s+-not\s+\$env:TRACE_RELEASE_SHA256", text
    ), (
        f"{name} still takes the blind git-clone path when the operator pinned a digest, "
        "so the pin is silently ignored and the installed tree is unverified"
    )


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_a_missing_cosign_aborts_instead_of_skipping_the_signature(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert re.search(r"cosign missing[^\n]*Aborting", text), (
        f"{name} skips signature verification when cosign is absent; a bundle that is set "
        "but unverifiable must stop the install, not downgrade it"
    )


def test_the_powershell_installer_checks_the_cosign_result() -> None:
    text = PS1.read_text(encoding="utf-8")
    assert re.search(r"Invoke-LoggedCommand[^\n]*cosign verify-blob", text), (
        "a bare `& cosign verify-blob` never looks at the exit code, so a failed signature "
        "check prints an error and the install continues"
    )


@pytest.mark.parametrize(
    ("script", "name", "swap", "smoke", "carry", "restore"),
    [
        (
            PS1,
            "install.ps1",
            "Move-Item -Path $RepoRoot -Destination $FinalRoot",
            "& $exe --version",
            'Copy-Item $OldEnv (Join-Path $RepoRoot ".env")',
            "Move-Item -Path $OldRoot -Destination $FinalRoot",
        ),
        (
            SH,
            "install.sh",
            'mv "$WORK_ROOT" "$REPO_ROOT"',
            'trace_run "$TRACE_BIN" --version',
            'cp "$REPO_ROOT/.env" "$WORK_ROOT/.env"',
            'mv "${REPO_ROOT}.old" "$REPO_ROOT"',
        ),
    ],
    ids=["ps1", "sh"],
)
def test_a_replacement_install_is_staged_and_swapped_only_after_it_runs(
    script: Path, name: str, swap: str, smoke: str, carry: str, restore: str
) -> None:
    text = script.read_text(encoding="utf-8")
    staged = text.index(".staging")
    smoke_at = text.index(smoke, staged)
    swap_at = text.index(swap, staged)
    assert smoke_at < swap_at, (
        f"{name} swaps the new tree in before proving it runs; a broken release must not destroy the working install"
    )
    assert carry in text, f"{name} carries nothing across the swap: {carry}"
    assert text.index(carry) < swap_at, (
        f"{name} replaces the live tree without carrying .env (database credentials and the "
        "signing secret) across the swap"
    )
    assert restore in text[swap_at:], f"{name} has no way back if the swap itself fails halfway"


def test_the_shell_installer_derives_trust_key_ids_from_decoded_bytes() -> None:
    text = SH.read_text(encoding="utf-8")
    assert "bytes.fromhex" in text, "the shell installer hashes the ASCII hex string, not the 32 key bytes"
    assert "hashlib.sha256(bytes.fromhex(sys.stdin.read().strip()))" in text
    assert not re.search(r"_derived=.*sha256sum", text), "the derived id still comes from the hex text"


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_unverified_source_requires_an_explicit_opt_in(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert "--allow-unverified" in text, f"{name} offers no opt-in flag"
    assert "TRACE_ALLOW_UNVERIFIED" in text, f"{name} offers no opt-in env var"
    assert "Refusing unverified source" in text, f"{name} still installs mutable main by default"
    assert "TRACE_RELEASE_SHA256" in text, f"{name} does not offer the digest pin"
    assert "TRACE_COSIGN_BUNDLE_URL" in text, f"{name} does not offer the signature pin"


@pytest.mark.parametrize(
    ("script", "name", "gate"),
    [(PS1, "install.ps1", "Type PURGE"), (SH, "install.sh", "TRACE_CONFIRM_PURGE=1")],
    ids=["ps1", "sh"],
)
def test_non_interactive_purge_cannot_proceed_implicitly(script: Path, name: str, gate: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert gate in text, f"{name} purges data in a non-interactive run without an explicit confirmation"


def test_the_powershell_installer_uses_unique_temporary_paths() -> None:
    text = PS1.read_text(encoding="utf-8")
    for predictable in ("trace-main.zip", "trace-temp", "trace-trusted-keys.bundle"):
        assert predictable not in text, f"still uses predictable temp path {predictable}"
    assert text.count('[Guid]::NewGuid().ToString("N")') >= 5
    assert "Remove-TraceTempArtifacts" in text
    assert "expected one extracted directory" in text, "a multi-root archive silently picks a random folder"


def test_downloads_use_https_only_with_timeouts() -> None:
    sh_text = SH.read_text(encoding="utf-8")
    assert sh_text.count('--proto-redir "$CURL_PROTO"') >= 5
    assert "--connect-timeout 10 --max-time 60" in sh_text
    assert sh_text.count("$CURL_TIMEOUT") >= 6
    ps_text = PS1.read_text(encoding="utf-8")
    assert "-TimeoutSec 60" in ps_text
    assert "$request.Timeout = 60000" in ps_text
    assert "$request.AllowAutoRedirect = $false" in ps_text
    assert "Refusing a non-HTTPS download URL" in ps_text
    assert "DefaultWebProxy" in ps_text, "proxy environment variables are ignored"


@pytest.mark.parametrize(
    ("script", "name"),
    [(PS1, "install.ps1"), (SH, "install.sh")],
    ids=["ps1", "sh"],
)
def test_the_cosign_bundle_url_must_be_https(script: Path, name: str) -> None:
    text = script.read_text(encoding="utf-8")
    assert "TRACE_COSIGN_BUNDLE_URL must use https://" in text, (
        f"{name} downloads the signature bundle from an arbitrary scheme"
    )


def test_refs_are_validated_and_encoded_before_they_reach_a_url() -> None:
    sh_text = SH.read_text(encoding="utf-8")
    assert "*'..'*" in sh_text
    assert "'-'*" in sh_text
    assert "trace_encode_ref" in sh_text
    assert "$2 == ref" in sh_text, "the tag match is still unanchored"
    assert "*[!0-9]*" in sh_text, "the release picker accepts non-numeric input"
    ps_text = PS1.read_text(encoding="utf-8")
    assert '.Contains("..")' in ps_text
    assert '.StartsWith("-")' in ps_text
    assert "EscapeDataString" in ps_text
    assert '"refs/tags/$Tag"' in ps_text
    assert "[int]::TryParse" in ps_text


def test_the_shell_installer_never_puts_the_token_on_the_command_line() -> None:
    text = SH.read_text(encoding="utf-8")
    assert '-K "$AUTH_CONFIG"' in text, "the bearer token is passed as a curl argument"
    assert 'chmod 600 "$AUTH_CONFIG"' in text
    assert '-H "$AUTH_HEADER"' not in text


def test_the_powershell_installer_never_puts_the_token_on_the_command_line() -> None:
    text = PS1.read_text(encoding="utf-8")
    assert "$env:TRACE_GIT_TOKEN = $Token" in text
    assert "$request.Headers[$key] = $Headers[$key]" in text
    assert "git clone --depth 1 --branch $TraceRef https://github.com/nirjxr26/Trace.git $RepoRoot" in text


def test_the_shell_installer_exits_with_signal_codes() -> None:
    text = SH.read_text(encoding="utf-8")
    assert "trap 'exit 130' INT" in text
    assert "trap 'exit 143' TERM" in text
    assert "trap 'true' EXIT" not in text


def test_installer_logs_and_env_files_are_private() -> None:
    sh_text = SH.read_text(encoding="utf-8")
    assert "umask 077" in sh_text
    assert 'chmod 600 "$TRACE_INSTALL_LOG"' in sh_text
    assert 'chmod 600 "$SCRIPT_DIR/.env"' in sh_text
    ps_text = PS1.read_text(encoding="utf-8")
    assert "Protect-TraceFile $InstallLog" in ps_text
    assert "Protect-TraceFile $EnvFile" in ps_text
    assert "SetAccessRuleProtection" in ps_text


def test_shell_uninstall_never_swallows_a_deletion_failure() -> None:
    body = _shell_function_body("trace_do_uninstall")
    assert "|| true" not in body
    assert body.count('|| trace_fail "$PHASE_UNINSTALL"') >= 5


def test_shell_rollback_restore_failure_is_reported() -> None:
    text = SH.read_text(encoding="utf-8")
    assert 'mv "${REPO_ROOT}.old" "$REPO_ROOT" 2>>"$TRACE_INSTALL_LOG" || trace_fail "$PHASE_SOURCE"' in text


def test_powershell_uninstall_and_rollback_failures_are_reported() -> None:
    text = PS1.read_text(encoding="utf-8")
    assert "Remove-TracePath -Path $shim" in text
    assert "Remove-TracePath -Path $appDir -Recurse" in text
    assert "Remove-Item -Recurse -Force $appDir -ErrorAction SilentlyContinue" not in text
    restore = text[text.index('$OldRoot = "$FinalRoot.old"') :]
    assert "Move-Item -Path $OldRoot -Destination $FinalRoot -ErrorAction Stop" in restore
    assert 'catch { Stop-TraceInstall "source" }' in restore


def test_the_shell_installer_has_a_hash_tool_fallback_and_case_insensitive_compare() -> None:
    text = SH.read_text(encoding="utf-8")
    assert "shasum -a 256" in text
    assert "hashlib.sha256(open(sys.argv[1]" in text
    assert "tr '[:upper:]' '[:lower:]'" in text


def test_the_shell_version_check_fails_when_git_and_curl_are_absent() -> None:
    body = _shell_function_body("trace_check_version")
    assert "Cannot verify tag" in body
    assert "exit 1" in body.split("curl >/dev/null")[-1]


def test_the_shell_installer_cleans_temporary_artifacts_on_any_exit() -> None:
    text = SH.read_text(encoding="utf-8")
    assert "trap 'trace_cleanup_temps' EXIT" in text
    body = _shell_function_body("trace_cleanup_temps")
    for token in ("ARCHIVE_FILE", "AUTH_CONFIG", "ASKPASS_FILE", "BUNDLE_FILE", "TRACE_TMP"):
        assert token in body


def test_the_release_publishes_the_source_archive_digest_used_by_the_readme() -> None:
    root = PS1.parent
    readme = (root / "README.md").read_text(encoding="utf-8")
    release = (root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "SOURCE-SHA256SUMS" in readme
    assert "TRACE_RELEASE_SHA256" in readme
    assert "SOURCE-SHA256SUMS" in release
    assert "archive/refs/tags/${GITHUB_REF_NAME}.tar.gz" in release
