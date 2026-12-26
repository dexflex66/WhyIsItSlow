# codex app-server: auto-subscribed subagents retain independent ownership and leak stdio MCP helpers after parent unload (default MAv1 and ephemeral MAv2)

> **LOCAL DRAFT ONLY — NOT FILED UPSTREAM.**

## Environment & Affected Builds

- **Host OS / Architecture:** macOS (`darwin-arm64`)
- **Affected CLI builds verified locally:**
  - `codex-cli 0.179.0` (SHA-256: `dff4bebb18d09865a49a8175b4872cbeebeef752e60cdce0d061fa94ad5ab7bf`)
  - `codex-cli 0.180.0` (SHA-256: `80203a1d83c9e8ec14ae4089f33adc3cd0d9df1007498cb129f14b2fe811316c`)
  - `codex-cli 0.181.0-alpha.23` (SHA-256: `1b041fd86d9c4c72230bb938db42f3033456bd1899f7541c9112bd91de87cd82`)
- **Upstream `main` source inspection:** `openai/codex` commit `2c3aa99b28a441c46d5ccff3deb0e794d7cef93b` (inspected `2026-12-26`) still contains the same condition in `codex-rs/app-server/src/request_processors/thread_lifecycle.rs`.

## Summary

When a parent thread spawns a subagent in `codex app-server` under default Codex (`multi_agent_v2 = false`) or ephemeral Multi-Agent V2 (`multi_agent_v2 = true`, `ephemeral = true`), auto-attaching connected clients assigns self-retaining ownership (`SubscriptionRetention::Retain`) to the child thread. After the parent thread unloads (via `thread/unsubscribe` or when a passive observer client remains connected after the owner disconnects), the subagent thread and its stdio MCP helper remain resident indefinitely while `app-server` stays alive—persisting past the 60 s `thread_unload_delay_secs` timeout and accumulating across repeated turns (`1 -> 2 -> 3` helpers). When `app-server` itself exits, `shutdown_threads()` terminates the retained subagents, so process-exit checks report `0` surviving helpers (`none_observed`).

## Reproduction Matrix

Across **18** controlled macOS runs (**69** observations) using a loopback mock `/v1/responses` SSE endpoint on `127.0.0.1` and a minimal Python stdio MCP probe, short trials used `thread_unload_delay_secs = 0` (`duration = 5 s`, `budget = 3 s`) and long trials used the default `60 s` unload delay (`duration = 65 s`, `budget = 63 s`). Every observation matched across descendant tracking, independent `ps`, and `thread/loaded/list`, with `0` surviving helpers after `app-server` exited.

| Build | Scenario | Unload Delay | Remaining Helpers (Trace) | Summed Probe RSS (MiB) | Final Live State | Exit-Only Verdict |
|---|---|---:|---|---:|---|---|
| `0.180.0` | `v2-persist-unsub` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` | `none_observed` |
| `0.180.0` | `v2-persist-observer-disconnect` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` | `none_observed` |
| `0.180.0` | `v2-ephemeral-disconnect` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` | `none_observed` |
| `0.180.0` | `v1-default-unsub` (defect) | `0 s` | `1, 1, 1` | `11.23` | `over_budget` | `none_observed` |
| `0.180.0` | `v2-ephemeral-unsub` (defect) | `0 s` | `1, 1, 1` | `11.31` | `over_budget` | `none_observed` |
| `0.180.0` | `v1-default-observer-disconnect` (defect) | `0 s` | `1, 1, 1` | `11.98` | `over_budget` | `none_observed` |
| `0.180.0` | `v2-ephemeral-observer-disconnect` (defect) | `0 s` | `1, 1, 1` | `11.42` | `over_budget` | `none_observed` |
| `0.180.0` | `v2-persist-unsub --repeat` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` | `none_observed` |
| `0.180.0` | `v1-default-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `11.33, 22.77, 34.31` | `over_budget` | `none_observed` |
| `0.180.0` | `v2-ephemeral-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `11.44, 22.75, 34.16` | `over_budget` | `none_observed` |
| `0.180.0` | `v2-persist-unsub --duration 65` (control) | `default (60 s)` | `2, 2, 2, 2, 2, 2, 0, 0` | `24.64 -> 0.00` | `released` | `none_observed` |
| `0.180.0` | `v1-default-unsub --duration 65` (defect) | `default (60 s)` | `2, 2, 2, 2, 2, 2, 1, 1` | `24.23 -> 11.67` | `over_budget` | `none_observed` |
| `0.180.0` | `v2-ephemeral-unsub --duration 65` (defect) | `default (60 s)` | `2, 2, 2, 2, 2, 2, 1, 1` | `25.00 -> 12.19` | `over_budget` | `none_observed` |
| `0.179.0` | `v2-persist-unsub --repeat` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` | `none_observed` |
| `0.179.0` | `v1-default-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `12.23, 23.80, 35.09` | `over_budget` | `none_observed` |
| `0.179.0` | `v2-ephemeral-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `11.39, 22.92, 34.25` | `over_budget` | `none_observed` |
| `0.181.0-alpha.23` | `v2-persist-unsub` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` | `none_observed` |
| `0.181.0-alpha.23` | `v1-default-unsub` (defect) | `0 s` | `1, 1, 1` | `11.11` | `over_budget` | `none_observed` |

## Root Cause Pointer

PR `#67290` (`a03d1f5990`, *"Unload idle V2 child threads with only progress observers"*) updated `start_listener` in `codex-rs/app-server/src/request_processors/thread_lifecycle.rs` so that auto-attached listeners use `SubscriptionRetention::InheritFromAncestors(&ancestors)` only when:

```rust
created && is_v2_child && !config_snapshot.ephemeral
```

A matching guard exists in `attach_created_thread_listener`. When `multi_agent_v2 = false` (`multi_agent_v1` namespace) or `ephemeral = true`, auto-attached clients fall back to `SubscriptionRetention::Retain`, giving the child thread independent `SubscriptionState::Owned` ownership that is not cleared when the parent thread unsubscribes or its owner disconnects while another client remains attached.

**Question for maintainers:** Does `InheritFromAncestors` currently depend on persisted thread metadata (explaining `!config_snapshot.ephemeral`) or on V2-specific in-memory parent-child lineage (explaining `is_v2_child` vs. `multi_agent_v1`)? If neither prevents ancestor inheritance, extending `InheritFromAncestors` (or unloading non-reloadable children when the root unloads) would avoid retaining idle subagents and their stdio MCP servers.

## Minimal Reproduction

No API keys, accounts, or external model requests are needed. Using the local loopback harness (`reproduce_phase3.py`) with `plugins = false`, `code_mode_host = false`, and `mcp_lazy_stdio_startup = false`:

```sh
python3 -m pip install -r requirements.txt
python3 fetch_phase3.py 0.180.0

# Control (exits 0): MAv2 persistent unloads parent and subagent cleanly
python3 reproduce_phase3.py bin/0.180.0-darwin-arm64/codex \
  --scenario v2-persist-unsub --delay 0 --duration 5 --budget 3 --strict

# Defect (exits 3): default Codex (MAv1) retains subagent and MCP helper
python3 reproduce_phase3.py bin/0.180.0-darwin-arm64/codex \
  --scenario v1-default-unsub --delay 0 --duration 5 --budget 3 --strict

# Defect (exits 3): MAv2 ephemeral retains subagent and MCP helper
python3 reproduce_phase3.py bin/0.180.0-darwin-arm64/codex \
  --scenario v2-ephemeral-unsub --delay 0 --duration 5 --budget 3 --strict
```

Note: summed RSS figures reflect a minimal Python stdio MCP probe and may double-count shared memory pages; larger stdio MCP servers retain correspondingly more resident memory.
