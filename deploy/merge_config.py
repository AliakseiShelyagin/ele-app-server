"""Add keys that are new in the repository's config.json to an installed config.json.

Existing values (local edits, super-user changes) are never overwritten; only missing
keys are added, recursively. Used by install.sh when updating an installation.

    python merge_config.py <repo config.json> <installed config.json>
"""
import json
import sys
from pathlib import Path


def merge(defaults: dict, current: dict) -> list[str]:
    added = []
    for key, value in defaults.items():
        if key not in current:
            current[key] = value
            added.append(key)
        elif isinstance(value, dict) and isinstance(current[key], dict):
            added += [f"{key}.{k}" for k in merge(value, current[key])]
    return added


def main() -> None:
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    defaults = json.loads(src.read_text(encoding="utf-8"))
    current = json.loads(dst.read_text(encoding="utf-8"))
    added = merge(defaults, current)
    if added:
        dst.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"config.json: added {len(added)} new key(s)" + (f": {', '.join(added)}" if added else ""))


if __name__ == "__main__":
    main()
