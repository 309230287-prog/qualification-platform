from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import fitz
from PIL import Image, ImageDraw

from app.services.ocr_evidence_replay_service import ReadOnlyOcrEvidenceRepository


@dataclass(frozen=True)
class AnnotationPacketResult:
    output_directory: Path
    manifest_path: Path
    sample_count: int
    page_count: int


def create_annotation_packets(
    *,
    sample_plan_path: Path,
    ledger_snapshot: Path,
    project_root: Path,
    output_directory: Path,
    groups: tuple[str, ...] = ("problem_analysis", "regression"),
    pages_per_sheet: int = 12,
) -> AnnotationPacketResult:
    output = Path(output_directory).resolve()
    if output.exists():
        raise FileExistsError(f"标注包目录已存在：{output}")
    if pages_per_sheet < 1 or pages_per_sheet > 24:
        raise ValueError("pages_per_sheet 必须在 1 到 24 之间。")

    plan = json.loads(Path(sample_plan_path).read_text(encoding="utf-8"))
    root = Path(project_root).resolve()
    selected: list[tuple[str, dict[str, Any], Path]] = []
    for group_name in groups:
        group = plan.get("groups", {}).get(group_name)
        if not isinstance(group, dict):
            raise ValueError(f"样本计划中不存在分组：{group_name}")
        if bool(group.get("sealed")):
            raise ValueError(f"封存组不得生成标注包：{group_name}")
        for sample in group.get("samples", []):
            source = _safe_source_path(root, str(sample["relative_path"]))
            actual_hash = _sha256(source)
            expected_hash = str(sample["sha256"]).lower()
            if actual_hash != expected_hash:
                raise ValueError(
                    f"{sample['sample_id']} 的 PDF SHA-256不一致，停止生成标注包。"
                )
            selected.append((group_name, sample, source))

    dataset = ReadOnlyOcrEvidenceRepository(Path(ledger_snapshot)).load_dataset()
    pages_by_version = _pages_by_version(dataset.pages)
    output.mkdir(parents=True, exist_ok=False)
    manifest_samples = []
    total_pages = 0
    for group_name, sample, source in selected:
        sample_id = _safe_sample_id(str(sample["sample_id"]))
        packet_directory = output / group_name / sample_id
        packet_directory.mkdir(parents=True, exist_ok=False)
        evidence_pages = pages_by_version.get(str(sample["document_version_id"]), [])
        with fitz.open(source) as document:
            pdf_page_count = document.page_count
            contact_sheets = _render_contact_sheets(
                document,
                packet_directory,
                pages_per_sheet=pages_per_sheet,
            )
        if _sha256(source) != str(sample["sha256"]).lower():
            raise RuntimeError(f"生成标注包期间源 PDF 发生变化：{source}")
        evidence_payload = {
            "schema_version": 1,
            "baseline_id": plan.get("baseline_id"),
            "group": group_name,
            "sample_id": sample_id,
            "document_version_id": sample["document_version_id"],
            "source_pdf": str(source),
            "relative_path": sample["relative_path"],
            "sha256": sample["sha256"],
            "pdf_page_count": pdf_page_count,
            "evidence_page_count": len(evidence_pages),
            "pages": [_page_payload(page) for page in evidence_pages],
            "contact_sheets": contact_sheets,
        }
        evidence_path = packet_directory / "evidence.json"
        _write_json(evidence_path, evidence_payload)
        total_pages += pdf_page_count
        manifest_samples.append(
            {
                "group": group_name,
                "sample_id": sample_id,
                "relative_path": sample["relative_path"],
                "sha256": sample["sha256"],
                "pdf_page_count": pdf_page_count,
                "evidence_page_count": len(evidence_pages),
                "packet_directory": packet_directory.relative_to(output).as_posix(),
                "contact_sheets": contact_sheets,
            }
        )

    manifest_path = output / "annotation-packets.json"
    _write_json(
        manifest_path,
        {
            "schema_version": 1,
            "baseline_id": plan.get("baseline_id"),
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "groups": list(groups),
            "sample_count": len(selected),
            "page_count": total_pages,
            "contains_sensitive_ocr_text": True,
            "storage_scope": "local_only",
            "samples": manifest_samples,
        },
    )
    return AnnotationPacketResult(
        output_directory=output,
        manifest_path=manifest_path,
        sample_count=len(selected),
        page_count=total_pages,
    )


def _render_contact_sheets(
    document: fitz.Document,
    packet_directory: Path,
    *,
    pages_per_sheet: int,
) -> list[str]:
    columns = 3
    cell_width = 260
    cell_height = 360
    contact_names = []
    for first_page in range(0, document.page_count, pages_per_sheet):
        page_indexes = list(
            range(first_page, min(first_page + pages_per_sheet, document.page_count))
        )
        rows = (len(page_indexes) + columns - 1) // columns
        sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), "white")
        draw = ImageDraw.Draw(sheet)
        for position, page_index in enumerate(page_indexes):
            page = document.load_page(page_index)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(0.45, 0.45), alpha=False)
            thumbnail = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            thumbnail.thumbnail((cell_width - 16, cell_height - 36))
            column = position % columns
            row = position // columns
            x = column * cell_width + (cell_width - thumbnail.width) // 2
            y = row * cell_height + 26
            sheet.paste(thumbnail, (x, y))
            draw.text(
                (column * cell_width + 8, row * cell_height + 7),
                f"PAGE {page_index + 1}",
                fill="black",
            )
        name = f"contact-{first_page // pages_per_sheet + 1:03d}.png"
        sheet.save(packet_directory / name, format="PNG", optimize=True)
        contact_names.append(name)
    return contact_names


def _pages_by_version(pages) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}
    for page in pages:
        result.setdefault(page.document_version_id, []).append(page)
    return result


def _page_payload(page) -> dict[str, Any]:
    return {
        "page_number": page.page_number,
        "evidences": [
            {
                "extraction_id": item.extraction_id,
                "source_type": item.source_type,
                "source_version": item.source_version,
                "preprocessing_profile": item.preprocessing_profile,
                "raw_text": item.raw_text,
                "layout_json": item.layout_json,
                "confidence": item.confidence,
            }
            for item in page.evidences
        ],
    }


def _safe_source_path(root: Path, relative_path: str) -> Path:
    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("样本 PDF 必须使用工作区内安全相对路径。")
    source = (root / relative).resolve()
    try:
        source.relative_to(root)
    except ValueError as exc:
        raise ValueError("样本 PDF 路径超出工作区。") from exc
    if not source.is_file():
        raise FileNotFoundError(f"样本 PDF 不存在：{source}")
    return source


def _safe_sample_id(value: str) -> str:
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    if not value or any(character not in allowed for character in value):
        raise ValueError(f"不安全的 sample_id：{value}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
