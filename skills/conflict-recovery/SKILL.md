---
name: conflict-recovery
description: Deprecated compatibility shim redirecting to clavain:aleph-beads — escalation ladder when a file edit is blocked by another agent's reservation.
---

# Conflict Recovery (Compatibility Shim)

> **Deprecated:** `interlock:conflict-recovery` has been consolidated into **`clavain:aleph-beads`**. Load and follow `clavain:aleph-beads` (and its `references/file-coordination.md`) instead. The Interlock MCP server, hooks, and `/interlock:*` commands remain active in this plugin.

## Canonical Target

- **Primary skill:** `clavain:aleph-beads`

## Minimal Inline Fallback (Only If `clavain:aleph-beads` Is Unavailable)

1. Run `check_conflicts` to inspect the holder, pattern, bead ID, and TTL.
2. Call `negotiate_release` (or `request_release` + `send_message`) and inspect `fetch_inbox` for a reply.
3. While waiting, work on non-overlapping files or another ready bead rather than bypassing pre-edit or pre-commit hooks.
4. Wait for TTL expiry or explicit release (`respond_to_release` / `release_files`), then re-reserve cleanly before editing.
