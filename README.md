# Engineering Readback — PLE Agent Harness

Single-model, model-agnostic agent harness for **Physical Engineering's Last Exam (PLE)** (`google-cloud/gemini-4-neon` default). Each WebSocket task session maintains an isolated delivery contract, source-linked fact register, bounded context window, and independent task-side file/application readback verifier.

## Quickstart

With the official [`ple`](https://github.com/google-deepmind/ple) kit checked out as `./repo` alongside `./engineering-readback`, plus a local Docker daemon, Git, `uv`, dataset-authorized `HF_TOKEN`, and a model proxy serving `MODEL_PROXY_URL` / `MODEL_PROXY_KEY`:

```bash
uv tool install harbor==0.20.0 --with websockets
cd repo
uv run python -m kit check ../engineering-readback --cancel-test
uv run python eval/run.py ../engineering-readback --trials 1
```

## Architecture & Key Design Choices

1. **Instruction-to-Contract Decomposition (`contract.py`)**: Extracts required output paths, format alternatives, quantitative bounds, engineering standards (e.g., ASCE, ACI, AISC, ASHRAE, NEC, IEEE, ISO), and MCP application actions into an addressable checklist (`R1..Rn`). Open-named deliverables are registered via `declare_output` prior to generation.
2. **Evidence-Grounded Tool Surface (`engineering_tools.py`, `vision.py`, `mcp_tools.py`)**:
   - Exposes a compact, fixed 11-tool interface (`exec`, `read_text`, `write_file`, `render_crop`, `record_fact`, `declare_output`, `bind_evidence`, `set_replay`, `mcp_search`, `mcp_describe`, `mcp_call`).
   - `render_crop` renders targeted pixel or PDF-point crops in memory so dense engineering drawings and title blocks are read without context bloat.
   - `mcp_tools.py` performs lazy directory search and single-action schema expansion over streamable HTTP/SSE MCP endpoints, distinguishing mutating writes from read-back verifications.
3. **Independent Task-Side Readback Gate (`verifier.py`)**:
   - Before accepting a final answer, an independent Python probe inside the task container reopens every declared artifact to verify existence, non-zero size, post-baseline freshness, ZIP CRC integrity, and OOXML `.xlsx`/`.xlsm` formula syntax (`#REF!`, `#DIV/0!`, `#NAME?`, `#VALUE!`) plus populated formula caches.
   - Python generators registered with `set_replay` are re-executed inside an isolated clean copy of the workspace inputs with `sys.addaudithook` write guards to confirm relocatable, deterministic regeneration.
   - Quantitative constraints and MCP mutations require explicit `bind_evidence` citations checked against delivered files, `@final`, or post-write `mcp:` read-back locators. Any counterexample triggers an inline repair turn.
4. **Native Signed-Block Streaming & Cross-Model Generalizability (`model_client.py`, `model_stream.py`, `model_wire.py`, `context.py`)**:
   - Automatically selects the native wire protocol from the evaluator's injected environment (`gemini` `streamGenerateContent` when `GOOGLE_GEMINI_BASE_URL` is present, `anthropic` `/v1/messages` with ephemeral cache breakpoints when `ANTHROPIC_BASE_URL` is present, and `openai` `/chat/completions` for `glm-5.2`, `gpt-oss-120b`, `gemma-4-26b`, and `llama-4-maverick`), with optional `PLE_MODEL_PROTOCOL` override.
   - Switching `model_api` in `submission.yaml` across Gemini, Claude, GLM, GPT-OSS, Gemma, or Llama requires zero code changes.
   - Preserves native signed reasoning blocks (`_gemini_parts` `thoughtSignature`, `_anthropic_blocks` signatures) byte-for-byte across multi-turn tool use and context compaction (`131,072`-token default working window, `32,000`-token output reserve, compacting whole tool turns at 70% capacity).
5. **Graceful Deadline & Cancellation Recovery (`harness.py`, `taskbridge.py`)**:
   - Checkpoints verified deliverables after every write/exec turn; on `cancel` or soft timeout, immediately returns the latest verified workspace summary within protocol limits.

## Offline Test Suite

```bash
python -B -m unittest discover -s tests -v
```

## License

Released under the Apache-2.0 License (`LICENSE`). `taskbridge.py` adapts the PLE v1 WebSocket framing reference from Google LLC under Apache-2.0 with attribution preserved.
