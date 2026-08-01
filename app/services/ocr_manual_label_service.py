from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ManualLabelSummary:
    assigned_samples: int
    assigned_pages: int
    reviewed_samples: int
    reviewed_pages: int
    certificate_types: tuple[str, ...]


def validate_manual_labels(path: Path) -> ManualLabelSummary:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or int(payload.get("schema_version", -1)) != 1:
        raise ValueError("人工标注文件 schema_version 不兼容。")
    groups = payload.get("groups")
    if not isinstance(groups, dict):
        raise ValueError("人工标注文件缺少 groups。")

    assigned_samples = 0
    assigned_pages = 0
    reviewed_samples = 0
    reviewed_pages = 0
    certificate_types: set[str] = set()
    sample_ids: set[str] = set()
    for group in groups.values():
        if not isinstance(group, dict) or not isinstance(group.get("samples"), list):
            raise ValueError("人工标注分组的 samples 格式错误。")
        for raw_sample in group["samples"]:
            sample_id = _required_text(raw_sample, "sample_id", "未知样本")
            if sample_id in sample_ids:
                raise ValueError(f"sample_id 重复：{sample_id}")
            sample_ids.add(sample_id)
            _validate_sha256(raw_sample.get("sha256"), sample_id)
            status = _required_text(raw_sample, "ground_truth_status", sample_id)
            if status == "pending_manual_review":
                continue
            if status not in {"page_ranges_reviewed", "reviewed"}:
                raise ValueError(f"{sample_id} 的 ground_truth_status 不受支持。")
            page_count = raw_sample.get("pdf_page_count")
            if not isinstance(page_count, int) or page_count < 1:
                raise ValueError(f"{sample_id} 的 pdf_page_count 格式错误。")
            assignments = raw_sample.get("page_or_region_assignments")
            if not isinstance(assignments, list) or not assignments:
                raise ValueError(f"{sample_id} 缺少页段标注。")
            covered_pages: set[int] = set()
            assigned_types: set[str] = set()
            assigned_instance_types: dict[str, str] = {}
            for assignment in assignments:
                if not isinstance(assignment, dict):
                    raise ValueError(f"{sample_id} 的页段标注必须是JSON对象。")
                page_start = assignment.get("page_start")
                page_end = assignment.get("page_end")
                if (
                    not isinstance(page_start, int)
                    or not isinstance(page_end, int)
                    or page_start < 1
                    or page_end < page_start
                    or page_end > page_count
                ):
                    raise ValueError(f"{sample_id} 的页段范围错误。")
                certificate_type = _required_text(
                    assignment, "certificate_type", sample_id
                )
                _required_text(assignment, "document_part", sample_id)
                if status == "reviewed":
                    instance_id = _required_text(
                        assignment, "certificate_instance_id", sample_id
                    )
                    previous_type = assigned_instance_types.setdefault(
                        instance_id, certificate_type
                    )
                    if previous_type != certificate_type:
                        raise ValueError(
                            f"{sample_id} 的 {instance_id} 证件类型前后不一致。"
                        )
                pages = set(range(page_start, page_end + 1))
                if covered_pages & pages:
                    raise ValueError(f"{sample_id} 存在页码重复标注。")
                covered_pages.update(pages)
                assigned_types.add(certificate_type)
            missing_pages = sorted(set(range(1, page_count + 1)) - covered_pages)
            if missing_pages:
                raise ValueError(f"{sample_id} 存在未覆盖页码：{missing_pages}")
            expected_types = raw_sample.get("expected_certificate_types")
            if not isinstance(expected_types, list) or {
                str(value).strip() for value in expected_types
            } != assigned_types:
                raise ValueError(f"{sample_id} 的证件类型汇总与页段标注不一致。")
            if not _required_text(raw_sample, "reviewed_by", sample_id):
                raise ValueError(f"{sample_id} 缺少 reviewed_by。")
            if not _required_text(raw_sample, "reviewed_at", sample_id):
                raise ValueError(f"{sample_id} 缺少 reviewed_at。")
            if status == "reviewed":
                _validate_certificate_instances(
                    raw_sample.get("certificate_instances"),
                    sample_id=sample_id,
                    assigned_instance_types=assigned_instance_types,
                )
            assigned_samples += 1
            assigned_pages += page_count
            if status == "reviewed":
                reviewed_samples += 1
                reviewed_pages += page_count
            certificate_types.update(assigned_types)

    return ManualLabelSummary(
        assigned_samples=assigned_samples,
        assigned_pages=assigned_pages,
        reviewed_samples=reviewed_samples,
        reviewed_pages=reviewed_pages,
        certificate_types=tuple(sorted(certificate_types)),
    )


def _required_text(payload: Any, key: str, sample_id: str) -> str:
    if not isinstance(payload, dict):
        raise ValueError(f"{sample_id} 的样本格式错误。")
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{sample_id} 的 {key} 格式错误。")
    return value.strip()


def _validate_sha256(value: Any, sample_id: str) -> None:
    text = str(value or "").strip().lower()
    if len(text) != 64 or any(character not in "0123456789abcdef" for character in text):
        raise ValueError(f"{sample_id} 的 sha256 格式错误。")


def _validate_certificate_instances(
    value: Any,
    *,
    sample_id: str,
    assigned_instance_types: dict[str, str],
) -> None:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{sample_id} 缺少证件真值。")
    truth_instance_types: dict[str, str] = {}
    for instance in value:
        instance_id = _required_text(instance, "certificate_instance_id", sample_id)
        if instance_id in truth_instance_types:
            raise ValueError(f"{sample_id} 的证件真值编号重复：{instance_id}")
        certificate_type = _required_text(instance, "certificate_type", sample_id)
        truth_instance_types[instance_id] = certificate_type
        _validate_optional_text_mapping(
            instance.get("expected_fields"),
            sample_id=sample_id,
            field_name=f"{instance_id}.expected_fields",
        )
        _validate_optional_text_mapping(
            instance.get("expected_company_roles"),
            sample_id=sample_id,
            field_name=f"{instance_id}.expected_company_roles",
        )
        if not isinstance(instance.get("should_remain_pending"), bool):
            raise ValueError(
                f"{sample_id} 的 {instance_id}.should_remain_pending 格式错误。"
            )

    missing_truth = sorted(set(assigned_instance_types) - set(truth_instance_types))
    if missing_truth:
        raise ValueError(f"{sample_id} 的 {missing_truth[0]} 缺少证件真值。")
    unused_truth = sorted(set(truth_instance_types) - set(assigned_instance_types))
    if unused_truth:
        raise ValueError(f"{sample_id} 的 {unused_truth[0]} 没有对应页段。")
    for instance_id, assigned_type in assigned_instance_types.items():
        if truth_instance_types[instance_id] != assigned_type:
            raise ValueError(f"{sample_id} 的 {instance_id} 证件类型不一致。")


def _validate_optional_text_mapping(
    value: Any,
    *,
    sample_id: str,
    field_name: str,
) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{sample_id} 的 {field_name} 必须是JSON对象。")
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key.strip()
            or (item is not None and not isinstance(item, str))
        ):
            raise ValueError(f"{sample_id} 的 {field_name} 格式错误。")
