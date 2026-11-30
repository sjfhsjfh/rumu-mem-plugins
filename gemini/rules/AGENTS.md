# Rumu Memory Integration (Read-Only)

This session is connected to a local `rumu` memory server in **read-only** mode. Cards are curated markdown memory notes organized into decks (such as `user`, `world`, and any project deck matched to the active workspace).

## Automatically Injected Context

- **Session start**: Mounted decks, their pinned cards (in full), and per-deck card catalogs are injected automatically as a system message. Folded directories in a catalog list additional cards not shown in full.
- **Prompt recall**: When your user sends a new message, relevant cards from mounted decks may be surfaced automatically (by default as concise summaries with snippets; call `rumu_read_card` if you need the full card, or if full-body recall is enabled do not re-read a card that was already injected unless an update notice says it changed).
- **Card update notices**:
  - If a pinned card changes (or a new card is pinned) while the conversation is active, its updated text is injected automatically.
  - If a non-pinned card you already saw changes or is deleted, a one-line notice is injected. Re-read it with `rumu_read_card` if it is still relevant.

## Read-Only MCP Tools

Use the `rumu_*` tools whenever you need memory beyond what was injected:

- `rumu_list_decks` — List all decks, card counts, descriptions, and projects with their mounted workspaces.
- `rumu_list_cards` — List cards in a deck (accepts deck name or id, optional path `prefix`), including folded directories.
- `rumu_read_card` — Read a card's full markdown view (and link target view, if it is a link card).
- `rumu_search_cards` — Full-text BM25 search across all decks or a specific deck.
- `rumu_card_history` — View the git commit history of a card.
- `rumu_card_version` — Inspect a specific historical commit of a card along with its unified diff hunks.

This integration is strictly read-only: do not claim to have modified or saved `rumu` cards.
