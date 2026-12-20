---
name: zbrush-model-state
description: Export normalized ZBrush modeling state for cross-DCC acceptance.
license: MIT
compatibility: "dcc-mcp-zbrush 0.2+, ZBrush 2026.1+, dcc-mcp-core 0.22.2+"
allowed-tools: Bash Read
metadata:
  dcc-mcp:
    dcc: zbrush
    layer: verification
    stage: authoring
    version: "1.0.0"
    tags: [zbrush, modeling, model-state, verification, sculpt]
    search-hint: "modeling state, sculpt acceptance, mesh state, hierarchy, topology evidence"
    tools: tools.yaml
---

# ZBrush model state

Export the active ZBrush tool as the versioned `dcc-mcp/model-state@1`
contract. ZBrush exposes mesh counts, bounds, UV coverage, subtool visibility,
and the active subtool. Host-limited checks are returned in `unavailable`; they
must not be inferred from a successful command response.

The export is read-only. Use `zbrush_subtool__remesh_active_subtool` or
`zbrush_subtool__refine_active_subtool` for bounded mutations, then call this
skill again to read back the result.
