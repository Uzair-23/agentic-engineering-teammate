"""Optional YAML frontmatter loader bridge (requires optional pyyaml extra)."""

from __future__ import annotations

from typing import Any


def load_yaml_frontmatter(yaml_block: str) -> dict[str, Any]:
    """Parse a YAML frontmatter block using PyYAML."""
    import yaml  # type: ignore[import-untyped]

    loaded = yaml.safe_load(yaml_block)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("Frontmatter must parse to a mapping")
    return dict(loaded)
