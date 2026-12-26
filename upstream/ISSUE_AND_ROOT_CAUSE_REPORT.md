# Subagent Auto-Subscription Ownership Leak in `codex app-server`

> **Status:** Local draft only — **not** filed upstream. No issue or PR has been posted to GitHub.

## Summary

When a root thread `R` spawns a subagent `S` inside `codex app-server`, the server broadcasts `S` on `thread_created_rx` and auto-attaches **every currently connected client** via `attach_created_thread_listener` -> `start_listener`.

In PR #67290 (`a03d1f5990`, *"Unload idle V2 child threads with only progress observers"*, merged 2026-12-11), `start_listener` assigns `SubscriptionRetention::InheritFromAncestors(&ancestors)` **only** when:

```rust
created && is_v2_child && !config_snapshot.ephemeral
```

For both:
1. **Default Codex** (`multi_agent = true`, `multi_agent_v2 = false` -> `multi_agent_v1` namespace, `!is_v2_child`), and
2. **Ephemeral Multi-Agent V2 threads** (`multi_agent_v2 = true`, `ephemeral = true`, inherited by spawned children),

`retention` falls back to `SubscriptionRetention::Retain`. That gives every connected client **independent self-retaining ownership** (`owners = vec![S]`, `SubscriptionState::Owned`) on subagent `S`.

Because `Session::shutdown` only tears down `R` and does not tear down `S`, releasing `R` leaves `S` and its entire stdio MCP process stack permanently resident while `app-server` remains alive:
- Calling `thread/unsubscribe(R)` on a persistent client unloads `R` and `R`'s MCP helper, **but permanently leaks `S` and `S`'s MCP helper**.
- Three successive parent->subagent cycles on one `app-server` leak `1 -> 2 -> 3` subagent threads and `1 -> 2 -> 3` MCP helpers (`~34-35 MiB` summed RSS for our minimal Python probe; real Node/Playwright/LSP MCP stacks are far larger).
- Even if owner client `C1` disconnects its WebSocket completely, any passive second client `C2` that was connected when `S` spawned holds `owners = vec![S]` and permanently pins `S` and its MCP helper.
- When `app-server` itself exits, `shutdown_threads()` kills the leaked helpers, so process-exit checks report `0` survivors (`none_observed`, exit `0`).

## Affected Builds Verified (macOS `darwin-arm64`)

- `codex-cli 0.179.0` (SHA-256: `dff4bebb18d09865a49a8175b4872cbeebeef752e60cdce0d061fa94ad5ab7bf`)
- `codex-cli 0.180.0` (latest official release, npm `darwin-arm64` SHA-512 verified; SHA-256: `80203a1d83c9e8ec14ae4089f33adc3cd0d9df1007498cb129f14b2fe811316c`)
- `codex-cli 0.181.0-alpha.23` (latest npm `alpha` prerelease, published 2026-12-26, `darwin-arm64` SHA-512 verified; SHA-256: `1b041fd86d9c4c72230bb938db42f3033456bd1899f7541c9112bd91de87cd82`)
- Source inspection confirmed the same condition on `openai/codex` `main` (commit `2c3aa99b28a441c46d5ccff3deb0e794d7cef93b`, inspected 2026-12-26) with no open PR modifying `SubscriptionRetention`, `attach_created_thread_listener`, or `InheritFromAncestors`.

## Root-Cause Source References (`openai/codex` `main`)

1. **Auto-attachment of all connected clients on subagent spawn:**
   `codex-rs/app-server/src/lib.rs` (lines 1319–1338) collects every connected non-message-board client and spawns `processor.try_attach_thread_listener(thread_id, subscriber_ids)`.
2. **Narrow `InheritFromAncestors` guard:**
   `codex-rs/app-server/src/request_processors/thread_lifecycle.rs` (lines 215–224 and 344–372):
   - Line 218: `attach_created_thread_listener` skips empty connections only for non-ephemeral V2 children.
   - Lines 344–372: `start_listener` sets `SubscriptionRetention::InheritFromAncestors(&ancestors)` **only** when `created && is_v2_child && !config_snapshot.ephemeral`; every other subagent gets `SubscriptionRetention::Retain`.
3. **Self-retaining ownership:**
   `codex-rs/app-server/src/thread_state.rs` (`subscribe_and_install_listener`): `SubscriptionRetention::Retain` sets `owners = vec![thread_id]`, so unsubscribing or disconnecting the parent never clears the child's `SubscriptionState::Owned`.
4. **Parent unload does not cascade to non-inheriting subagents:**
   `codex-rs/core/src/session/handlers.rs` (lines 622–674): `shutdown()` tears down the root session runtime and emits `EventMsg::ShutdownComplete`, leaving self-owned subagents resident.
5. **Ephemeral inheritance:**
   `codex-rs/core/src/agent/child_config.rs` clones the parent's `Config` into spawned children, carrying `ephemeral = true` into the V2 child and disqualifying it from `InheritFromAncestors`.

## Controlled Experimental Matrix (macOS `darwin-arm64`)

All runs execute real, unmodified `codex app-server` binaries against a loopback-only mock Responses SSE server (`127.0.0.1`) with an isolated `CODEX_HOME`, `plugins = false`, `code_mode_host = false`, `mcp_lazy_stdio_startup = false`, and a minimal stdio MCP probe (`probe.py`). Every observation asserts 3-way agreement across `WhyIsItSlow`'s live `Checkpoint`, independent `ps`, and `thread/loaded/list` (**69/69 observations matched**, `observed = 2` on all single-session runs).

| Build | Scenario | Delay | Remaining Helpers (Trace) | Summed RSS (MiB) | Live Verdict | Exit-Only Verdict |
|---|---|---:|---|---:|---|---|
| 0.180.0 | `v2-persist-unsub` (control) | 0 s | `0, 0, 0` | `0.00` | `released` (PASS) | `none_observed` |
| 0.180.0 | `v2-persist-observer-disconnect` (control) | 0 s | `0, 0, 0` | `0.00` | `released` (PASS) | `none_observed` |
| 0.180.0 | `v2-ephemeral-disconnect` (control) | 0 s | `0, 0, 0` | `0.00` | `released` (PASS) | `none_observed` |
| 0.180.0 | `v1-default-unsub` (defect) | 0 s | `1, 1, 1` | `11.23` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v2-ephemeral-unsub` (defect) | 0 s | `1, 1, 1` | `11.31` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v1-default-observer-disconnect` (defect) | 0 s | `1, 1, 1` | `11.98` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v2-ephemeral-observer-disconnect` (defect) | 0 s | `1, 1, 1` | `11.42` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v2-persist-unsub --repeat` (control) | 0 s | `0, 0, 0` | `0.00` | `released` (PASS) | `none_observed` |
| 0.180.0 | `v1-default-unsub --repeat` (defect) | 0 s | `1, 2, 3` | `11.33, 22.77, 34.31` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v2-ephemeral-unsub --repeat` (defect) | 0 s | `1, 2, 3` | `11.44, 22.75, 34.16` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v2-persist-unsub --duration 65` (control) | default (60 s) | `2,2,2,2,2,2, 0, 0` | `24.64 -> 0.00` | `released` (PASS) | `none_observed` |
| 0.180.0 | `v1-default-unsub --duration 65` (defect) | default (60 s) | `2,2,2,2,2,2, 1, 1` | `24.23 -> 11.67` | `over_budget` (FAIL) | `none_observed` |
| 0.180.0 | `v2-ephemeral-unsub --duration 65` (defect) | default (60 s) | `2,2,2,2,2,2, 1, 1` | `25.00 -> 12.19` | `over_budget` (FAIL) | `none_observed` |
| 0.179.0 | `v2-persist-unsub --repeat` (control) | 0 s | `0, 0, 0` | `0.00` | `released` (PASS) | `none_observed` |
| 0.179.0 | `v1-default-unsub --repeat` (defect) | 0 s | `1, 2, 3` | `12.23, 23.80, 35.09` | `over_budget` (FAIL) | `none_observed` |
| 0.179.0 | `v2-ephemeral-unsub --repeat` (defect) | 0 s | `1, 2, 3` | `11.39, 22.92, 34.25` | `over_budget` (FAIL) | `none_observed` |
| 0.181.0-alpha.23 | `v2-persist-unsub` (control) | 0 s | `0, 0, 0` | `0.00` | `released` (PASS) | `none_observed` |
| 0.181.0-alpha.23 | `v1-default-unsub` (defect) | 0 s | `1, 1, 1` | `11.11` | `over_budget` (FAIL) | `none_observed` |

## Minimal Fix Direction

1. In `codex-rs/app-server/src/request_processors/thread_lifecycle.rs` (`start_listener`), extend `SubscriptionRetention::InheritFromAncestors(&ancestors)` to cover **all** auto-attached `SessionSource::SubAgent(_)` threads (including `multi_agent_v1` and ephemeral MAv2 children), not only non-ephemeral V2 children.
2. When an owner unsubscribes from or disconnects the ancestor root `R`, ensure non-reloadable children (`multi_agent_v1` and ephemeral MAv2) either cascade-unload alongside `R` or transition out of `SubscriptionState::Owned` so the idle unload timer terminates them and their MCP stdio process groups.
3. Preserve explicit `thread/resume` or direct `thread/start` subscriptions so clients that intentionally open a child thread directly still retain ownership.

## Regression Tests Provided

1. **Black-box runnable test (no Rust toolchain required):**
   `python3 reproduce_phase3.py bin/0.180.0-darwin-arm64/codex --scenario v1-default-unsub --delay 0 --duration 5 --budget 3 --strict` (exits `3` on leak, `0` when fixed; `4` on inconclusive/mismatch).
2. **Upstream drop-in Rust test:**
   `upstream/codex_app_server_regression_test.rs` targets `codex-rs/app-server/src/message_processor_thread_lifecycle_tests.rs`. It has **not** been compiled locally because no Rust toolchain is installed on this host.

## Separate Secondary Observation (Plugin Sync)

During initial harness bring-up (before setting `plugins = false`), `codex-cli 0.180.0` spawned background `git ls-remote` / `git clone https://github.com/openai/plugins.git` into `.tmp/plugins-clone-*`. On graceful `SIGINT` exit, `why.py` caught **4 surviving descendants** (`survivors_observed`, exit `3`, `34,080 KiB` summed RSS) including a `PPID=1` orphaned `git clone`. That matches the separate plugin/marketplace clone orphan class tracked upstream (`#47735` / `#16004`). Disabling `plugins = false` isolated the subagent auto-subscription matrix cleanly (`observed = 2` on every single-session run).

## Limitations

- Tests use a loopback mock Responses server and a minimal Python stdio MCP probe (`probe.py`). Real-world RSS growth scales with the user's configured MCP servers (and shared pages may double-count across summed RSS readings).
- `upstream/codex_app_server_regression_test.rs` is provided as a drop-in source artifact and requires a Rust toolchain in `openai/codex` CI to compile and execute.
- Observations confirm persistence past the 60-second default `thread_unload_delay_secs` (`65 s` runs); indefinite lifetime is inferred from `SubscriptionState::Owned` preventing the unload target from being scheduled until disconnect/exit.
