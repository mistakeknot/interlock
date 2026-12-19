"""Tests for bin/launch-mcp.sh stale-binary mtime rebuild, locking, and error handling."""

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LAUNCHER = REPO / "bin" / "launch-mcp.sh"

STALE_MTIME = 1772150400  # 2026-02-27T00:00:00Z
MID_MTIME = 1780000000    # 2026-05-28T00:00:00Z
FRESH_MTIME = 1788739200  # 2026-09-07T00:00:00Z


def _make_mini_project(
    tmp_path: Path, *, message: str = "interlock-mcp fresh"
) -> tuple[Path, Path, Path]:
    """Create a self-contained Go project copy with the real launch-mcp.sh."""
    proj = tmp_path / "interlock-mini"
    (proj / "bin").mkdir(parents=True)
    (proj / "cmd" / "interlock-mcp").mkdir(parents=True)
    (proj / "internal").mkdir(parents=True)

    launcher = proj / "bin" / "launch-mcp.sh"
    shutil.copy2(LAUNCHER, launcher)
    launcher.chmod(0o755)

    (proj / "go.mod").write_text("module example.com/interlock-mini\n\ngo 1.22\n")
    (proj / "cmd" / "interlock-mcp" / "main.go").write_text(
        f'package main\n\nimport "fmt"\n\nfunc main() {{ fmt.Println("{message}") }}\n'
    )

    binary = proj / "bin" / "interlock-mcp"
    binary.write_text("#!/usr/bin/env bash\necho 'interlock-mcp stale'\n")
    binary.chmod(0o755)

    os.utime(proj / "go.mod", (STALE_MTIME, STALE_MTIME))
    os.utime(proj / "cmd" / "interlock-mcp" / "main.go", (FRESH_MTIME, FRESH_MTIME))
    os.utime(binary, (STALE_MTIME, STALE_MTIME))
    return proj, launcher, binary


def _path_without(tool: str, base_path: str | None = None) -> str:
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    return ":".join(d for d in raw.split(":") if d and not (Path(d) / tool).exists())


def _path_without_go() -> str:
    return _path_without("go")


def _make_path_without_tool(tmp_path: Path, tool: str) -> str:
    """Build a PATH containing all tools from current PATH except `tool`."""
    shim_dir = tmp_path / f"no-{tool}-path"
    shim_dir.mkdir(exist_ok=True)
    seen: set[str] = set()
    kept_dirs: list[str] = []
    for raw_dir in os.environ.get("PATH", "").split(":"):
        if not raw_dir:
            continue
        p = Path(raw_dir)
        if not p.is_dir():
            continue
        if not (p / tool).exists():
            kept_dirs.append(raw_dir)
            continue
        # Directory contains `tool`; symlink every other executable into shim_dir.
        for entry in p.iterdir():
            if entry.name == tool or entry.name in seen:
                continue
            target = shim_dir / entry.name
            try:
                target.symlink_to(entry)
                seen.add(entry.name)
            except OSError:
                pass
    kept_dirs.append(str(shim_dir))
    return ":".join(kept_dirs)


def _wait_for_path(path: Path, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {path}")


def _write_pause_link_toolexec(path: Path) -> None:
    """Create a Go -toolexec hook that pauses once when the linker runs."""
    path.write_text(
        "#!/usr/bin/env bash\n"
        'tool="$1"\n'
        'if [[ "$(basename "$tool")" == "link" ]] && [[ -n "${PAUSE_DIR:-}" ]] && mkdir "${PAUSE_DIR}/paused" 2>/dev/null; then\n'
        '    for _ in $(seq 1 1000); do\n'
        '        [[ -f "${PAUSE_DIR}/release" ]] && break\n'
        '        sleep 0.02\n'
        '    done\n'
        'fi\n'
        'exec "$@"\n'
    )
    path.chmod(0o755)


def _write_blocking_go_wrapper(wrapper_dir: Path, real_go: str) -> Path:
    """Create a `go` wrapper that runs real `go build`, signals ready, then waits for SIGTERM."""
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    go_wrapper = wrapper_dir / "go"
    go_wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'"{real_go}" "$@"\n'
        'if [[ "${1:-}" == "build" ]] && [[ -n "${READY_FILE:-}" ]]; then\n'
        '    : > "$READY_FILE"\n'
        '    exec sleep 30\n'
        "fi\n"
    )
    go_wrapper.chmod(0o755)
    return go_wrapper


def test_launcher_syntax_and_executable():
    assert LAUNCHER.is_file()
    assert os.access(LAUNCHER, os.X_OK)
    proc = subprocess.run(["bash", "-n", str(LAUNCHER)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
def test_stale_binary_rebuilds_and_keeps_stdout_clean(tmp_path: Path):
    proj, launcher, binary = _make_mini_project(tmp_path)
    env = dict(os.environ, HOME=str(tmp_path / "empty-home"))

    # First run: stale binary -> rebuilds atomically, stderr warns, stdout stays clean.
    proc = subprocess.run(
        [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "interlock-mcp fresh"
    assert "rebuilding" in proc.stderr

    # Second run: binary is now fresh -> no rebuild, silent stderr.
    mtime_after_build = binary.stat().st_mtime_ns
    proc2 = subprocess.run(
        [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc2.returncode == 0, proc2.stderr
    assert proc2.stdout.strip() == "interlock-mcp fresh"
    assert proc2.stderr == ""
    assert binary.stat().st_mtime_ns == mtime_after_build


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
def test_newer_go_mod_triggers_rebuild(tmp_path: Path):
    proj, launcher, binary = _make_mini_project(tmp_path)
    os.utime(proj / "cmd" / "interlock-mcp" / "main.go", (STALE_MTIME, STALE_MTIME))
    os.utime(proj / "go.mod", (FRESH_MTIME, FRESH_MTIME))
    env = dict(os.environ, HOME=str(tmp_path / "empty-home"))

    proc = subprocess.run(
        [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "interlock-mcp fresh"
    assert "go.mod" in proc.stderr and "rebuilding" in proc.stderr


def test_stale_binary_without_go_warns_and_runs(tmp_path: Path):
    proj, launcher, _binary = _make_mini_project(tmp_path)
    env = {
        "PATH": _make_path_without_tool(tmp_path, "go"),
        "HOME": str(tmp_path / "empty-home"),
    }

    proc = subprocess.run(
        [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "interlock-mcp stale"
    assert "go is unavailable" in proc.stderr


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
@pytest.mark.parametrize("use_mkdir_fallback", [False, True], ids=["flock", "mkdir-fallback"])
def test_overlapping_build_with_source_change_never_publishes_stale_binary(
    tmp_path: Path, use_mkdir_fallback: bool
):
    """F1 regression: pausing build 1 at link, updating source, and launching build 2
    must never leave build 1's stale binary published with a newer mtime than source."""
    proj, launcher, _binary = _make_mini_project(tmp_path, message="interlock-mcp old")
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    pause_link = tmp_path / "pause-link.sh"
    _write_pause_link_toolexec(pause_link)

    base_env = dict(os.environ, HOME=str(tmp_path / "empty-home"))
    if use_mkdir_fallback:
        base_env["PATH"] = _make_path_without_tool(tmp_path, "flock")

    env1 = dict(
        base_env,
        GOFLAGS=f"-toolexec={pause_link}",
        PAUSE_DIR=str(sync_dir),
    )

    proc1 = subprocess.Popen(
        [str(launcher)],
        cwd=proj,
        env=env1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc2 = None
    try:
        # Wait until build 1 has compiled "old" and paused at linking.
        _wait_for_path(sync_dir / "paused", timeout=30.0)

        # Modify source while build 1 is paused at linking.
        (proj / "cmd" / "interlock-mcp" / "main.go").write_text(
            'package main\n\nimport "fmt"\n\nfunc main() { fmt.Println("interlock-mcp new") }\n'
        )

        # Start overlapping launch 2.
        proc2 = subprocess.Popen(
            [str(launcher)],
            cwd=proj,
            env=base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Give proc2 time to either run unserialized (reproducing the R1 race) or
        # block on the build lock (R2 serialized behavior).
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and proc2.poll() is None:
            time.sleep(0.05)

        # Release build 1's linker.
        (sync_dir / "release").write_text("go\n")

        out1, err1 = proc1.communicate(timeout=60)
        out2, err2 = proc2.communicate(timeout=60)
    finally:
        (sync_dir / "release").write_text("go\n")
        for p in (proc1, proc2):
            if p is not None and p.poll() is None:
                p.kill()
                p.wait(timeout=10)

    assert proc1.returncode == 0, err1
    assert proc2.returncode == 0, err2

    # Subsequent run must execute "new" with zero rebuilds and pure stdout
    # (on R1, proc1 overwrote binary with stale "old" whose mtime > main.go).
    proc3 = subprocess.run(
        [str(launcher)], cwd=proj, env=base_env, capture_output=True, text=True, timeout=60
    )
    assert proc3.returncode == 0, proc3.stderr
    assert proc3.stdout.strip() == "interlock-mcp new", (
        f"published binary was clobbered with stale build: {proc3.stdout!r} (proc1={out1!r}, proc2={out2!r})"
    )
    assert proc3.stderr == ""

    assert out1.strip() == "interlock-mcp new", f"proc1 ran stale binary: {out1!r} / {err1!r}"
    assert out2.strip() == "interlock-mcp new", f"proc2 ran stale binary: {out2!r} / {err2!r}"
    # Waiter must skip redundant rebuild once build 1 publishes the fresh binary.
    assert err2 == "", f"expected waiter to skip redundant rebuild, got stderr: {err2!r}"

    # No leftover lock or temp files in bin/.
    leftovers = [p.name for p in (proj / "bin").iterdir() if ".tmp." in p.name or ".lock" in p.name]
    assert leftovers == []


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
def test_mkdir_fallback_recovers_from_stale_dead_pid_lock(tmp_path: Path):
    """Portable mkdir-lock fallback cleans up a stale lock left by a dead PID."""
    proj, launcher, _binary = _make_mini_project(tmp_path)
    lock_dir = proj / "bin" / ".interlock-mcp.build.lock.d"
    lock_dir.mkdir()
    # PID 999999999 is not running; launcher should reclaim the stale lock cleanly.
    (lock_dir / "pid").write_text("999999999\n")

    env = dict(
        os.environ,
        HOME=str(tmp_path / "empty-home"),
        PATH=_make_path_without_tool(tmp_path, "flock"),
    )
    proc = subprocess.run(
        [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "interlock-mcp fresh"
    assert not lock_dir.exists()


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
def test_unreadable_source_subtree_warns_and_never_silently_runs_stale(tmp_path: Path):
    """F2 regression: chmod 000 source subtree with a newer .go file must emit a clear
    stderr warning and rebuild rather than silently executing the obsolete binary."""
    proj, launcher, binary = _make_mini_project(tmp_path)
    os.utime(proj / "cmd" / "interlock-mcp" / "main.go", (STALE_MTIME, STALE_MTIME))
    os.utime(binary, (MID_MTIME, MID_MTIME))

    restricted = proj / "internal" / "restricted"
    restricted.mkdir(parents=True)
    newer_go = restricted / "newer.go"
    newer_go.write_text("package restricted\n")
    os.utime(newer_go, (FRESH_MTIME, FRESH_MTIME))

    env = dict(os.environ, HOME=str(tmp_path / "empty-home"))
    restricted.chmod(0o000)
    try:
        proc = subprocess.run(
            [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=60
        )
    finally:
        restricted.chmod(0o755)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "interlock-mcp fresh"
    assert "freshness" in proc.stderr.lower() or "permission denied" in proc.stderr.lower()


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
def test_unreadable_imported_subtree_fails_closed(tmp_path: Path):
    """F2 regression: when an unreadable source subtree prevents rebuild, launcher must
    emit stderr diagnostics and fail closed instead of running the obsolete binary."""
    proj, launcher, binary = _make_mini_project(tmp_path)
    restricted = proj / "internal" / "restricted"
    restricted.mkdir(parents=True)
    (restricted / "msg.go").write_text('package restricted\n\nconst Msg = "fresh"\n')
    (proj / "cmd" / "interlock-mcp" / "main.go").write_text(
        'package main\n\nimport (\n\t"fmt"\n\t"example.com/interlock-mini/internal/restricted"\n)\n\n'
        "func main() { fmt.Println(restricted.Msg) }\n"
    )
    os.utime(proj / "cmd" / "interlock-mcp" / "main.go", (STALE_MTIME, STALE_MTIME))
    os.utime(binary, (MID_MTIME, MID_MTIME))
    os.utime(restricted / "msg.go", (FRESH_MTIME, FRESH_MTIME))

    env = dict(os.environ, HOME=str(tmp_path / "empty-home"))
    restricted.chmod(0o000)
    try:
        proc = subprocess.run(
            [str(launcher)], cwd=proj, env=env, capture_output=True, text=True, timeout=60
        )
    finally:
        restricted.chmod(0o755)

    assert proc.returncode != 0
    assert "interlock-mcp stale" not in proc.stdout
    assert proc.stderr.strip() != ""


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
@pytest.mark.parametrize("cold_build", [False, True], ids=["stale-rebuild", "cold-build"])
def test_sigterm_mid_build_cleans_up_temp_binary_and_lock(tmp_path: Path, cold_build: bool):
    """F5 regression: SIGTERM before rename must clean up temp binary and lock files
    on both stale-rebuild and cold-build paths."""
    real_go = shutil.which("go")
    assert real_go is not None
    proj, launcher, binary = _make_mini_project(tmp_path)
    if cold_build:
        binary.unlink()

    wrapper_dir = tmp_path / "go-wrapper"
    _write_blocking_go_wrapper(wrapper_dir, real_go)
    ready_file = tmp_path / "build-ready"

    env = dict(
        os.environ,
        HOME=str(tmp_path / "empty-home"),
        PATH=f"{wrapper_dir}:{os.environ.get('PATH', '')}",
        READY_FILE=str(ready_file),
    )

    out_path = tmp_path / "stdout.txt"
    err_path = tmp_path / "stderr.txt"
    with out_path.open("w") as out_f, err_path.open("w") as err_f:
        proc = subprocess.Popen(
            [str(launcher)],
            cwd=proj,
            env=env,
            stdout=out_f,
            stderr=err_f,
            start_new_session=True,
        )
        try:
            _wait_for_path(ready_file, timeout=30.0)
            # Verify a temp binary exists before sending SIGTERM.
            tmp_before = [p.name for p in (proj / "bin").iterdir() if ".tmp." in p.name]
            assert len(tmp_before) == 1, f"expected 1 temp binary mid-build, found: {tmp_before}"

            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=15)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if proc.poll() is None:
                proc.wait(timeout=10)

    out = out_path.read_text()
    err = err_path.read_text()
    assert proc.returncode != 0
    assert out == ""
    leftovers = [p.name for p in (proj / "bin").iterdir() if ".tmp." in p.name or ".lock" in p.name]
    assert leftovers == [], f"leaked temp/lock files after SIGTERM: {leftovers} (stderr={err!r})"
    assert tmp_before[0].startswith(".interlock-mcp.tmp."), (
        f"expected mktemp .interlock-mcp.tmp.XXXXXX name, got: {tmp_before[0]!r}"
    )


def test_unusable_tmpdir_still_launches_fresh_binary(tmp_path: Path) -> None:
    """L1: unusable TMPDIR must not prevent a fresh up-to-date binary from launching."""
    proj, launcher, binary = _make_mini_project(tmp_path)
    binary.write_text("#!/bin/sh\necho RAN\n")
    binary.chmod(0o755)

    # Make the prebuilt binary strictly newer than all sources.
    newer = FRESH_MTIME + 100
    os.utime(binary, (newer, newer))

    for bad_tmpdir in (str(tmp_path / "nonexistent-tmpdir"), "/dev/null"):
        env = os.environ.copy()
        env["TMPDIR"] = bad_tmpdir
        proc = subprocess.run(
            [str(launcher)],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, (
            f"TMPDIR={bad_tmpdir!r}: rc={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}"
        )
        assert proc.stdout.strip() == "RAN"
        assert proc.stderr == ""
