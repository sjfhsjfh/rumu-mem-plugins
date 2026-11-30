from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HOOK_PATH = Path(__file__).resolve().parent.parent / "gemini" / "hooks" / "rumu_mem_hook.py"
SPEC = importlib.util.spec_from_file_location("rumu_mem_hook", HOOK_PATH)
assert SPEC and SPEC.loader
hook = importlib.util.module_from_spec(SPEC)
sys.modules["rumu_mem_hook"] = hook
SPEC.loader.exec_module(hook)


def _write_fake_rumu_mem(directory: Path, state_file: Path) -> Path:
    script = directory / "fake-rumu-mem"
    script.write_text(
        f"""#!/usr/bin/env python3
import json, pathlib, sys

state = json.loads(pathlib.Path({str(state_file)!r}).read_text())
args = sys.argv[1:]
clean = []
i = 0
while i < len(args):
    a = args[i]
    if a in ("--ws", "--home", "--token", "--timeout-ms"):
        i += 2
    elif a == "--json":
        i += 1
    else:
        clean.append(a)
        i += 1

cmd = clean[0]
if cmd == "ping":
    print(json.dumps({{"ok": True}}))
elif cmd == "decks":
    print(json.dumps(state["decks"]))
elif cmd == "projects":
    print(json.dumps(state["projects"]))
elif cmd == "workspaces":
    print(json.dumps(state["workspaces"]))
elif cmd == "cards":
    print(json.dumps([c["card"] for c in state["cards"].values()]))
elif cmd == "read":
    rest = clean[1:]
    batch = False
    if rest and rest[0] == "--batch":
        batch = True
        rest = rest[1:]
    if not batch and len(rest) == 2 and ":" not in rest[0]:
        deck_sel, path = rest
        deck_id = next((d["id"] for d in state["decks"] if d["id"] == deck_sel or d["name"] == deck_sel), deck_sel)
        key = f"{{deck_id}}:{{path}}"
        if key not in state["cards"]:
            sys.exit(1)
        print(json.dumps(state["cards"][key]))
    else:
        out = []
        for spec in rest:
            deck_sel, path = spec.split(":", 1)
            deck_id = next((d["id"] for d in state["decks"] if d["id"] == deck_sel or d["name"] == deck_sel), deck_sel)
            key = f"{{deck_id}}:{{path}}"
            if key in state["cards"]:
                out.append({{"deck": deck_id, "path": path, "ok": True, "card": state["cards"][key]}})
            else:
                out.append({{"deck": deck_id, "path": path, "ok": False, "error": "not found", "not_found": True}})
        print(json.dumps(out))
elif cmd == "recall":
    query = clean[1].lower()
    decks = []
    i = 2
    while i < len(clean):
        if clean[i] == "--deck":
            decks.append(clean[i + 1])
            i += 2
        elif clean[i] == "--limit":
            i += 2
        else:
            i += 1
    out = []
    for c in state["cards"].values():
        if c["deck"] in decks and "deploy" in query and "deploy" in c["path"]:
            out.append({{
                "deck": c["deck"],
                "deck_name": c["deck_name"],
                "path": c["path"],
                "description": c["card"].get("description"),
                "snippet": "Run cargo test before deploy.",
                "pinned": c["card"]["pinned"],
                "view_rev": c["view_rev"],
                "effective_rev": c["effective_rev"],
                "view": c["view"],
                "body": c["body"],
                "score": 5.0,
            }})
    print(json.dumps(out))
else:
    sys.exit(1)
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class GeminiHookTests(unittest.TestCase):
    def test_fallback_simple_toml_parser(self) -> None:
        raw = """
        # comment
        rumu_mem_bin = "~/bin/rumu-mem"
        default_decks = ["user", "world"]
        auto_match_project = false
        catalog_budget = 15

        [recall]
        enabled = true
        mode = "full" # inline comment
        limit = 3
        """
        parsed = hook._parse_simple_toml(raw)
        self.assertEqual(parsed["rumu_mem_bin"], "~/bin/rumu-mem")
        self.assertEqual(parsed["default_decks"], ["user", "world"])
        self.assertFalse(parsed["auto_match_project"])
        self.assertEqual(parsed["catalog_budget"], 15)
        self.assertEqual(parsed["recall"]["mode"], "full")
        self.assertEqual(parsed["recall"]["limit"], 3)

    def test_bundled_vs_non_bundled_binary_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plugin_root = root / "gemini"
            bundled = plugin_root / "bin" / "rumu-mem"
            bundled.parent.mkdir(parents=True)
            bundled.write_text("#!/bin/sh\n", encoding="utf-8")

            cfg = hook.load_config(env={}, home_dir=root, plugin_root_fallback=root / "empty")
            self.assertEqual(cfg.rumu_mem_bin, Path("rumu-mem"))
            self.assertEqual(cfg.rumu_mem_source, "PATH")

            env = {"PLUGIN_ROOT": str(plugin_root)}
            cfg = hook.load_config(env=env, home_dir=root, plugin_root_fallback=root / "empty")
            self.assertEqual(cfg.rumu_mem_bin, bundled)
            self.assertTrue(cfg.rumu_mem_source.startswith("bundled:"))

            cfg_file = root / "config.toml"
            cfg_file.write_text(
                'rumu_mem_bin = "~/custom/rumu-mem"\nrumu_home = "~/my-rumu"\n[recall]\nmode = "full"\n',
                encoding="utf-8",
            )
            env["RUMU_MEM_PLUGINS_CONFIG"] = str(cfg_file)
            cfg = hook.load_config(env=env, home_dir=root, plugin_root_fallback=root / "empty")
            self.assertEqual(cfg.rumu_mem_bin, root / "custom" / "rumu-mem")
            self.assertEqual(cfg.rumu_mem_source, "config.toml:rumu_mem_bin")
            self.assertEqual(cfg.rumu_home, root / "my-rumu")
            self.assertEqual(cfg.recall.mode, "full")

            env["RUMU_MEM_BIN"] = "/opt/bin/rumu-mem"
            cfg = hook.load_config(env=env, home_dir=root, plugin_root_fallback=root / "empty")
            self.assertEqual(cfg.rumu_mem_bin, Path("/opt/bin/rumu-mem"))
            self.assertEqual(cfg.rumu_mem_source, "env:RUMU_MEM_BIN")

    def test_catalog_skips_pinned_and_folds_directories(self) -> None:
        cards = [
            {"deck": "d1", "path": "about", "description": "Charter", "pinned": True},
            {"deck": "d1", "path": "alpha", "description": "Alpha", "pinned": False},
            {"deck": "d1", "path": "dev/rust/a", "description": "A", "pinned": False},
            {"deck": "d1", "path": "dev/rust/b", "description": "B", "pinned": False},
            {"deck": "d1", "path": "ops/deploy", "description": "Deploy", "pinned": False},
        ]
        rendered = hook.format_deck_catalog("project", cards, 1)
        assert rendered is not None
        self.assertNotIn("project/about", rendered)
        self.assertIn("- `project/alpha` — Alpha", rendered)
        self.assertIn("**Folded directories**", rendered)
        self.assertIn("`dev/rust/` (2 more cards: a, b)", rendered)

    def test_full_hook_lifecycle_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "my-app"
            repo.mkdir()
            state_file = root / "mock-state.json"
            seed = {
                "decks": [
                    {"id": "d-user", "name": "user", "assistant": False, "project": False, "cards": 2},
                    {"id": "d-world", "name": "world", "assistant": False, "project": False, "cards": 1},
                    {"id": "d-proj", "name": "my-app", "assistant": False, "project": True, "cards": 2},
                ],
                "projects": [
                    {"id": "d-proj", "name": "my-app", "workspaces": ["app"], "private": True}
                ],
                "workspaces": [
                    {"name": "app", "root": str(repo), "read_only": False}
                ],
                "cards": {
                    "d-user:about": {
                        "deck": "d-user", "deck_name": "user", "path": "about",
                        "effective_rev": "rev-u1", "body": "User likes Rust.",
                        "view": "---\npinned: true\n---\nUser likes Rust.\n", "view_rev": "rev-u1",
                        "card": {"deck": "d-user", "path": "about", "description": "User profile", "pinned": True},
                    },
                    "d-user:ops/deploy": {
                        "deck": "d-user", "deck_name": "user", "path": "ops/deploy",
                        "effective_rev": "rev-d1", "body": "Run cargo test before deploy.",
                        "view": "---\ndescription: Deploy checklist\n---\nRun cargo test before deploy.\n",
                        "view_rev": "rev-d1",
                        "card": {"deck": "d-user", "path": "ops/deploy", "description": "Deploy checklist", "pinned": False},
                    },
                    "d-proj:about": {
                        "deck": "d-proj", "deck_name": "my-app", "path": "about",
                        "effective_rev": "rev-p1", "body": "Project overview.",
                        "view": "---\npinned: true\n---\nProject overview.\n", "view_rev": "rev-p1",
                        "card": {"deck": "d-proj", "path": "about", "description": "Project charter", "pinned": True},
                    },
                    "d-proj:dev/api": {
                        "deck": "d-proj", "deck_name": "my-app", "path": "dev/api",
                        "effective_rev": "rev-a1", "body": "API v1",
                        "view": "API v1\n", "view_rev": "rev-a1",
                        "card": {"deck": "d-proj", "path": "dev/api", "description": "API notes", "pinned": False},
                    },
                },
            }
            state_file.write_text(json.dumps(seed), encoding="utf-8")
            fake_bin = _write_fake_rumu_mem(root, state_file)

            cfg = hook.ResolvedConfig(
                config_path=None,
                rumu_mem_bin=fake_bin,
                rumu_mem_source="test",
                ws_url=None,
                rumu_home=None,
                token=None,
                sessions_dir=root / "sessions",
            )
            conv = "conv-py-1"

            # 1. SessionStart
            start_out = hook.handle_session_start(
                {"conversationId": conv, "workspacePaths": [str(repo)]}, cfg, root
            )
            msg = start_out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("User likes Rust.", msg)
            self.assertIn("Project overview.", msg)
            self.assertIn("`user/ops/deploy`", msg)

            # 2. No-op PreInvocation
            self.assertEqual(hook.handle_pre_invocation({"conversationId": conv}, cfg, root), {})

            # 3. PostToolUse records dev/api
            hook.handle_post_tool_use(
                {
                    "conversationId": conv,
                    "toolCall": {"name": "rumu_read_card", "args": {"deck": "my-app", "path": "dev/api"}},
                },
                cfg,
                root,
            )
            store = hook.StateStore(cfg.sessions_dir)
            saved = store.load(conv)
            assert saved is not None
            self.assertEqual(saved["seen"]["d-proj:dev/api"], "rev-a1")

            # 4. Edit pinned + non-pinned card and send matching prompt
            seed["cards"]["d-user:about"]["effective_rev"] = "rev-u2"
            seed["cards"]["d-user:about"]["body"] = "User loves Python hooks."
            seed["cards"]["d-proj:dev/api"]["effective_rev"] = "rev-a2"
            state_file.write_text(json.dumps(seed), encoding="utf-8")

            pre = hook.handle_pre_invocation(
                {"conversationId": conv, "lastUserInput": "How do we deploy?"}, cfg, root
            )
            steps = [s["systemMessage"]["systemMessage"] for s in pre["injectSteps"]]
            self.assertEqual(len(steps), 3)
            self.assertIn("Updated pinned card — supersedes rev rev-u1", steps[0])
            self.assertIn("User loves Python hooks.", steps[0])
            self.assertIn(
                "Card `my-app/dev/api` changed since last read (rev rev-a1 -> rev-a2)",
                steps[1],
            )
            self.assertIn("Potentially relevant `rumu` memory cards", steps[2])
            self.assertIn("- `user/ops/deploy`", steps[2])

            # 5. Same turn is deduped -> {}
            self.assertEqual(
                hook.handle_pre_invocation(
                    {"conversationId": conv, "lastUserInput": "How do we deploy?"}, cfg, root
                ),
                {},
            )

            # 6. Missing binary fails open to {}
            bad_cfg = hook.ResolvedConfig(
                config_path=None,
                rumu_mem_bin=root / "nonexistent-rumu-mem",
                rumu_mem_source="test",
                ws_url=None,
                rumu_home=None,
                token=None,
                sessions_dir=root / "sessions",
            )
            self.assertEqual(
                hook.handle_session_start({"conversationId": "offline"}, bad_cfg, root), {}
            )


if __name__ == "__main__":
    unittest.main()
