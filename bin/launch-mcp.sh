#!/usr/bin/env bash
# Launcher for interlock-mcp: probes known binary paths before falling back to go build.
# Probe order: cache-local → ~/.local/bin → go build.
# Sidesteps envs where `go` is missing from the MCP subprocess PATH.
# The cache-local binary is rebuilt atomically under a serialized build lock when any Go
# source, go.mod, or go.sum is newer than it; if `go` is missing on a clean staleness
# check, the stale binary still runs with a warning on stderr (stdout is reserved for
# the MCP stdio JSON-RPC stream).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
BINARY="${SCRIPT_DIR}/interlock-mcp"
LOCK_FILE="${SCRIPT_DIR}/.interlock-mcp.build.lock"
LOCK_DIR="${SCRIPT_DIR}/.interlock-mcp.build.lock.d"

TMP_BIN=""
FIND_ERR_FILE=""
BUILD_PID=""
LOCK_WAIT_PID=""
LOCK_MODE=""   # "flock" | "mkdir" | ""
CLEANED_UP=0
LAST_SCAN_ERROR=0

release_lock() {
    if [[ "$LOCK_MODE" == "flock" ]]; then
        rm -f "$LOCK_FILE" 2>/dev/null || true
        exec 9>&-
        LOCK_MODE=""
    elif [[ "$LOCK_MODE" == "mkdir" ]]; then
        rm -rf "$LOCK_DIR" 2>/dev/null || true
        LOCK_MODE=""
    fi
}

cleanup() {
    if (( CLEANED_UP )); then
        return 0
    fi
    CLEANED_UP=1

    if [[ -n "$BUILD_PID" ]]; then
        kill -TERM "$BUILD_PID" 2>/dev/null || true
        wait "$BUILD_PID" 2>/dev/null || true
        BUILD_PID=""
    fi
    if [[ -n "$LOCK_WAIT_PID" ]]; then
        kill -TERM "$LOCK_WAIT_PID" 2>/dev/null || true
        wait "$LOCK_WAIT_PID" 2>/dev/null || true
        LOCK_WAIT_PID=""
    fi
    if [[ -n "$TMP_BIN" ]]; then
        rm -f "$TMP_BIN" 2>/dev/null || true
        TMP_BIN=""
    fi
    if [[ -n "$FIND_ERR_FILE" ]]; then
        rm -f "$FIND_ERR_FILE" 2>/dev/null || true
        FIND_ERR_FILE=""
    fi
    release_lock
}

on_signal() {
    local sig_code="$1"
    cleanup
    exit "$sig_code"
}

trap 'cleanup' EXIT
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

acquire_lock() {
    if [[ ! -w "$SCRIPT_DIR" ]]; then
        return 1
    fi

    if command -v flock >/dev/null 2>&1 && [[ -e /dev/fd/0 ]]; then
        local rc
        while true; do
            exec 9>>"$LOCK_FILE" || return 1
            rc=0
            flock -x 9 >/dev/null &
            LOCK_WAIT_PID=$!
            wait "$LOCK_WAIT_PID" || rc=$?
            LOCK_WAIT_PID=""
            if (( rc != 0 )); then
                exec 9>&-
                return 1
            fi
            if [[ -e "$LOCK_FILE" && /dev/fd/9 -ef "$LOCK_FILE" ]]; then
                LOCK_MODE="flock"
                return 0
            fi
            exec 9>&-
        done
    fi

    # Portable mkdir-lock fallback when flock (or /dev/fd) is unavailable.
    local attempts=0
    local max_attempts=1200  # 120s at 0.1s intervals
    local no_pid_ticks=0
    local owner_pid stale_tmp
    while true; do
        if mkdir "$LOCK_DIR" 2>/dev/null; then
            LOCK_MODE="mkdir"
            printf '%s\n' "$$" > "$LOCK_DIR/pid" 2>/dev/null || true
            return 0
        fi
        if [[ ! -d "$LOCK_DIR" && ! -w "$SCRIPT_DIR" ]]; then
            return 1
        fi
        owner_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
        if [[ "$owner_pid" =~ ^[0-9]+$ ]]; then
            no_pid_ticks=0
            if ! kill -0 "$owner_pid" 2>/dev/null; then
                # Lock owner died without cleanup (e.g., SIGKILL); atomically reclaim.
                if [[ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" == "$owner_pid" ]]; then
                    stale_tmp="${LOCK_DIR}.stale.$$"
                    if mv "$LOCK_DIR" "$stale_tmp" 2>/dev/null; then
                        rm -rf "$stale_tmp" 2>/dev/null || true
                        continue
                    fi
                fi
            fi
        elif [[ -d "$LOCK_DIR" && ! -f "$LOCK_DIR/pid" ]]; then
            no_pid_ticks=$((no_pid_ticks + 1))
            if (( no_pid_ticks >= 50 )); then
                stale_tmp="${LOCK_DIR}.stale.$$"
                if [[ ! -f "$LOCK_DIR/pid" ]] && mv "$LOCK_DIR" "$stale_tmp" 2>/dev/null; then
                    rm -rf "$stale_tmp" 2>/dev/null || true
                    no_pid_ticks=0
                    continue
                fi
            fi
        fi
        attempts=$((attempts + 1))
        if (( attempts >= max_attempts )); then
            echo "interlock-mcp: timed out waiting for build lock $LOCK_DIR" >&2
            return 1
        fi
        sleep 0.1 &
        LOCK_WAIT_PID=$!
        wait "$LOCK_WAIT_PID" 2>/dev/null || true
        LOCK_WAIT_PID=""
    done
}

collect_source_paths() {
    SOURCE_PATHS=()
    local p
    for p in "$PROJECT_ROOT/cmd" "$PROJECT_ROOT/internal" "$PROJECT_ROOT/go.mod" "$PROJECT_ROOT/go.sum"; do
        if [[ -e "$p" ]]; then
            SOURCE_PATHS+=("$p")
        fi
    done
}

# Create a temporary error-capture file safely even if TMPDIR is unusable.
# Falls back across TMPDIR -> /tmp -> $SCRIPT_DIR; returns empty string if none writable.
make_temp_err_file() {
    local f=""
    if [[ -n "${TMPDIR:-}" ]]; then
        f="$(mktemp "${TMPDIR%/}/.interlock-find-err.XXXXXX" 2>/dev/null || true)"
    fi
    if [[ -z "$f" ]]; then
        f="$(mktemp "/tmp/.interlock-find-err.XXXXXX" 2>/dev/null || true)"
    fi
    if [[ -z "$f" ]]; then
        f="$(mktemp "${SCRIPT_DIR}/.interlock-find-err.XXXXXX" 2>/dev/null || true)"
    fi
    printf '%s' "$f"
}

# Sets FRESHNESS_STATUS ("fresh" | "stale" | "error") and FRESHNESS_DETAIL.
# Portable across GNU and BSD/macOS find; captures real find exit status without `|| true`.
check_sources_newer_than() {
    local target="$1"
    FRESHNESS_STATUS="fresh"
    FRESHNESS_DETAIL=""

    collect_source_paths
    [[ ${#SOURCE_PATHS[@]} -gt 0 ]] || return 0

    FIND_ERR_FILE="$(make_temp_err_file)"
    local out="" rc=0 first_line="" err_msg=""
    if [[ -n "$FIND_ERR_FILE" ]]; then
        out="$(find "${SOURCE_PATHS[@]}" \( -name '*.go' -o -name go.mod -o -name go.sum \) -newer "$target" -print 2>"$FIND_ERR_FILE")" || rc=$?
        err_msg="$(head -n 1 "$FIND_ERR_FILE" 2>/dev/null || true)"
        rm -f "$FIND_ERR_FILE"
        FIND_ERR_FILE=""
    else
        out="$(find "${SOURCE_PATHS[@]}" \( -name '*.go' -o -name go.mod -o -name go.sum \) -newer "$target" -print 2>/dev/null)" || rc=$?
    fi

    if (( rc != 0 )); then
        FRESHNESS_STATUS="error"
        if [[ -n "$err_msg" ]]; then
            FRESHNESS_DETAIL="find exited ${rc}: ${err_msg}"
        else
            FRESHNESS_DETAIL="find exited ${rc}"
        fi
        return 0
    fi

    if [[ -n "$out" ]]; then
        IFS= read -r first_line <<< "$out"
        if [[ -n "$first_line" ]]; then
            FRESHNESS_STATUS="stale"
            FRESHNESS_DETAIL="$first_line"
        fi
    fi
    return 0
}

# Sets SOURCE_FP (deterministic fingerprint of source paths & contents) and SOURCE_FP_RC.
compute_source_fingerprint() {
    SOURCE_FP=""
    SOURCE_FP_RC=0

    collect_source_paths
    if [[ ${#SOURCE_PATHS[@]} -eq 0 ]]; then
        SOURCE_FP="0:empty"
        return 0
    fi

    local out="" rc=0
    if command -v sha256sum >/dev/null 2>&1; then
        out="$(find "${SOURCE_PATHS[@]}" \( -name '*.go' -o -name go.mod -o -name go.sum \) ! -type d -exec sha256sum {} + 2>/dev/null)" || rc=$?
    elif command -v shasum >/dev/null 2>&1; then
        out="$(find "${SOURCE_PATHS[@]}" \( -name '*.go' -o -name go.mod -o -name go.sum \) ! -type d -exec shasum -a 256 {} + 2>/dev/null)" || rc=$?
    else
        out="$(find "${SOURCE_PATHS[@]}" \( -name '*.go' -o -name go.mod -o -name go.sum \) ! -type d -exec cksum {} + 2>/dev/null)" || rc=$?
    fi

    SOURCE_FP_RC="$rc"
    SOURCE_FP="${rc}:$(printf '%s\n' "$out" | LC_ALL=C sort | cksum)"
    return 0
}

# Must be called while holding the build lock and with `go` available.
# Re-checks source freshness inside the lock and verifies sources did not change during
# compilation before atomically publishing $BINARY.
build_binary_locked() {
    local scan_error="${1:-0}"
    LAST_SCAN_ERROR="$scan_error"

    if [[ -x "$BINARY" ]]; then
        check_sources_newer_than "$BINARY"
        if [[ "$FRESHNESS_STATUS" == "fresh" ]]; then
            LAST_SCAN_ERROR=0
            return 0
        elif [[ "$FRESHNESS_STATUS" == "error" ]]; then
            scan_error=1
            LAST_SCAN_ERROR=1
            echo "interlock-mcp: source freshness check failed (${FRESHNESS_DETAIL}); rebuilding" >&2
        else
            echo "interlock-mcp is older than ${FRESHNESS_DETAIL}; rebuilding" >&2
        fi
    fi

    local attempt max_attempts=2 pre_fp pre_rc post_fp post_rc build_rc
    for (( attempt = 1; attempt <= max_attempts; attempt++ )); do
        compute_source_fingerprint
        pre_fp="$SOURCE_FP"
        pre_rc="$SOURCE_FP_RC"
        if (( pre_rc != 0 && scan_error == 0 )); then
            LAST_SCAN_ERROR=1
            echo "interlock-mcp: source scan failed before build (exit ${pre_rc})" >&2
            return 1
        fi

        TMP_BIN="$(mktemp "${SCRIPT_DIR}/.interlock-mcp.tmp.XXXXXX")"
        build_rc=0
        (cd "$PROJECT_ROOT" && exec go build -o "$TMP_BIN" ./cmd/interlock-mcp/ >&2) &
        BUILD_PID=$!
        wait "$BUILD_PID" || build_rc=$?
        BUILD_PID=""

        if (( build_rc != 0 )); then
            rm -f "$TMP_BIN" 2>/dev/null || true
            TMP_BIN=""
            return 1
        fi

        compute_source_fingerprint
        post_fp="$SOURCE_FP"
        post_rc="$SOURCE_FP_RC"

        if [[ "$post_fp" == "$pre_fp" ]]; then
            if (( post_rc != 0 && scan_error == 0 )); then
                rm -f "$TMP_BIN" 2>/dev/null || true
                TMP_BIN=""
                LAST_SCAN_ERROR=1
                echo "interlock-mcp: source scan failed after build (exit ${post_rc})" >&2
                return 1
            fi
            mv -f "$TMP_BIN" "$BINARY"
            TMP_BIN=""
            return 0
        fi

        # Sources changed while go build was running — never publish a binary built from
        # older sources with a newer mtime than the modified sources.
        rm -f "$TMP_BIN" 2>/dev/null || true
        TMP_BIN=""
        if (( attempt < max_attempts )); then
            echo "interlock-mcp: source changed during build; rebuilding against latest source" >&2
        else
            echo "interlock-mcp: source kept changing during rebuild; refusing to publish stale binary" >&2
            return 1
        fi
    done
    return 1
}

if [[ -x "$BINARY" ]]; then
    check_sources_newer_than "$BINARY"
    if [[ "$FRESHNESS_STATUS" == "error" ]]; then
        if ! command -v go &>/dev/null; then
            echo "interlock-mcp: source freshness check failed (${FRESHNESS_DETAIL}) and go is unavailable; refusing to run potentially stale binary" >&2
            exit 1
        fi
        if ! acquire_lock; then
            echo "interlock-mcp: source freshness check failed (${FRESHNESS_DETAIL}) and could not acquire build lock; refusing to run potentially stale binary" >&2
            exit 1
        fi
        if ! build_binary_locked 1; then
            release_lock
            echo "interlock-mcp: rebuild failed after freshness check error; refusing to run potentially stale binary" >&2
            exit 1
        fi
        release_lock
    elif [[ "$FRESHNESS_STATUS" == "stale" ]]; then
        if command -v go &>/dev/null; then
            if acquire_lock; then
                if ! build_binary_locked 0; then
                    release_lock
                    if (( LAST_SCAN_ERROR )); then
                        echo "interlock-mcp: rebuild failed after freshness check error; refusing to run potentially stale binary" >&2
                        exit 1
                    fi
                    echo "interlock-mcp rebuild failed; running the stale binary" >&2
                else
                    release_lock
                fi
            else
                echo "interlock-mcp: could not acquire build lock in ${SCRIPT_DIR}; running the stale binary" >&2
            fi
        else
            echo "interlock-mcp binary is older than ${FRESHNESS_DETAIL} and go is unavailable; running it anyway" >&2
        fi
    fi
fi

for candidate in \
    "$BINARY" \
    "${HOME}/.local/bin/interlock-mcp"
do
    if [[ -x "$candidate" ]]; then
        trap - EXIT HUP INT TERM
        exec "$candidate" "$@"
    fi
done

# Fallthrough: cold build if toolchain available
if ! command -v go &>/dev/null; then
    echo '{"error":"go not found — cannot build interlock-mcp. Install Go 1.23+ and restart."}' >&2
    exit 1
fi
if ! acquire_lock; then
    echo "interlock-mcp: could not acquire build lock in ${SCRIPT_DIR}" >&2
    exit 1
fi
if ! build_binary_locked 0; then
    release_lock
    exit 1
fi
release_lock
trap - EXIT HUP INT TERM
exec "$BINARY" "$@"
