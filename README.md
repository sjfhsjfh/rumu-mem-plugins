# rumu-mem-plugins

Zero-build, single-file harness plugin wrappers built on top of [`rumu-mem`](https://github.com/Mivik/rumu), bringing `rumu`'s read-only memory decks, pinned cards, catalogs, update notices, prompt recall, and `rumu_*` MCP tools into external AI coding harnesses.

## Layout

- `gemini/` — Self-contained Antigravity / Gemini plugin bundle (`plugin.json`, `hooks.json`, `mcp_config.json`, `hooks/rumu_mem_hook.py`, `rules/AGENTS.md`, `skills/rumu-memory/SKILL.md`, `bin/`).
- `tests/` — Standard-library Python unit and lifecycle tests.

No compilation step is required for this repository; the only compiled binary needed is `rumu-mem` itself.

## Install (`gemini/`)

1. Provide `rumu-mem` using either:
   - **Bundled**: copy `rumu-mem` into `gemini/bin/rumu-mem`, or
   - **Non-bundled**: set `rumu_mem_bin` in `config.toml` (or `RUMU_MEM_BIN`), or place `rumu-mem` on `PATH`.

2. Symlink or install `gemini/` into Antigravity's plugins directory:

   ```bash
   ln -s /path/to/rumu-mem-plugins/gemini ~/.gemini/config/plugins/rumu-mem-plugins
   ```

## Configuration

Optional `config.toml`, loaded from the first existing path among:
1. `$RUMU_MEM_PLUGINS_CONFIG`
2. `$PLUGIN_DATA/config.toml`
3. `~/.config/rumu-mem-plugins/config.toml`

Example `config.toml`:

```toml
# Optional: use a non-bundled rumu-mem binary (overrides gemini/bin/rumu-mem and PATH)
# rumu_mem_bin = "~/bin/rumu-mem"
# ws_url = "ws://127.0.0.1:7878/ws"
# rumu_home = "~/.rumu"

default_decks = ["user", "world"]
extra_decks = []
auto_match_project = true
catalog_budget = 30
timeout_ms = 2500

[recall]
enabled = true
mode = "summary" # "summary" (default) or "full"
limit = 5
budget_bytes = 10000
```

### Binary Resolution Order (`rumu-mem`)

1. `RUMU_MEM_BIN` environment variable
2. `rumu_mem_bin` in `config.toml`
3. Bundled `${PLUGIN_ROOT}/bin/rumu-mem` (or `gemini/bin/rumu-mem`)
4. `rumu-mem` on `PATH`

## Diagnostics & Tests

```bash
./gemini/hooks/rumu_mem_hook.py status --cwd /path/to/repo
python3 -m unittest discover -s tests -v
```
