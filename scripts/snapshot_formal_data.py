from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path


def snapshot_formal_data(
    *,
    database_paths: list[Path],
    output_path: Path,
) -> dict[str, object]:
    entries = [_snapshot_database(Path(path).resolve()) for path in database_paths]
    payload: dict[str, object] = {
        "database_count": len(entries),
        "databases": entries,
    }
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _snapshot_database(path: Path) -> dict[str, object]:
    if not path.is_file():
        raise FileNotFoundError(f"正式数据库不存在：{path}")
    payload: dict[str, object] = {
        "path": str(path),
        "size": path.stat().st_size,
        "sha256": _sha256(path),
    }
    if path.suffix.lower() != ".sqlite3":
        return payload
    with sqlite3.connect(path) as connection:
        table_rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        table_counts = {
            str(name): int(connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            for (name,) in table_rows
        }
    payload["sqlite"] = {"table_counts": table_counts}
    return payload


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="生成正式数据库只读快照清单")
    parser.add_argument("--database", dest="databases", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = snapshot_formal_data(
        database_paths=args.databases,
        output_path=args.output,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
