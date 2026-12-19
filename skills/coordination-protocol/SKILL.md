---
name: coordination-protocol
description: Deprecated compatibility shim redirecting to clavain:aleph-beads — multi-agent file reservations and coordination via Interlock MCP.
---

# Coordination Protocol (Compatibility Shim)

> **Deprecated:** `interlock:coordination-protocol` has been consolidated into **`clavain:aleph-beads`**. Load and follow `clavain:aleph-beads` (and its `references/file-coordination.md`) instead. The Interlock MCP server, hooks, and `/interlock:*` commands remain active in this plugin.

## Canonical Target

- **Primary skill:** `clavain:aleph-beads`

## Minimal Inline Fallback (Only If `clavain:aleph-beads` Is Unavailable)

1. Register with `/interlock:join` and verify status via `/interlock:status` (`list_agents`, `my_reservations`).
2. Before editing shared files, call `reserve_files` (with reason + TTL) and `check_conflicts`; if blocked, follow `clavain:aleph-beads` conflict recovery.
3. Coordinate overlaps via `send_message`, `fetch_inbox`, `request_release`, `negotiate_release`, and `respond_to_release`.
4. Release reservations promptly when finished via `release_files` or `release_all`.
