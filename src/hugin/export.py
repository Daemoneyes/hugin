"""Plain-text Markdown + JSONL on-demand archive export for Hugin."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hugin.store import BoardStore


def export_board(store: BoardStore, out_dir: Path | str) -> list[Path]:
    """Export human-readable Markdown cards + JSONL audit log."""
    out = Path(out_dir)
    cards_dir = out / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    all_events: list[dict[str, Any]] = []
    for card in store.list_cards(include_archived=True):
        entries = store.list_timeline(card.id)
        model_info = f" | **Model**: `{card.model_override}`" if card.model_override else ""
        md_lines = [
            f"# {card.id}: {card.title}",
            "",
            f"- **Status**: `{card.status.value}`",
            f"- **Priority**: `{card.priority.value}`",
            f"- **Preset**: `{card.preset}`{model_info} | **Prompt**: `{card.inject_prompt}` | **Isolation**: `{card.isolation}`",
            f"- **Origin**: `{card.origin}` (`trust={card.trust.value}`)",
            "",
            "## Timeline",
        ]
        for entry in entries:
            md_lines.append(f"- [{entry.kind}] **{entry.actor}** (`trust={entry.trust.value}`): {entry.text}")
            all_events.append(entry.to_dict())
        card_path = cards_dir / f"{card.id}.md"
        card_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        written.append(card_path)
    jsonl_path = out / "events.jsonl"
    jsonl_path.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in all_events) + ("\n" if all_events else ""),
        encoding="utf-8",
    )
    written.append(jsonl_path)
    return written
