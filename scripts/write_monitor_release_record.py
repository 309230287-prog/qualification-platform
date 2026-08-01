from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def write_monitor_release_record(
    *,
    release_candidate_report_path: Path,
    output_path: Path,
    previous_mode: str,
    current_mode: str,
    rollback_verified: bool,
    legacy_database_path: Path | None = None,
    v2_database_path: Path | None = None,
    model_manifest_path: Path | None = None,
    operator: str = "codex",
) -> dict[str, object]:
    candidate_report = json.loads(Path(release_candidate_report_path).read_text(encoding="utf-8"))
    payload: dict[str, object] = {
        "operator": operator,
        "candidate_sha256": candidate_report.get("candidate_sha256"),
        "rollback_verified": rollback_verified,
        "monitor_engine": {
            "previous": previous_mode,
            "current": current_mode,
        },
        "artifacts": {
            "legacy_database": _artifact_summary(legacy_database_path),
            "v2_database": _artifact_summary(v2_database_path),
            "model_manifest": _artifact_summary(model_manifest_path),
        },
    }
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _artifact_summary(path: Path | None) -> dict[str, object] | None:
    if path is None:
        return None
    target = Path(path).resolve()
    if not target.is_file():
        raise FileNotFoundError(f"发布记录依赖文件不存在：{target}")
    return {
        "path": str(target),
        "size": target.stat().st_size,
        "sha256": _sha256(target),
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="写入 0.1.21 监控发布记录")
    parser.add_argument("--candidate-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--previous-mode", required=True)
    parser.add_argument("--current-mode", required=True)
    parser.add_argument("--rollback-verified", action="store_true")
    parser.add_argument("--legacy-database", type=Path, default=None)
    parser.add_argument("--v2-database", type=Path, default=None)
    parser.add_argument("--model-manifest", type=Path, default=None)
    parser.add_argument("--operator", default="codex")
    args = parser.parse_args()
    result = write_monitor_release_record(
        release_candidate_report_path=args.candidate_report,
        output_path=args.output,
        previous_mode=args.previous_mode,
        current_mode=args.current_mode,
        rollback_verified=args.rollback_verified,
        legacy_database_path=args.legacy_database,
        v2_database_path=args.v2_database,
        model_manifest_path=args.model_manifest,
        operator=args.operator,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
