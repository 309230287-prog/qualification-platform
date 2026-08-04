from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

ACCEPTANCE_GROUPS = frozenset({"problem_analysis", "regression", "holdout"})
MANIFEST_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class AcceptanceSample:
    sample_id: str
    relative_path: str
    sha256: str
    expected_certificate_types: tuple[str, ...]
    expected_fields: dict[str, str | None]
    expected_statuses: dict[str, str]
    notes: str | None = None


@dataclass(frozen=True)
class AcceptanceManifest:
    schema_version: int
    group: str
    frozen_at: str
    samples: tuple[AcceptanceSample, ...]


def load_acceptance_manifest(path: Path) -> AcceptanceManifest:
    source = Path(path)
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("验收样本清单必须是JSON对象。")
    if int(payload.get("schema_version", -1)) != MANIFEST_SCHEMA_VERSION:
        raise ValueError("验收样本清单 schema_version 不兼容。")
    group = str(payload.get("group") or "")
    if group not in ACCEPTANCE_GROUPS:
        raise ValueError(f"不支持的验收样本组：{group}")
    frozen_at = str(payload.get("frozen_at") or "").strip()
    if not frozen_at:
        raise ValueError("验收样本清单缺少 frozen_at。")
    raw_samples = payload.get("samples")
    if not isinstance(raw_samples, list):
        raise ValueError("验收样本清单 samples 必须是数组。")

    samples: list[AcceptanceSample] = []
    sample_ids: set[str] = set()
    for index, raw_sample in enumerate(raw_samples, start=1):
        sample = _parse_sample(raw_sample, index=index)
        if sample.sample_id in sample_ids:
            raise ValueError(f"sample_id 重复：{sample.sample_id}")
        sample_ids.add(sample.sample_id)
        samples.append(sample)
    return AcceptanceManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        group=group,
        frozen_at=frozen_at,
        samples=tuple(samples),
    )


def _parse_sample(raw_sample: Any, *, index: int) -> AcceptanceSample:
    if not isinstance(raw_sample, dict):
        raise ValueError(f"第{index}条样本必须是JSON对象。")
    sample_id = str(raw_sample.get("sample_id") or "").strip()
    if not sample_id:
        raise ValueError(f"第{index}条样本缺少 sample_id。")
    relative_path = _validate_relative_path(raw_sample.get("relative_path"), sample_id)
    sha256 = _validate_sha256(raw_sample.get("sha256"), sample_id)
    certificate_types = raw_sample.get("expected_certificate_types")
    if not isinstance(certificate_types, list) or not all(
        isinstance(value, str) and value.strip() for value in certificate_types
    ):
        raise ValueError(f"{sample_id} 的 expected_certificate_types 格式错误。")
    expected_fields = _string_mapping(
        raw_sample.get("expected_fields", {}),
        sample_id=sample_id,
        field_name="expected_fields",
        allow_none=True,
    )
    expected_statuses = _string_mapping(
        raw_sample.get("expected_statuses", {}),
        sample_id=sample_id,
        field_name="expected_statuses",
        allow_none=False,
    )
    notes = raw_sample.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValueError(f"{sample_id} 的 notes 必须是字符串。")
    return AcceptanceSample(
        sample_id=sample_id,
        relative_path=relative_path,
        sha256=sha256,
        expected_certificate_types=tuple(value.strip() for value in certificate_types),
        expected_fields=expected_fields,
        expected_statuses=expected_statuses,
        notes=notes,
    )


def _validate_relative_path(value: Any, sample_id: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    path = PurePosixPath(text)
    if (
        not text
        or Path(text).is_absolute()
        or path.is_absolute()
        or path.parts[0].endswith(":")
        or ".." in path.parts
    ):
        raise ValueError(f"{sample_id} 的 relative_path 必须是安全的相对路径。")
    return path.as_posix()


def _validate_sha256(value: Any, sample_id: str) -> str:
    text = str(value or "").strip().lower()
    if len(text) != 64 or any(character not in "0123456789abcdef" for character in text):
        raise ValueError(f"{sample_id} 的 sha256 格式错误。")
    return text


def _string_mapping(
    value: Any,
    *,
    sample_id: str,
    field_name: str,
    allow_none: bool,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{sample_id} 的 {field_name} 必须是JSON对象。")
    result: dict[str, Any] = {}
    for key, item in value.items():
        valid_value = isinstance(item, str) or (allow_none and item is None)
        if not isinstance(key, str) or not key.strip() or not valid_value:
            raise ValueError(f"{sample_id} 的 {field_name} 格式错误。")
        result[key.strip()] = item
    return result
