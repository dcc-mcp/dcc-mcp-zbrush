# Product Requirements Document: dcc-mcp-zbrush

**Version:** 0.2.2
**Status:** Draft
**Owner:** Long Hao
**Last Updated:** 2026-06-06

---

## 1. Background & Motivation

The DCC-MCP ecosystem (`dcc-mcp-core`) provides a standardized way for AI agents to interact with Digital Content Creation (DCC) tools via the Model Context Protocol (MCP). Existing adapters (Maya, Blender, Houdini) rely on an **embedded Python interpreter** inside the DCC application.

**ZBrush** (Maxon) is the industry-standard sculpting tool used by character artists, game studios, and VFX pipelines. **ZBrush 2026.1+** ships with a first-class **embedded Python SDK** (`zbrush.commands`) that exposes scene interrogation, subtool management, mesh export, and ZBrush UI automation.

This PRD covers the design and requirements for `dcc-mcp-zbrush`, an MCP adapter that connects AI agents to ZBrush. The **recommended production and CI path** runs the MCP server in an external **sidecar** process communicating with a Python TCP socket bridge inside ZBrush, because the `dcc-mcp-core` PyO3 extension (`_core.pyd`) is not supported inside ZBrush's embedded Python VM. Because importing `dcc-mcp-zbrush` unconditionally imports `dcc-mcp-core`, the adapter's **embedded** mode cannot run without `dcc-mcp-core`; it is retained as a historical design, unit-test, and advanced experimental path. For pure-Python experiments without `dcc-mcp-core`, call ZBrush's native `zbrush.commands` SDK directly instead of importing `dcc-mcp-zbrush`.

---

## 2. Goals

### Primary Goals
1. Allow AI agents (Claude Desktop, Cursor, custom MCP hosts) to query and control ZBrush sculpting sessions
2. Support **two runtime modes**: embedded (in-process) and sidecar (socket bridge)
3. Implement the same skill-based architecture as `dcc-mcp-maya` (consistent UX for developers)

### Non-Goals
- Supporting ZBrush versions before 2026.1 (no embedded Python SDK)
- Replacing ZBrush's native UI or ZScript workflow
- Direct manipulation of ZBrush render engine (deferred)

---

## 3. Architecture

### 3.1 Two Modes

The adapter supports two mutually exclusive modes, resolved automatically or via `DCC_MCP_ZBRUSH_MODE`:

| Mode | Recommended Use | `dcc-mcp-core` Support | Separate Process | Description | Detection |
|------|-----------------|------------------------|------------------|-------------|-----------|
| `sidecar` | **Recommended** (production GUI and CI clients) | Full (runs in external sidecar process) | Yes | MCP server runs as a standalone process; tool calls are forwarded via TCP JSON-RPC to a Python socket bridge inside ZBrush. | `import zbrush.commands` fails |
| `embedded` | **Advanced** (historical design, unit tests, and experiments — not core-free) | Required on import, unsupported in ZBrush VM (`dcc-mcp-zbrush` unconditionally imports `dcc-mcp-core`, whose `_core.pyd` PyO3 extension cannot be loaded in ZBrush's embedded VM) | No | In-process adapter path. Skills call `zbrush.commands` directly, but importing the adapter still loads `dcc-mcp-core`. | `import zbrush.commands` succeeds |

- **Production recommendation:** Use `sidecar` with the socket plugin for production GUI and CI deployments, since importing `dcc-mcp-zbrush` unconditionally requires `dcc-mcp-core` and must run outside ZBrush's embedded VM.
- **Direct SDK experiments (no `dcc-mcp-core`):** Pure-Python experiments that must avoid loading `dcc-mcp-core` inside ZBrush should call ZBrush's native `zbrush.commands` SDK directly rather than importing `dcc-mcp-zbrush` or calling `start_server(mode="embedded")`.
- **Auto-detection order (`_env.resolve_mode`):** When `DCC_MCP_ZBRUSH_MODE` is unset, the runtime probes `embedded` first (`import zbrush.commands`) and selects `sidecar` otherwise. This probe order reflects whether code is already running inside ZBrush's Python VM, not a production deployment preference.

### 3.2 Component Diagram — Embedded Mode (Advanced)

> **Note:** Importing `dcc-mcp-core`'s PyO3 extension (`_core.pyd`) into ZBrush 2026's embedded Python VM is not a supported runtime path. Because `dcc_mcp_zbrush.__init__` unconditionally imports `_skill_loader` and `server` (which import `dcc-mcp-core`), and `api` helpers also import `dcc_mcp_core.skill`, the adapter's `embedded` mode cannot run without `dcc-mcp-core`. The diagram below reflects the historical in-process design intent (retained for unit tests and advanced experiments). For pure-Python experiments without `dcc-mcp-core`, call `zbrush.commands` directly without importing `dcc-mcp-zbrush`. Use `sidecar` mode (Section 3.3) for production GUI and CI deployments.

```
┌──────────────────────────────────────────────────────────────┐
│  AI Agent (Claude Desktop / Cursor / Custom MCP Host)        │
└─────────────────────────┬────────────────────────────────────┘
                          │ MCP Streamable HTTP (2025-03-26 spec)
                          │ POST /mcp  (tools/call, tools/list)
┌─────────────────────────▼────────────────────────────────────┐
│  ZBrush 2026.1+  (process)                                    │
│  ┌─────────────────────────────────────────────────────────┐  │
│  │  ZBrushMcpServer  (dcc-mcp-zbrush, OS-assigned port)    │  │
│  │  ┌─────────────────────────────────────────────────┐    │  │
│  │  │  dcc-mcp-core                                    │    │  │
│  │  │  ├── McpHttpServer (axum HTTP)                   │    │  │
│  │  │  ├── DccServerBase                               │    │  │
│  │  │  ├── InProcessCallableDispatcher                 │    │  │
│  │  │  └── SkillCatalog (discovers zbrush-* skills)    │    │  │
│  │  └─────────────────────────────────────────────────┘    │  │
│  │  ┌─────────────────────────────────────────────────┐    │  │
│  │  │  _executor: InProcessCallableDispatcher         │    │  │
│  │  │  └── calls zbrush.commands directly             │    │  │
│  │  └─────────────────────────────────────────────────┘    │  │
│  └─────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────┘
```

### 3.3 Component Diagram — Sidecar Mode (Recommended)

```
┌──────────────────────────────────────────────────────────────┐
│  AI Agent (Claude Desktop / Cursor / Custom MCP Host)        │
└─────────────────────────┬────────────────────────────────────┘
                          │ MCP Streamable HTTP (2025-03-26 spec)
                          │ POST /mcp
┌─────────────────────────▼────────────────────────────────────┐
│  dcc-mcp-zbrush sidecar process (Python)                      │
│  ┌─────────────────────────────────────────────────────────┐  │
│  │  ZBrushMcpServer  (OS-assigned port)                    │  │
│  │  ├── dcc-mcp-core stack                                 │  │
│  │  └── SocketBridge (TCP JSON-RPC client)                 │  │
│  └─────────────────────────┬───────────────────────────────┘  │
└────────────────────────────┼──────────────────────────────────┘
                             │ TCP JSON-RPC (port 9876)
┌────────────────────────────▼──────────────────────────────────┐
│  ZBrush 2026.1+  (process)                                    │
│  ┌─────────────────────────────────────────────────────────┐  │
│  │  mcp_socket_bridge.py  (Asset/plugin scan root)         │  │
│  │  ├── TCP server on 127.0.0.1:9876                       │  │
│  │  └── calls zbrush.commands for each RPC method          │  │
│  └─────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────┘
```

### 3.4 DccCapabilities

```python
from dcc_mcp_core import DccCapabilities

caps = DccCapabilities(
    has_embedded_python=True,  # ZBrush 2026.1+ exposes Python SDK (advanced in-process mode)
    bridge_kind="socket",  # recommended sidecar transport (TCP JSON-RPC)
    bridge_endpoint="127.0.0.1:9876",
    scene_info=True,
    file_operations=True,
    snapshot=False,  # render deferred
)
```

### 3.5 Skill Execution Flow — Embedded Mode

```
Agent calls tools/call "zbrush_scene__list_subtools"
    ↓
DccServerBase dispatches to skill handler
    ↓
Skill: list_subtools.py
    ↓
import zbrush.commands as zbc  (embedded, in-process)
    ↓
zbc.get_subtool_count(), zbc.get_subtool_status(index)
    ↓
zb_success("Found 3 SubTools", subtools=[...]) → dict
    ↓
MCP tools/call response → Agent
```

### 3.6 Skill Execution Flow — Sidecar Mode

```
Agent calls tools/call "zbrush_scene__list_subtools"
    ↓
DccServerBase dispatches to skill handler
    ↓
Skill: list_subtools.py
    ↓
api.get_bridge() → SocketBridge instance
    ↓
bridge.call("list_subtools") → TCP JSON-RPC request
    ↓
mcp_socket_bridge.py executes zbrush.commands inside ZBrush
    ↓
JSON-RPC response → SocketBridge
    ↓
zb_success("Found 3 SubTools", subtools=[...]) → dict
    ↓
MCP tools/call response → Agent
```

---

## 4. Modes & Environment

### 4.1 Mode Resolution

```
DCC_MCP_ZBRUSH_MODE  →  "embedded" | "sidecar"
    ↓ not set
Auto-detect:
  - import zbrush.commands succeeds  →  embedded
  - import fails                      →  sidecar
```

### 4.2 Env Vars

| Variable | Default | Purpose |
|----------|---------|---------|
| `DCC_MCP_ZBRUSH_MODE` | auto | `embedded` or `sidecar` |
| `DCC_MCP_ZBRUSH_PORT` | OS-assigned | Optional fixed MCP HTTP instance port |
| `DCC_MCP_ZBRUSH_SOCKET_HOST` | 127.0.0.1 | Socket bridge host |
| `DCC_MCP_ZBRUSH_SOCKET_PORT` | 9876 | Socket bridge port |
| `DCC_MCP_ZBRUSH_AUTOSTART` | 1 | Auto-start embedded server on ZBrush launch |
| `DCC_MCP_ZBRUSH_ENABLE_GATEWAY_FAILOVER` | true | Gateway failover toggle |
| `DCC_MCP_ZBRUSH_SKILL_PATHS` | "" | Colon/semicolon-separated extra skill search paths |
| `DCC_MCP_MINIMAL` | 1 | Enable minimal mode (bootstrap + scene only) |

### 4.3 MCP Endpoint

Instances bind port `0` by default and publish the exact bound URL through
discovery. Agents use the stable gateway at `http://127.0.0.1:9765/mcp` or
inspect instances with `dcc-mcp-cli list`; no instance port is hardcoded.

Streamable HTTP transport per MCP 2025-03-26 spec. The Rust `axum` HTTP server is embedded in `dcc-mcp-core`.

---

## 5. ZBrush Python SDK Reference (ZBrush 2026.1+)

### 5.1 Core Module

```
zbrush.commands  (abbreviated zbc)
```

Provided by Maxon SDK `zbrush-2026.1.0+`. Not available in any earlier ZBrush version.

### 5.2 Known API Surface (mapped by bundled skills)

| Function | Description |
|----------|-------------|
| `zbrush_info(index)` | `index=0`: ZBrush version number (float, e.g. `2026.0`); `index=1`: edition type (0=Demo, 1=Beta, 2=Full). Index 1 is **not** a version component. |
| `get_subtool_count()` | Number of SubTools |
| `get_subtool_status(index)` | Bitmask: bit 0=visible, bit 1=locked |
| `get_active_subtool_index()` | Current SubTool index |
| `select_subtool(index)` | Switch active SubTool |
| `get_active_tool_path()` | Full ZTool path string |
| `set_next_filename(path)` | Set export filename before pressing Tool:Export |

Full SDK reference: https://developers.maxon.net/docs/zbrush/py/2026_1_0/index.html

### 5.3 Environment Restrictions

- Persistent Python interpreter shared across scripts (no per-run isolation)
- `subprocess`/`multiprocessing` using `sys.executable` are **unsupported** inside ZBrush's VM
- Scene APIs require `affinity: main` thread
- `exec()` is available; skill code runs in the embedded interpreter

---

## 6. Sidecar Socket Bridge

### 6.1 Protocol

TCP JSON-RPC 2.0, newline-delimited frames. Each request is a JSON object followed by `\n`; the response is a JSON object followed by `\n`.

**Request:**
```json
{"jsonrpc": "2.0", "id": 1, "method": "list_subtools", "params": {}}
```

**Response:**
```json
{"jsonrpc": "2.0", "id": 1, "result": {"count": 3, "subtools": [...]}}
```

### 6.2 RPC Methods

| Method | Params | Description |
|--------|--------|-------------|
| `ping` | — | Health check |
| `get_session_info` | — | ZBrush version, active tool, subtool count |
| `get_scene_info` | — | Active tool path, subtool count, active subtool index |
| `list_subtools` | — | All SubTools with visibility/lock flags |
| `select_subtool` | `index` | Switch active SubTool |
| `get_subtool_status` | `index` (optional) | Status for one SubTool (default: active) |
| `execute_python` | `code`, `context` | Execute arbitrary Python in ZBrush VM |
| `export_active_subtool_obj` | `output_path` | Export active SubTool as OBJ |

### 6.3 Distribution Sources

The project ships through three independent channels. Know the boundary of each:

| Channel | Contains | Does NOT contain |
|---------|----------|------------------|
| **PyPI wheel** (`pip install dcc-mcp-zbrush`) | Python MCP server, skills, CLI entry point, `SocketBridge` client | ZBrush plugin files (`bridge/plugin/`) |
| **Plugin ZIP** (GitHub Release asset) | Auto-start plugin package, `mcp_socket_bridge.py`, install scripts | Python package (`src/dcc_mcp_zbrush/`) |
| **Repo source** (`git clone`) | Everything above + tests + tools + `bridge/plugin/` raw sources | — |

The wheel (`pyproject.toml:46-47`) only packages `src/dcc_mcp_zbrush`. The `bridge/plugin/` directory is **not** in the wheel — it is distributed via the plugin ZIP or available in the repo checkout.

### 6.4 Installation ownership

This design section is not an operational installation guide. Follow the
[canonical Install SOP](../install.md) for the supported, transactional plugin
installation, restart, verification, upgrade, and uninstall workflow.

### 6.5 Auto-Start Plugin (Embedded Mode)

The `bridge/plugin/dcc_mcp_zbrush/__init__.py` package auto-starts `dcc_mcp_zbrush.start_server(mode="embedded")` when ZBrush loads the plugin directory. Controlled by `DCC_MCP_ZBRUSH_AUTOSTART` (default: on).

---

## 7. Skill Catalog

### 7.1 Bundled Skills

The adapter ships with these built-in skills in `src/dcc_mcp_zbrush/skills/`:

#### `zbrush-scripting` (bootstrap stage, loaded by default)
| Tool | Description |
|------|-------------|
| `execute_python` | Execute arbitrary Python code in ZBrush VM (escape hatch) |
| `get_session_info` | ZBrush version, active tool path, subtool count |

#### `zbrush-scene` (scene stage, loaded by default)
| Tool | Description |
|------|-------------|
| `get_scene_info` | Active tool path, subtool count, active subtool index |
| `list_subtools` | All SubTools with visibility/lock flags |

#### `zbrush-subtool` (authoring stage, not loaded by default)
| Tool | Description |
|------|-------------|
| `select_subtool` | Switch active SubTool |
| `get_subtool_status` | Status for one SubTool |
| `rename_subtool` | Rename a SubTool |
| `reorder_subtool` | Reorder subtools |
| `delete_subtool` | Delete a SubTool |
| `duplicate_subtool` | Duplicate a SubTool |
| `merge_subtools` | Merge visible SubTools |
| `toggle_subtool_visibility` | Show/hide a SubTool |
| `toggle_subtool_lock` | Lock/unlock a SubTool |

#### `zbrush-interchange` (interchange stage, not loaded by default)
| Tool | Description |
|------|-------------|
| `export_active_subtool_obj` | Export active SubTool as OBJ file |

### 7.2 Skill Loading Stages

| Stage | Skills | Default | Trigger |
|-------|--------|---------|---------|
| `bootstrap` | `zbrush-scripting` | Yes | Server start |
| `scene` | `zbrush-scene` | Yes | Server start |
| `authoring` | `zbrush-subtool` | No | `load_skill("zbrush-subtool")` |
| `interchange` | `zbrush-interchange` | No | `load_skill("zbrush-interchange")` |

Minimal mode (`DCC_MCP_MINIMAL=1`) loads only bootstrap + scene at startup. Additional skills are loaded on demand via `server.load_skill("zbrush-*")`.

### 7.3 Common Agent Chains

| Task | Chain |
|------|-------|
| Verify MCP session | `zbrush_scripting__get_session_info` |
| Inspect active tool | `zbrush_scene__get_scene_info` → `zbrush_scene__list_subtools` |
| Switch subtool | `load_skill("zbrush-subtool")` → `zbrush_subtool__select_subtool` |
| Export to OBJ | `zbrush_subtool__select_subtool` → `load_skill("zbrush-interchange")` → `zbrush_interchange__export_active_subtool_obj` |
| Escape hatch | `load_skill("zbrush-scripting")` → `zbrush_scripting__execute_python` |

### 7.4 Agent-Automatable vs Human-Required Steps

| Step | Agent | Human |
|------|-------|-------|
| Plan and apply the [canonical Install SOP](../install.md) lifecycle transaction | ✓ | ✓ (reviews the plan) |
| Select the ZBrush host path and approve restart deferral | | ✓ |
| Launch or restart ZBrush when the lifecycle report requests it | | ✓ |
| Verify MCP endpoint is reachable | ✓ | |
| Load a skill | ✓ | |
| Call a tool | ✓ | |
| Interpret errors from `zbrush.commands` | ✓ | |

---

## 8. Non-Functional Requirements

| Requirement | Target |
|-------------|--------|
| MCP HTTP timeout | Configurable (default: from dcc-mcp-core) |
| Socket bridge timeout | 120s default, configurable |
| Connection retry | None (fail-fast on embedded; sidecar connect on start) |
| Startup time | < 2s (embedded) or < 1s (sidecar) |
| Python version | 3.10+ |
| ZBrush version | 2026.1+ |
| Dependencies | `dcc-mcp-core>=0.20.14,<0.21.0` |
| Transport | MCP Streamable HTTP (2025-03-26) |
| Sidecar transport | TCP JSON-RPC 2.0 (newline-delimited) |

---

## 9. Error Handling

### Embedded Mode
- ZBrush SDK unavailable → `ZBrushNotAvailableError` → skill returns `zb_error()` with prompt to start ZBrush or switch to sidecar mode
- `zbrush.commands` API failure → caught by `@with_zbrush` decorator → `zb_from_exception()`
- SubTool index out of range → structured error with valid range

### Sidecar Mode
- Plugin not running → `ZBrushNotAvailableError` on connect → logged warning, skills return `zb_error()`
- TCP connection lost → `ZBrushBridgeError` → skills return `zb_error()` with reconnection prompt
- Unknown RPC method → JSON-RPC error code `-32601`
- Python execution error in ZBrush VM → stack trace in error data

### General
- `@with_zbrush` decorator catches all bridge/NotImplementedError/Exception
- Returns structured `zb_error()` dict (never throws to MCP layer)
- Server startup tolerates missing bridge (sidecar connect is async-best-effort)

---

## 10. Testing Strategy

### Unit Tests (no ZBrush required)
- Mock `zbrush.commands` with `unittest.mock` for embedded mode
- Mock `socket` for sidecar bridge `SocketBridge.call()`
- Test all `zb_success`/`zb_error`/`with_zbrush` helpers
- Test mode auto-detection logic

### Integration Tests (requires ZBrush 2026.1+)
- Marked `@pytest.mark.e2e`
- Run inside ZBrush's embedded Python or against a running socket plugin
- Verify real `zbrush.commands` API calls

---

## 11. Versioning & Release

Follows the same `release-please` workflow as `dcc-mcp-core` and `dcc-mcp-maya`.

| Version | Milestone |
|---------|-----------|
| 0.1.x | Placeholder skeleton |
| 0.2.x | Embedded SDK integration + bundled skills (current) |
| 0.3.x | Full subtool management + interchange (OBJ/FBX export) |
| 0.4.x | Advanced scene query + render pipeline |
| 1.0.0 | Stable API + full CI + docs |

---

## 12. Open Questions

1. **FBX export**: Does `zbrush.commands` expose FBX export, or is a separate script needed? → Currently only OBJ export via `Tool:Export` button press.
2. **Concurrent access**: ZBrush's Python VM is single-threaded for scene operations. The bridge admits one SDK request at a time, rejects parallel work as busy, keeps timed-out requests reserved until host completion, and answers `ping` off the SDK thread.
3. **ZBrush version probing**: per the Maxon SDK, `zbrush_info(0)` is the version number and `zbrush_info(1)` is the edition type (not a minor version). Host identity binds the signed executable's full-precision ProductVersion and compares the SDK value at its major (year) precision.
