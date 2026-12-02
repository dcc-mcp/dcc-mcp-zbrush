# AGENTS.md — dcc-mcp-zbrush

> Navigation map for AI agents. Detailed API lives in `README.md`.

## Agent Control Path

AI agent runtimes use the `dcc-mcp` skill and `dccmcp` commands
(`dcc-mcp-cli` remains a compatibility alias). The default local profile may
call an instance directly; gateway routing is available:

```bash
dccmcp search --query "<task>" --dcc-type zbrush
# Follow the returned next_step before calling the selected tool.
dccmcp call <tool-slug> --json '{"key":"value"}'
```

Use `dccmcp list` for live instances and `dccmcp dcc-types` for
release-catalog support. IDE users may continue to configure the gateway MCP
endpoint; adapter-local Python start APIs are for host bootstrap and tests.
For task evidence in gateway statistics, route calls with
`--require-gateway --agent-session-id <task-id>`; direct local MCP calls are
not included in those statistics.

### CLI availability and updates

If `dccmcp` is missing, obtain user consent before using the official
install commands in the README Agent workflow. Keep an official build current
with:

```bash
dccmcp update check
dccmcp update
```

`update` checks, downloads, and stages the latest CLI for the next launch; it does not replace
a running server.

## Quick facts

- **Target host:** ZBrush **2026.1+** with embedded Python SDK (`zbrush.commands (embedded Python SDK)`)
- **CLI default:** sidecar (`dcc-mcp-zbrush --mode sidecar`) via `bridge/plugin/mcp_socket_bridge.py`
- **Plugin default:** sidecar main-thread bridge inside ZBrush
- **Library auto-detect:** `resolve_mode()` detects ZBrush availability; falls back to sidecar
- **Do not assume:** ZBrush HTTP REST API — it does not exist in official docs
- **Do not assume:** Rust: only via dcc-mcp-core wheel; no Rust plugin inside ZBrush
- **Do not assume:** dcc-mcp-core _core.pyd is safe to import into the ZBrush embedded VM

## Skills-first workflow

```
search_skills(query="subtool") → find skill
load_skill("zbrush-scene") → expand tools
call zbrush_scene__list_subtools
execute_python only when no typed skill fits
```

Default minimal mode loads zbrush-scripting, zbrush-scene.

## Key files

|Path|Role|
|---|---|
|src/dcc_mcp_zbrush/server.py|ZBrushMcpServer composition root|
|src/dcc_mcp_zbrush/_executor.py|In-process dispatcher for embedded VM|
|src/dcc_mcp_zbrush/bridge.py|Sidecar socket bridge client|
|bridge/plugin/mcp_socket_bridge.py|In-ZBrush main-thread TCP bridge imported by a bounded managed init.py block|
|bridge/plugin/dcc_mcp_zbrush/__init__.py|Auto-start embedded server|

## ZBrush Python VM constraints

- Persistent interpreter shared across scripts
- subprocess / multiprocessing invoking sys.executable are unsupported
- Python background threads do not run reliably after a startup script returns
- All zbrush.commands calls must run on the host main thread
- The socket bridge must pump zbc.update while polling with a short timeout
- Scene APIs must use affinity: main

## Agent entry points

|File|Role|
|---|---|
|llms.txt|Minimal agent entry (modes, install, health check, failure modes)|

## External docs

- ZBrush Python SDK: https://developers.maxon.net/docs/zbrush/py/2026_1_0/index.html
- Upstream core llms.txt: https://github.com/dcc-mcp/dcc-mcp-core/blob/main/llms.txt
- Canonical install SOP: https://raw.githubusercontent.com/dcc-mcp/dcc-mcp-zbrush/main/install.md
