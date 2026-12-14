"""The category list (categories.yaml) and which categories count as income, housing, transfer or investing."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

CATEGORIES_PATH = Path(__file__).resolve().parent.parent / "categories.yaml"
UNCATEGORIZED = "Uncategorized"  # display label for a NULL category; never stored
GROUPS = ("income", "housing", "transfer", "investing")


@dataclass(frozen=True)
class Categories:
    names: tuple[str, ...]
    income: frozenset[str]
    housing: frozenset[str]
    transfer: frozenset[str]
    investing: frozenset[str]


def load_yaml(text: str):
    """yaml.safe_load, with libyaml's C parser when it's there: rules.yaml loads in 1ms, not 10ms,
    and the pages load the YAML files on every rerun."""
    return yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def load_categories(path: Path | None = None) -> Categories:
    path = path or CATEGORIES_PATH
    data = load_yaml(path.read_text(encoding="utf-8")) or {}
    names = tuple(str(n) for n in data.get("categories") or [])

    dupes = sorted(n for n, k in Counter(names).items() if k > 1)
    if dupes:
        raise ValueError(f"{path.name}: listed more than once: {', '.join(dupes)}")

    groups = {}
    for group in GROUPS:
        members = frozenset(str(n) for n in data.get(group) or [])
        unknown = sorted(members - set(names))
        if unknown:
            raise ValueError(f"{path.name}: {group} lists {', '.join(unknown)}, which isn't in categories")
        groups[group] = members
    return Categories(names, **groups)
