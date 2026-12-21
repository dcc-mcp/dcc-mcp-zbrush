# ZBrush model-state smoke acceptance

This document defines the real-host check for `dcc-mcp/model-state@1`. The
pytest suite uses deterministic SDK mocks and verifies the protocol contract;
it does not claim that ZBrush was launched.

## Real ZBrush 2026.1+ procedure

1. Start ZBrush 2026.1 or newer with the bundled socket plugin enabled, then
   run `dccmcp list` and select the ZBrush instance.
2. Open a controlled artist-owned `.ZTL` containing one visible PolyMesh3D
   subtool and record the source vertex count, face count, bounds, UV status,
   and active subtool index in the acceptance log.
3. Load `zbrush-model-state` and call
   `zbrush_model_state__export_model_state` twice: once through the sidecar
   and once in embedded mode. Save both JSON responses as private test
   artifacts and compare them with `dcc-mcp-core`'s
   `validate_state_export(payload, "dcc-mcp/model-state")`.
4. Verify that `raw_status` and `folder_visible` match the Modeling API, that
   `lock_state` is explicitly `unavailable`, and that bounds behave as follows:
   missing or empty bounds (for example a non-PolyMesh subtool) are reported
   with `bounds_unavailable=True`, while non-empty malformed or non-finite
   bounds are rejected with an error response instead of producing
   non-finite values.
5. Run bounded refine and duplicate-remesh operations. Confirm the returned
   before/after counts and that a forced ZRemesher failure reports
   `selection_restored`, preserves the original index, and retains the
   duplicate for manual recovery without opening a modal delete prompt.

The host run is an acceptance gate separate from CI. Do not upload the source
model; keep the JSON and screenshots in the task's private evidence store.
