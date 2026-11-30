#!/usr/bin/env python3
"""Thin single-file harness wrapper for `rumu-mem` (Antigravity / Gemini).

Zero third-party dependencies (Python 3.9+ stdlib; uses `tomllib` on 3.11+ with
a tiny built-in TOML fallback for older system Pythons).

Subcommands:
  rumu_mem_hook.py mcp
  rumu_mem_hook.py status [--cwd <DIR>]
  rumu_mem_hook.py hook <session-start | pre-invocation | post-tool-use>
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_CATALOG_BUDGET = 30
DEFAULT_RECALL_LIMIT = 5
DEFAULT_RECALL_BUDGET_BYTES = 10_000
DEFAULT_TIMEOUT_MS = 2_500


# ---------------------------------------------------------------------------
# Minimal TOML loading (tomllib on 3.11+, lightweight fallback on 3.9/3.10)
# ---------------------------------------------------------------------------

def parse_toml(raw: str) -> dict[str, Any]:
    try:
        import tomllib  # type: ignore[import-not-found]
        return tomllib.loads(raw)
    except ModuleNotFoundError:
        return _parse_simple_toml(raw)


def _strip_toml_comment(line: str) -> str:
    in_str: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_str == '"' and ch == "\\":
            escaped = True
            continue
        if in_str is not None:
            if ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "#":
            return line[:idx]
    return line


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val == "true":
        return True
    if val == "false":
        return False
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        if val.startswith("'"):
            return val[1:-1]
        return json.loads(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_str: str | None = None
        escaped = False
        for ch in inner:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if in_str == '"' and ch == "\\":
                buf.append(ch)
                escaped = True
                continue
            if in_str is not None:
                buf.append(ch)
                if ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
                buf.append(ch)
            elif ch == ",":
                part = "".join(buf).strip()
                if part:
                    items.append(_parse_toml_value(part))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_value(tail))
        return items
    try:
        return int(val.replace("_", ""))
    except ValueError:
        return val


def _parse_simple_toml(raw: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    for line in raw.splitlines():
        cleaned = _strip_toml_comment(line).strip()
        if not cleaned:
            continue
        if cleaned.startswith("[") and cleaned.endswith("]"):
            section = cleaned[1:-1].strip()
            target = root
            for part in section.split("."):
                part = part.strip()
                nxt = target.setdefault(part, {})
                if isinstance(nxt, dict):
                    target = nxt
            current = target
            continue
        if "=" in cleaned:
            key, val = cleaned.split("=", 1)
            current[key.strip()] = _parse_toml_value(val)
    return root


# ---------------------------------------------------------------------------
# Configuration & binary discovery
# ---------------------------------------------------------------------------

@dataclass
class RecallConfig:
    enabled: bool = True
    mode: str = "summary"  # "summary" | "full"
    limit: int = DEFAULT_RECALL_LIMIT
    budget_bytes: int = DEFAULT_RECALL_BUDGET_BYTES


@dataclass
class ResolvedConfig:
    config_path: Path | None
    rumu_mem_bin: Path
    rumu_mem_source: str
    ws_url: str | None
    rumu_home: Path | None
    token: str | None
    sessions_dir: Path
    default_decks: list[str] = field(default_factory=lambda: ["user", "world"])
    extra_decks: list[str] = field(default_factory=list)
    auto_match_project: bool = True
    recall: RecallConfig = field(default_factory=RecallConfig)
    catalog_budget: int = DEFAULT_CATALOG_BUDGET
    timeout_ms: int = DEFAULT_TIMEOUT_MS


def expand_tilde(raw: str, home_dir: Path | None) -> Path:
    if raw.startswith("~") and home_dir is not None:
        rest = raw[1:]
        if not rest or rest.startswith("/") or rest.startswith("\\"):
            stripped = rest.lstrip("/\\")
            return home_dir / stripped if stripped else home_dir
    return Path(raw)


def _non_empty_env(env: Mapping[str, str], key: str) -> str | None:
    val = env.get(key)
    if val is None:
        return None
    val = val.strip()
    return val or None


def _find_config_path(env: Mapping[str, str], home_dir: Path | None) -> Path | None:
    explicit = _non_empty_env(env, "RUMU_MEM_PLUGINS_CONFIG")
    if explicit:
        return expand_tilde(explicit, home_dir)
    plugin_data = _non_empty_env(env, "PLUGIN_DATA")
    if plugin_data:
        p = expand_tilde(plugin_data, home_dir) / "config.toml"
        if p.exists():
            return p
    if home_dir is not None:
        p = home_dir / ".config" / "rumu-mem-plugins" / "config.toml"
        if p.exists():
            return p
    return None


def _resolve_rumu_mem_bin(
    env: Mapping[str, str],
    cfg_bin: str | None,
    home_dir: Path | None,
    plugin_root_fallback: Path | None,
) -> tuple[Path, str]:
    env_bin = _non_empty_env(env, "RUMU_MEM_BIN")
    if env_bin:
        return expand_tilde(env_bin, home_dir), "env:RUMU_MEM_BIN"
    if cfg_bin and cfg_bin.strip():
        return expand_tilde(cfg_bin.strip(), home_dir), "config.toml:rumu_mem_bin"

    bin_name = "rumu-mem.exe" if os.name == "nt" else "rumu-mem"
    plugin_root = _non_empty_env(env, "PLUGIN_ROOT")
    if plugin_root:
        bundled = expand_tilde(plugin_root, home_dir) / "bin" / bin_name
        if bundled.is_file():
            return bundled, "bundled:${PLUGIN_ROOT}/bin/rumu-mem"
    if plugin_root_fallback is not None:
        bundled = plugin_root_fallback / "bin" / bin_name
        if bundled.is_file():
            return bundled, "bundled:plugin_dir/bin/rumu-mem"
    return Path(bin_name), "PATH"


def load_config(
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    plugin_root_fallback: Path | None = None,
) -> ResolvedConfig:
    if env is None:
        env = os.environ
    if home_dir is None:
        home_raw = _non_empty_env(env, "HOME")
        home_dir = Path(home_raw) if home_raw else None
    if plugin_root_fallback is None:
        # <plugin_root>/hooks/rumu_mem_hook.py -> <plugin_root>
        plugin_root_fallback = Path(__file__).resolve().parent.parent

    config_path = _find_config_path(env, home_dir)
    data: dict[str, Any] = {}
    if config_path is not None and config_path.exists():
        data = parse_toml(config_path.read_text(encoding="utf-8"))
    else:
        config_path = None

    rumu_mem_bin, rumu_mem_source = _resolve_rumu_mem_bin(
        env,
        data.get("rumu_mem_bin") if isinstance(data.get("rumu_mem_bin"), str) else None,
        home_dir,
        plugin_root_fallback,
    )

    ws_url = (
        _non_empty_env(env, "RUMU_WS")
        or _non_empty_env(env, "RUMU_URL")
        or (data.get("ws_url").strip() if isinstance(data.get("ws_url"), str) and data.get("ws_url").strip() else None)
    )
    if ws_url is None:
        host = _non_empty_env(env, "RUMU_HOST")
        port = _non_empty_env(env, "RUMU_PORT")
        if host or port:
            ws_url = f"ws://{host or '127.0.0.1'}:{port or '7878'}/ws"

    rumu_home_raw = _non_empty_env(env, "RUMU_HOME") or (
        data.get("rumu_home").strip()
        if isinstance(data.get("rumu_home"), str) and data.get("rumu_home").strip()
        else None
    )
    rumu_home = expand_tilde(rumu_home_raw, home_dir) if rumu_home_raw else None

    token = _non_empty_env(env, "RUMU_TOKEN") or (
        data.get("token").strip()
        if isinstance(data.get("token"), str) and data.get("token").strip()
        else None
    )

    plugin_data = _non_empty_env(env, "PLUGIN_DATA")
    if plugin_data:
        sessions_dir = expand_tilde(plugin_data, home_dir) / "sessions"
    elif home_dir is not None:
        sessions_dir = home_dir / ".cache" / "rumu-mem-plugins" / "sessions"
    else:
        sessions_dir = Path(tempfile.gettempdir()) / "rumu-mem-plugins-sessions"

    default_decks = (
        [str(x) for x in data["default_decks"]]
        if isinstance(data.get("default_decks"), list)
        else ["user", "world"]
    )
    extra_decks = (
        [str(x) for x in data["extra_decks"]]
        if isinstance(data.get("extra_decks"), list)
        else []
    )
    auto_match_project = bool(data.get("auto_match_project", True))
    catalog_budget = int(data.get("catalog_budget", DEFAULT_CATALOG_BUDGET))
    timeout_ms = max(100, int(data.get("timeout_ms", DEFAULT_TIMEOUT_MS)))

    recall_raw = data.get("recall") if isinstance(data.get("recall"), dict) else {}
    mode_raw = str(recall_raw.get("mode", "summary")).strip().lower()
    mode = "full" if mode_raw == "full" else "summary"
    recall = RecallConfig(
        enabled=bool(recall_raw.get("enabled", True)),
        mode=mode,
        limit=int(recall_raw.get("limit", DEFAULT_RECALL_LIMIT)),
        budget_bytes=int(recall_raw.get("budget_bytes", DEFAULT_RECALL_BUDGET_BYTES)),
    )

    return ResolvedConfig(
        config_path=config_path,
        rumu_mem_bin=rumu_mem_bin,
        rumu_mem_source=rumu_mem_source,
        ws_url=ws_url,
        rumu_home=rumu_home,
        token=token,
        sessions_dir=sessions_dir,
        default_decks=default_decks,
        extra_decks=extra_decks,
        auto_match_project=auto_match_project,
        recall=recall,
        catalog_budget=catalog_budget,
        timeout_ms=timeout_ms,
    )


# ---------------------------------------------------------------------------
# Subprocess runner for `rumu-mem`
# ---------------------------------------------------------------------------

class RumuMemError(RuntimeError):
    pass


class RumuMemRunner:
    def __init__(self, config: ResolvedConfig) -> None:
        self.config = config

    def base_args(self) -> list[str]:
        args = [str(self.config.rumu_mem_bin)]
        if self.config.ws_url:
            args.extend(["--ws", self.config.ws_url])
        if self.config.rumu_home is not None:
            args.extend(["--home", str(self.config.rumu_home)])
        if self.config.token:
            args.extend(["--token", self.config.token])
        args.extend(["--timeout-ms", str(self.config.timeout_ms)])
        return args

    def run_json(self, sub_args: Sequence[str]) -> Any:
        cmd = self.base_args() + ["--json", *sub_args]
        timeout_s = max(1.0, (self.config.timeout_ms / 1000.0) + 2.0)
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except OSError as exc:
            raise RumuMemError(
                f"failed to execute rumu-mem ({self.config.rumu_mem_bin} from {self.config.rumu_mem_source}): {exc}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise RumuMemError(f"rumu-mem timed out after {timeout_s:.1f}s") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise RumuMemError(
                f"rumu-mem {' '.join(sub_args[:1])} failed (exit {proc.returncode}): {detail}"
            )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RumuMemError(f"invalid JSON from rumu-mem: {exc}") from exc

    def exec_mcp(self) -> None:
        cmd = self.base_args() + ["mcp"]
        os.execvp(cmd[0], cmd)

    def ping(self) -> dict[str, Any]:
        return self.run_json(["ping"])

    def decks(self) -> list[dict[str, Any]]:
        return self.run_json(["decks"])

    def projects(self) -> list[dict[str, Any]]:
        return self.run_json(["projects"])

    def workspaces(self) -> list[dict[str, Any]]:
        return self.run_json(["workspaces"])

    def cards(self, deck: str | None = None) -> list[dict[str, Any]]:
        if deck:
            return self.run_json(["cards", "--deck", deck])
        return self.run_json(["cards"])

    def read_one(self, deck: str, path: str) -> dict[str, Any]:
        return self.run_json(["read", deck, path])

    def read_batch(self, targets: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
        if not targets:
            return []
        specs = [f"{d}:{p}" for d, p in targets]
        return self.run_json(["read", "--batch", *specs])

    def recall(self, query: str, deck_ids: Sequence[str], limit: int) -> list[dict[str, Any]]:
        if not deck_ids or limit <= 0:
            return []
        args = ["recall", query, "--limit", str(limit)]
        for d in deck_ids:
            args.extend(["--deck", d])
        return self.run_json(args)


# ---------------------------------------------------------------------------
# Workspace matching, catalog formatting, and atomic session state
# ---------------------------------------------------------------------------

def normalize_path(path: Path) -> Path:
    lexical = Path(os.path.normpath(str(path)))
    try:
        if lexical.exists():
            return lexical.resolve()
    except OSError:
        pass
    suffix: list[str] = []
    cur = lexical
    while True:
        parent = cur.parent
        if parent == cur:
            break
        suffix.append(cur.name)
        try:
            if parent.exists():
                resolved = parent.resolve()
                for part in reversed(suffix):
                    resolved = resolved / part
                return resolved
        except OSError:
            pass
        cur = parent
    return lexical


def _score_match(candidate: Path, ws_root: Path) -> tuple[int, int] | None:
    if candidate == ws_root:
        return (0, 0)
    try:
        rel = candidate.relative_to(ws_root)
        return (1, len(rel.parts))
    except ValueError:
        pass
    try:
        rel = ws_root.relative_to(candidate)
        return (2, len(rel.parts))
    except ValueError:
        pass
    return None


def match_projects(
    candidate_paths: Sequence[str],
    workspaces: Sequence[dict[str, Any]],
    projects: Sequence[dict[str, Any]],
    home_dir: Path | None,
) -> list[dict[str, Any]]:
    local_ws: list[tuple[dict[str, Any], Path]] = []
    for ws in workspaces:
        if ws.get("ssh"):
            continue
        root = str(ws.get("root", "")).strip()
        if not root:
            continue
        local_ws.append((ws, normalize_path(expand_tilde(root, home_dir))))

    if not local_ws or not projects:
        return []

    matched_ws: list[tuple[str, str]] = []
    seen_ws: set[str] = set()
    for raw in candidate_paths:
        trimmed = raw.strip()
        if not trimmed:
            continue
        cand = normalize_path(expand_tilde(trimmed, home_dir))
        best: tuple[tuple[int, int], dict[str, Any]] | None = None
        for ws, ws_path in local_ws:
            rank = _score_match(cand, ws_path)
            if rank is None:
                continue
            if best is None or rank < best[0] or (
                rank == best[0] and str(ws["name"]) < str(best[1]["name"])
            ):
                best = (rank, ws)
        if best is not None:
            ws_name = str(best[1]["name"])
            if ws_name not in seen_ws:
                seen_ws.add(ws_name)
                matched_ws.append((ws_name, str(best[1]["root"])))

    out: list[dict[str, Any]] = []
    seen_proj: set[str] = set()
    for ws_name, ws_root in matched_ws:
        for proj in projects:
            pid = str(proj["id"])
            if ws_name in proj.get("workspaces", []) and pid not in seen_proj:
                seen_proj.add(pid)
                out.append(
                    {
                        "project": proj,
                        "matched_workspace": ws_name,
                        "workspace_root": ws_root,
                    }
                )
    return out


def _common_dir_prefix(paths: Sequence[str]) -> str:
    dirs = [p.split("/")[:-1] for p in paths]
    if not dirs:
        return ""
    first = dirs[0]
    length = len(first)
    for d in dirs[1:]:
        length = min(length, len(d))
        while length > 0 and first[:length] != d[:length]:
            length -= 1
    return "/".join(first[:length])


def format_deck_catalog(
    deck_name: str, cards: Sequence[dict[str, Any]], budget: int
) -> str | None:
    rows = [c for c in cards if not (c.get("pinned") and not c.get("link"))]
    if not rows:
        return None
    rows.sort(key=lambda c: str(c.get("path", "")))
    shown = rows[:budget]
    folded_rows = rows[budget:]

    lines = [f"**Card catalog** (`{deck_name}`):"]
    for c in shown:
        line = f"- `{deck_name}/{c['path']}`"
        desc = (c.get("description") or "").strip()
        if desc:
            line += f" — {desc}"
        if c.get("dangling"):
            line += " — (dangling link)"
        elif c.get("link"):
            line += " — (link)"
        lines.append(line)

    if folded_rows:
        by_top: dict[str, list[str]] = {}
        for c in folded_rows:
            p = str(c["path"])
            top = p.split("/", 1)[0] if "/" in p else ""
            by_top.setdefault(top, []).append(p)
        groups: list[tuple[str, list[str]]] = []
        for paths in by_top.values():
            paths.sort()
            prefix = _common_dir_prefix(paths)
            names = [
                p[len(prefix) + 1 :] if prefix and p.startswith(prefix + "/") else p
                for p in paths
            ]
            groups.append((prefix, names))
        groups.sort(key=lambda g: g[0])

        lines.append(
            f'**Folded directories** (use `rumu_list_cards` with `deck: "{deck_name}"` and `prefix`, or `rumu_search_cards` to inspect):'
        )
        for prefix, names in groups:
            preview = ", ".join(names[:5])
            if len(names) > 5:
                preview += "…"
            dir_label = f"`{prefix}/`" if prefix else "(deck root)"
            lines.append(f"- {dir_label} ({len(names)} more cards: {preview})")

    return "\n".join(lines)


def _sanitize_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", raw.strip())
    return cleaned or "default"


class StateStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path_for(self, conversation_id: str) -> Path:
        return self.directory / f"{_sanitize_id(conversation_id)}.json"

    def load(self, conversation_id: str) -> dict[str, Any] | None:
        path = self.path_for(conversation_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        data.setdefault("mounted_decks", [])
        data.setdefault("seen", {})
        data.setdefault("noticed_updates", {})
        data.setdefault("recalled_summaries", {})
        data.setdefault("last_user_input", None)
        return data

    def save(self, conversation_id: str, state: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.path_for(conversation_id)
        tmp = self.directory / f".{_sanitize_id(conversation_id)}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)


# ---------------------------------------------------------------------------
# Gemini / Antigravity hook handlers
# ---------------------------------------------------------------------------

def _deck_kind(deck: dict[str, Any]) -> str:
    if deck.get("assistant"):
        return "assistant"
    if deck.get("project"):
        return "project"
    return "deck"


def _resolve_deck(decks: Sequence[dict[str, Any]], selector: str) -> dict[str, Any] | None:
    s = selector.strip()
    if not s:
        return None
    for d in decks:
        if d.get("id") == s:
            return d
    for d in decks:
        if d.get("name") == s:
            return d
    sl = s.lower()
    for d in decks:
        if str(d.get("name", "")).lower() == sl:
            return d
    return None


def _candidate_paths(payload: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for p in payload.get("workspacePaths") or []:
        if isinstance(p, str) and p.strip() and p not in out:
            out.append(p)
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and cwd not in out:
        out.append(cwd)
    return out


def resolve_mounted_decks(
    runner: RumuMemRunner,
    config: ResolvedConfig,
    candidate_paths: Sequence[str],
    home_dir: Path | None,
) -> tuple[list[dict[str, str]], list[str]]:
    all_decks = runner.decks()
    mounted: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    notes: list[str] = []

    for selector in [*config.default_decks, *config.extra_decks]:
        d = _resolve_deck(all_decks, selector)
        if d is not None and d["id"] not in seen_ids:
            seen_ids.add(d["id"])
            mounted.append({"id": d["id"], "name": d["name"], "kind": _deck_kind(d)})

    if config.auto_match_project and candidate_paths:
        try:
            workspaces = runner.workspaces()
            projects = runner.projects()
        except RumuMemError:
            workspaces, projects = [], []
        for m in match_projects(candidate_paths, workspaces, projects, home_dir):
            proj = m["project"]
            if proj["id"] not in seen_ids:
                seen_ids.add(proj["id"])
                mounted.append({"id": proj["id"], "name": proj["name"], "kind": "project"})
            notes.append(
                f"Matched project `{proj['name']}` via workspace `{m['matched_workspace']}` ({m['workspace_root']})"
            )

    return mounted, notes


def _render_card(deck_name: str, path: str, body: str) -> str:
    trimmed = body.rstrip()
    return f"## {deck_name}/{path}\n{trimmed}" if trimmed else f"## {deck_name}/{path}"


def _format_recall_summary(m: dict[str, Any], is_updated: bool) -> str:
    line = f"- `{m['deck_name']}/{m['path']}`"
    if is_updated:
        line += " *(updated)*"
    desc = (m.get("description") or "").strip()
    if desc:
        line += f" — {desc}"
    snip = (m.get("snippet") or "").strip().replace("\n", " ")
    if snip and (not desc or snip not in desc):
        line += f" — `{snip}`"
    return line


def _make_step(system_text: str) -> dict[str, Any]:
    return {"systemMessage": {"systemMessage": system_text}}


def _inject_steps(steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {"injectSteps": steps} if steps else {}


def handle_session_start(
    payload: Mapping[str, Any], config: ResolvedConfig, home_dir: Path | None
) -> dict[str, Any]:
    try:
        return _session_start_inner(payload, config, home_dir)
    except Exception as exc:
        print(f"rumu-mem-plugin session-start warning: {exc}", file=sys.stderr)
        return {}


def _session_start_inner(
    payload: Mapping[str, Any], config: ResolvedConfig, home_dir: Path | None
) -> dict[str, Any]:
    runner = RumuMemRunner(config)
    conv_id = str(payload.get("conversationId") or "")
    mounted, match_notes = resolve_mounted_decks(
        runner, config, _candidate_paths(payload), home_dir
    )

    state: dict[str, Any] = {
        "mounted_decks": mounted,
        "seen": {},
        "noticed_updates": {},
        "recalled_summaries": {},
        "last_user_input": None,
    }
    store = StateStore(config.sessions_dir)
    if not mounted:
        store.save(conv_id, state)
        return {}

    all_cards = runner.cards(None)
    cards_by_deck: dict[str, list[dict[str, Any]]] = {}
    for c in all_cards:
        cards_by_deck.setdefault(str(c["deck"]), []).append(c)

    pinned_targets: list[tuple[str, str]] = []
    catalog_blocks: list[str] = []
    for d in mounted:
        dcards = cards_by_deck.get(d["id"], [])
        for p in sorted(c["path"] for c in dcards if c.get("pinned")):
            pinned_targets.append((d["id"], p))
        cat = format_deck_catalog(d["name"], dcards, config.catalog_budget)
        if cat:
            catalog_blocks.append(cat)

    pinned_blocks: list[str] = []
    if pinned_targets:
        for entry in runner.read_batch(pinned_targets):
            card = entry.get("card")
            if card:
                key = f"{card['deck']}:{card['path']}"
                state["seen"][key] = card["effective_rev"]
                pinned_blocks.append(
                    _render_card(card["deck_name"], card["path"], card.get("body", ""))
                )

    lines = ["Connected to `rumu` memory (read-only). Mounted decks for this conversation:"]
    for d in mounted:
        lines.append(f"- `{d['name']}` ({d['kind']}, id `{d['id']}`)")
    lines.extend(match_notes)
    text = "\n".join(lines)

    if pinned_blocks:
        text += "\n\n### Pinned cards\n\n" + "\n\n".join(pinned_blocks)
    if catalog_blocks:
        text += "\n\n### Card catalogs\n\n" + "\n\n".join(catalog_blocks)

    store.save(conv_id, state)
    return _inject_steps([_make_step(text.rstrip())])


def handle_pre_invocation(
    payload: Mapping[str, Any], config: ResolvedConfig, home_dir: Path | None
) -> dict[str, Any]:
    try:
        return _pre_invocation_inner(payload, config, home_dir)
    except Exception as exc:
        print(f"rumu-mem-plugin pre-invocation warning: {exc}", file=sys.stderr)
        return {}


def _pre_invocation_inner(
    payload: Mapping[str, Any], config: ResolvedConfig, home_dir: Path | None
) -> dict[str, Any]:
    runner = RumuMemRunner(config)
    store = StateStore(config.sessions_dir)
    conv_id = str(payload.get("conversationId") or "")
    state_dirty = False

    state = store.load(conv_id)
    if state is None:
        mounted, _ = resolve_mounted_decks(
            runner, config, _candidate_paths(payload), home_dir
        )
        state = {
            "mounted_decks": mounted,
            "seen": {},
            "noticed_updates": {},
            "recalled_summaries": {},
            "last_user_input": None,
        }
        state_dirty = True

    mounted_decks: list[dict[str, str]] = state["mounted_decks"]
    if not mounted_decks and not state["seen"]:
        if state_dirty:
            store.save(conv_id, state)
        return {}

    mounted_ids = {d["id"] for d in mounted_decks}
    deck_names = {d["id"]: d["name"] for d in mounted_decks}

    all_cards = runner.cards(None)
    mounted_cards: dict[str, dict[str, Any]] = {}
    for c in all_cards:
        if c["deck"] in mounted_ids:
            mounted_cards[f"{c['deck']}:{c['path']}"] = c

    pinned_update_blocks: list[str] = []
    notice_blocks: dict[str, str] = {}
    batch_targets: list[tuple[str, str]] = []
    queued: set[str] = set()

    for key, old_rev in list(state["seen"].items()):
        if ":" not in key:
            continue
        deck_id, path = key.split(":", 1)
        if deck_id in mounted_ids and key not in mounted_cards:
            if state["noticed_updates"].get(key) != "deleted":
                dname = deck_names.get(deck_id, deck_id)
                notice_blocks[key] = (
                    f"Card `{dname}/{path}` was deleted since last seen (rev {old_rev})."
                )
                state["noticed_updates"][key] = "deleted"
                state_dirty = True
            continue
        if key not in queued:
            queued.add(key)
            batch_targets.append((deck_id, path))

    newly_pinned_keys = sorted(
        k for k, c in mounted_cards.items() if c.get("pinned") and k not in state["seen"]
    )
    for key in newly_pinned_keys:
        deck_id, path = key.split(":", 1)
        if key not in queued:
            queued.add(key)
            batch_targets.append((deck_id, path))

    batch_map: dict[str, dict[str, Any]] = {}
    if batch_targets:
        for entry in runner.read_batch(batch_targets):
            batch_map[f"{entry['deck']}:{entry['path']}"] = entry

    for key, old_rev in list(state["seen"].items()):
        if ":" not in key or key not in batch_map:
            continue
        deck_id, path = key.split(":", 1)
        entry = batch_map[key]
        card = entry.get("card")
        if card:
            new_rev = card["effective_rev"]
            if new_rev == old_rev:
                continue
            if card.get("card", {}).get("pinned") and deck_id in mounted_ids:
                pinned_update_blocks.append(
                    f"(Updated pinned card — supersedes rev {old_rev}.)\n"
                    + _render_card(card["deck_name"], path, card.get("body", ""))
                )
                state["seen"][key] = new_rev
                state["noticed_updates"].pop(key, None)
                state_dirty = True
            elif state["noticed_updates"].get(key) != new_rev:
                notice_blocks[key] = (
                    f"Card `{card['deck_name']}/{path}` changed since last read "
                    f"(rev {old_rev} -> {new_rev}). Re-read it with `rumu_read_card` if still relevant."
                )
                state["noticed_updates"][key] = new_rev
                state_dirty = True
        elif entry.get("not_found") and state["noticed_updates"].get(key) != "deleted":
            dname = deck_names.get(deck_id, deck_id)
            notice_blocks[key] = (
                f"Card `{dname}/{path}` was deleted since last seen (rev {old_rev})."
            )
            state["noticed_updates"][key] = "deleted"
            state_dirty = True

    for key in newly_pinned_keys:
        entry = batch_map.get(key)
        card = entry.get("card") if entry else None
        if card:
            pinned_update_blocks.append(
                "(Pinned card, not seen earlier in this session.)\n"
                + _render_card(card["deck_name"], card["path"], card.get("body", ""))
            )
            state["seen"][key] = card["effective_rev"]
            state["noticed_updates"].pop(key, None)
            state_dirty = True

    recall_blocks: list[str] = []
    raw_prompt = payload.get("lastUserInput")
    if (
        config.recall.enabled
        and config.recall.limit > 0
        and config.recall.budget_bytes > 0
        and isinstance(raw_prompt, str)
    ):
        prompt = raw_prompt.strip()
        if prompt and state.get("last_user_input") != prompt:
            state["last_user_input"] = prompt
            state_dirty = True
            if mounted_decks:
                try:
                    matches = runner.recall(
                        prompt, [d["id"] for d in mounted_decks], config.recall.limit
                    )
                except RumuMemError as exc:
                    print(f"rumu-mem-plugin recall warning: {exc}", file=sys.stderr)
                    matches = []
                remaining = config.recall.budget_bytes
                included = 0
                for m in matches:
                    if included >= config.recall.limit:
                        break
                    key = f"{m['deck']}:{m['path']}"
                    rev = m["effective_rev"]
                    if config.recall.mode == "summary":
                        if (
                            state["seen"].get(key) == rev
                            or state["recalled_summaries"].get(key) == rev
                        ):
                            continue
                        line = _format_recall_summary(m, is_updated=(key in state["seen"]))
                        size = len(line.encode("utf-8"))
                        if size > remaining:
                            continue
                        remaining -= size
                        included += 1
                        recall_blocks.append(line)
                        state["recalled_summaries"][key] = rev
                        state_dirty = True
                    else:
                        prev = state["seen"].get(key)
                        if prev == rev:
                            continue
                        rendered = _render_card(m["deck_name"], m["path"], m.get("body", ""))
                        block = (
                            f"(Updated card — supersedes rev {prev}.)\n{rendered}"
                            if prev is not None
                            else rendered
                        )
                        size = len(block.encode("utf-8"))
                        if size > remaining:
                            continue
                        remaining -= size
                        included += 1
                        recall_blocks.append(block)
                        notice_blocks.pop(key, None)
                        state["seen"][key] = rev
                        state["noticed_updates"].pop(key, None)
                        state["recalled_summaries"].pop(key, None)
                        state_dirty = True

    if state_dirty:
        store.save(conv_id, state)

    steps: list[dict[str, Any]] = []
    if pinned_update_blocks:
        steps.append(_make_step("\n\n".join(pinned_update_blocks)))
    if notice_blocks:
        steps.append(_make_step("\n".join(notice_blocks.values())))
    if recall_blocks:
        if config.recall.mode == "summary":
            recall_text = (
                "Potentially relevant `rumu` memory cards for your prompt (call `rumu_read_card` to read in full):\n"
                + "\n".join(recall_blocks)
            )
        else:
            recall_text = (
                "Recalled `rumu` memory cards matching your prompt:\n\n"
                + "\n\n".join(recall_blocks)
            )
        steps.append(_make_step(recall_text))

    return _inject_steps(steps)


def handle_post_tool_use(
    payload: Mapping[str, Any], config: ResolvedConfig, home_dir: Path | None
) -> dict[str, Any]:
    try:
        _post_tool_use_inner(payload, config, home_dir)
    except Exception as exc:
        print(f"rumu-mem-plugin post-tool-use warning: {exc}", file=sys.stderr)
    return {}


def _post_tool_use_inner(
    payload: Mapping[str, Any], config: ResolvedConfig, home_dir: Path | None
) -> None:
    err = payload.get("error")
    if isinstance(err, str) and err.strip():
        return
    args = (payload.get("toolCall") or {}).get("args") or {}
    deck_sel = args.get("deck")
    raw_path = args.get("path")
    if not isinstance(deck_sel, str) or not isinstance(raw_path, str):
        return
    path = raw_path.strip().lstrip("/")
    if path.endswith(".md"):
        path = path[:-3]
    if not deck_sel.strip() or not path:
        return

    runner = RumuMemRunner(config)
    card = runner.read_one(deck_sel.strip(), path)

    conv_id = str(payload.get("conversationId") or "")
    store = StateStore(config.sessions_dir)
    state = store.load(conv_id)
    if state is None:
        mounted, _ = resolve_mounted_decks(
            runner, config, _candidate_paths(payload), home_dir
        )
        state = {
            "mounted_decks": mounted,
            "seen": {},
            "noticed_updates": {},
            "recalled_summaries": {},
            "last_user_input": None,
        }

    key = f"{card['deck']}:{card['path']}"
    state["seen"][key] = card["effective_rev"]
    state["noticed_updates"].pop(key, None)
    state["recalled_summaries"].pop(key, None)
    store.save(conv_id, state)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def _read_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _run_status(config: ResolvedConfig, cwd: Path | None, home_dir: Path | None) -> int:
    print("rumu-mem-plugin (gemini) status")
    print(f"  config:       {config.config_path or '(defaults)'}")
    print(f"  rumu-mem:     {config.rumu_mem_bin} ({config.rumu_mem_source})")
    print(f"  ws_url:       {config.ws_url or '(rumu-mem default)'}")
    print(f"  rumu_home:    {config.rumu_home or '(rumu-mem default)'}")
    print(f"  sessions_dir: {config.sessions_dir}")
    print(
        f"  recall:       enabled={config.recall.enabled}, mode={config.recall.mode}, "
        f"limit={config.recall.limit}, budget_bytes={config.recall.budget_bytes}"
    )

    runner = RumuMemRunner(config)
    try:
        ping = runner.ping()
    except RumuMemError as exc:
        print(f"  server:       ERROR ({exc})")
        return 1
    print(f"  server:       OK ({json.dumps(ping)})")

    cur = cwd or Path.cwd()
    mounted, notes = resolve_mounted_decks(runner, config, [str(cur)], home_dir)
    print(f"\nMounted decks for {cur}:")
    for m in mounted:
        print(f"  - {m['name']} [{m['kind']}] (id={m['id']})")
    for n in notes:
        print(f"  note: {n}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0

    home_raw = os.environ.get("HOME", "").strip()
    home_dir = Path(home_raw) if home_raw else None
    config = load_config(os.environ, home_dir)

    cmd = args[0]
    if cmd == "mcp":
        RumuMemRunner(config).exec_mcp()
        return 0
    if cmd == "status":
        cwd: Path | None = None
        if len(args) == 3 and args[1] == "--cwd":
            cwd = Path(args[2])
        elif len(args) == 2 and args[1].startswith("--cwd="):
            cwd = Path(args[1].split("=", 1)[1])
        elif len(args) != 1:
            print("usage: rumu_mem_hook.py status [--cwd <DIR>]", file=sys.stderr)
            return 2
        return _run_status(config, cwd, home_dir)
    if cmd == "hook" and len(args) >= 2:
        event = args[1]
        payload = _read_stdin_json()
        if event == "session-start":
            out = handle_session_start(payload, config, home_dir)
        elif event == "pre-invocation":
            out = handle_pre_invocation(payload, config, home_dir)
        elif event == "post-tool-use":
            out = handle_post_tool_use(payload, config, home_dir)
        else:
            print(f"unknown hook event `{event}`", file=sys.stderr)
            return 2
        print(json.dumps(out, ensure_ascii=False))
        return 0

    print(f"unknown command: {' '.join(args)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
