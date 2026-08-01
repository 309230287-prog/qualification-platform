from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from pypdf import PdfReader


def build_history_batch_plan(
    *,
    source_root: Path,
    output_path: Path,
    batch_size: int = 100,
) -> dict[str, object]:
    root = Path(source_root).resolve()
    if batch_size <= 0:
        raise ValueError("batch_size 必须大于 0。")
    if not root.is_dir():
        raise FileNotFoundError(f"历史归档目录不存在：{root}")

    files = sorted(path for path in root.rglob("*.pdf") if path.is_file())
    entries = [
        {
            "relative_path": path.relative_to(root).as_posix(),
            "sha256": _sha256(path),
            "file_size": path.stat().st_size,
            "page_count": len(PdfReader(str(path)).pages),
        }
        for path in files
    ]
    batches: list[dict[str, object]] = []
    for index in range(0, len(entries), batch_size):
        chunk = entries[index : index + batch_size]
        serialized = json.dumps(chunk, ensure_ascii=False, sort_keys=True).encode("utf-8")
        input_hash = hashlib.sha256(serialized).hexdigest()
        batch_no = len(batches) + 1
        batches.append(
            {
                "batch_id": f"HIST-{batch_no:04d}",
                "idempotency_key": f"history-{input_hash[:16]}",
                "input_list_sha256": input_hash,
                "start_index": index + 1,
                "end_index": index + len(chunk),
                "pdf_count": len(chunk),
                "files": chunk,
            }
        )
    payload: dict[str, object] = {
        "source_root": str(root),
        "total_pdf_count": len(entries),
        "batch_size": batch_size,
        "batches": batches,
    }
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="规划 0.1.21 历史归档分批处理清单")
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    result = build_history_batch_plan(
        source_root=args.source_root,
        output_path=args.output,
        batch_size=args.batch_size,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
