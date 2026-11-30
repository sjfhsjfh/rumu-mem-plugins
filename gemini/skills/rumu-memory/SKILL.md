---
name: rumu-memory
description: Inspect, search, and read cards and revision history from a running rumu memory server via the read-only rumu_* MCP tools. Use when looking up user preferences, project conventions, architectural decisions, folded catalog directories, or past card versions stored in rumu.
---

# Rumu Memory (Read-Only)

Use this skill when the user asks about information stored in `rumu` memory or when you need context from `rumu` decks beyond the cards injected automatically at session start and on user prompts.

## Available Tools

All `rumu_*` tools are read-only and accept either a deck's display **name** (e.g. `user`, `world`, or a project name) or its UUID **id**:

1. `rumu_list_decks`
   - Lists every deck (`id`, `name`, `kind`, `cards`, `description`) and every project deck with its mounted workspace names and roots.
   - Call this first if you are unsure which deck holds a topic or want to see available project decks.
2. `rumu_list_cards(deck, prefix?)`
   - Lists cards in `deck`, optionally filtered to a directory `prefix` (useful for inspecting **folded directories** shown in a deck's catalog).
3. `rumu_search_cards(query, deck?, limit?)`
   - Runs `rumu`'s ranked BM25F search across `keywords`, path, description, and body.
   - Omit `deck` to search across all decks, or pass `deck` to scope to one deck.
4. `rumu_read_card(deck, path)`
   - Fetches the full card `view`, `view_rev`, metadata (`pinned`, `keywords`, `linked`), and `target_view` if the card is a link.
   - Reading a card also records its revision for the session so later edits trigger an update notice automatically.
5. `rumu_card_history(deck, path)`
   - Lists git commits touching the card, newest first (`commit`, `short`, `author`, `at`, `subject`, `session`).
6. `rumu_card_version(deck, path, commit)`
   - Shows the card's snapshot at `commit` along with unified diff hunks relative to its previous version.

## Guidelines

- Check already-injected pinned cards, catalogs, and recall notes before issuing redundant reads.
- When an update notice reports that a card changed (`rev <old> -> <new>`), call `rumu_read_card` if the card still matters to the current task.
- Prefer `rumu_search_cards` for topical lookups and `rumu_list_cards` with a `prefix` when browsing a folded catalog directory.
- Do not attempt to edit or create cards through this plugin; it is strictly read-only.
