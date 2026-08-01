from __future__ import annotations

import argparse
import json
from pathlib import Path


def build_monitor_release_candidate_report(
    *,
    release_manifest_path: Path,
    acceptance_gate_path: Path,
    migration_report_path: Path,
    output_path: Path,
) -> dict[str, object]:
    release_manifest = json.loads(Path(release_manifest_path).read_text(encoding="utf-8"))
    acceptance_gate = json.loads(Path(acceptance_gate_path).read_text(encoding="utf-8"))
    migration_report = json.loads(Path(migration_report_path).read_text(encoding="utf-8"))

    failed_checks: list[str] = []
    if release_manifest.get("verification") != "passed":
        failed_checks.append("release_manifest_verification")
    if acceptance_gate.get("decision") != "pass":
        failed_checks.append("acceptance_gate")
    if migration_report.get("status") != "completed":
        failed_checks.append("migration_report")

    payload: dict[str, object] = {
        "ready_for_user_confirmation": not failed_checks,
        "failed_checks": failed_checks,
        "candidate_sha256": str(release_manifest["installer"]["sha256"]),
        "release_manifest": release_manifest,
        "acceptance_gate": {
            "decision": acceptance_gate.get("decision"),
            "failed_checks": acceptance_gate.get("failed_checks", []),
        },
        "migration_report": {
            "status": migration_report.get("status"),
            "destination": migration_report.get("destination", {}),
        },
    }
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="汇总 0.1.21 正式候选安装包验收结果")
    parser.add_argument("--release-manifest", type=Path, required=True)
    parser.add_argument("--acceptance-gate", type=Path, required=True)
    parser.add_argument("--migration-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = build_monitor_release_candidate_report(
        release_manifest_path=args.release_manifest,
        acceptance_gate_path=args.acceptance_gate,
        migration_report_path=args.migration_report,
        output_path=args.output,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
