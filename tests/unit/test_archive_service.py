import csv
import hashlib
from pathlib import Path

import pytest

import app.services.archive_service as archive_service
from app.services.archive_service import (
    MERGED_DIR,
    REPORT_DIR,
    STAMPED_DIR,
    archive_merged_outputs,
    archive_processed_outputs,
)

BATCH_NAME = "20260712_资质整理"
STAMP_NAME = "广供检测章"
NORMAL_STATUS = "normal"
REVIEW_REQUIRED_STATUS = "review_required"
MANUAL_ACTION_REQUIRED_STATUS = "manual_action_required"


def _write_report(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["product", "file", "status", "pages", "error"])
        writer.writeheader()
        writer.writerows(rows)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _archive_root(tmp_path: Path) -> Path:
    return tmp_path / "归档" / "已完成文件"


def test_archive_merged_outputs_creates_only_the_merged_batch(tmp_path: Path) -> None:
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    (merged_dir / "产品A.pdf").write_bytes(b"merged A")
    (merged_dir / "产品B.pdf").write_bytes(b"merged B")

    result = archive_merged_outputs(
        merged_dir,
        _archive_root(tmp_path),
        batch_name=BATCH_NAME,
    )

    assert result.merged_count == 2
    assert result.merged_archive_dir == _archive_root(tmp_path) / MERGED_DIR / BATCH_NAME
    assert (result.merged_archive_dir / "产品A.pdf").read_bytes() == b"merged A"
    assert (result.merged_archive_dir / "产品B.pdf").read_bytes() == b"merged B"
    assert not (_archive_root(tmp_path) / STAMPED_DIR).exists()
    assert not (_archive_root(tmp_path) / REPORT_DIR).exists()


def test_archive_merged_outputs_rejects_an_empty_source(tmp_path: Path) -> None:
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()

    with pytest.raises(ValueError, match="没有可归档的 PDF"):
        archive_merged_outputs(
            merged_dir,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
        )


def test_archive_merged_outputs_rejects_existing_batch_without_overwriting(
    tmp_path: Path,
) -> None:
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    (merged_dir / "产品A.pdf").write_bytes(b"new merged A")
    existing = _archive_root(tmp_path) / MERGED_DIR / BATCH_NAME / "产品A.pdf"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old merged A")

    with pytest.raises(FileExistsError, match="已存在"):
        archive_merged_outputs(
            merged_dir,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
        )

    assert existing.read_bytes() == b"old merged A"


def test_archive_merged_outputs_rolls_back_when_publication_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    (merged_dir / "产品A.pdf").write_bytes(b"merged A")
    (merged_dir / "产品B.pdf").write_bytes(b"merged B")
    original_publish = archive_service._publish_staged_file
    published_count = 0

    def fail_on_second_file(staged_path: Path, target: Path) -> None:
        nonlocal published_count
        published_count += 1
        if published_count == 2:
            raise OSError("simulated merged archive failure")
        original_publish(staged_path, target)

    monkeypatch.setattr(archive_service, "_publish_staged_file", fail_on_second_file)

    with pytest.raises(OSError, match="simulated merged archive failure"):
        archive_merged_outputs(
            merged_dir,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
        )

    archive_root = _archive_root(tmp_path)
    assert not archive_root.exists() or not any(archive_root.rglob("*"))


def test_archive_merged_outputs_rejects_silent_incomplete_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    source_pdf = merged_dir / "产品A.pdf"
    source_pdf.write_bytes(b"merged A")

    monkeypatch.setattr(archive_service, "_publish_staged_file", lambda *args: None)

    with pytest.raises(OSError, match="归档复验失败"):
        archive_merged_outputs(
            merged_dir,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
        )

    assert source_pdf.read_bytes() == b"merged A"
    archive_root = _archive_root(tmp_path)
    assert not archive_root.exists() or not any(archive_root.rglob("*"))


def test_publish_staged_file_creates_final_file_inside_target_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = tmp_path / "staging" / "产品A.pdf"
    target = tmp_path / "archive" / "产品A.pdf"
    staged.parent.mkdir()
    staged.write_bytes(b"merged A")
    original_rename = archive_service.os.rename

    def reject_cross_directory_rename(source: Path, destination: Path) -> None:
        source_path = Path(source)
        destination_path = Path(destination)
        if source_path.parent != destination_path.parent:
            raise PermissionError("cross-directory ACL inheritance failure")
        original_rename(source_path, destination_path)

    monkeypatch.setattr(archive_service.os, "rename", reject_cross_directory_rename)

    archive_service._publish_staged_file(staged, target)

    assert target.read_bytes() == b"merged A"


def test_archive_processed_outputs_uses_output_type_then_batch_directory_structure(
    tmp_path: Path,
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    stamped_pdf = stamped_dir / "产品A.pdf"
    stamped_pdf.write_bytes(b"stamped PDF")
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    merged_pdf = merged_dir / "产品A.pdf"
    merged_pdf.write_bytes(b"merged PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [{"product": "产品A", "file": "source.pdf", "status": "pdf", "pages": "1", "error": ""}],
    )

    result = archive_processed_outputs(
        stamped_dir,
        report_csv,
        _archive_root(tmp_path),
        batch_name=BATCH_NAME,
        stamp_name=STAMP_NAME,
        merged_dir=merged_dir,
    )

    assert result.merged_archive_dir == _archive_root(tmp_path) / MERGED_DIR / BATCH_NAME
    assert (
        result.stamped_archive_dir
        == _archive_root(tmp_path) / STAMPED_DIR / STAMP_NAME / BATCH_NAME
    )
    assert (
        result.report_archive_dir == _archive_root(tmp_path) / REPORT_DIR / STAMP_NAME / BATCH_NAME
    )
    assert (result.merged_archive_dir / merged_pdf.name).read_bytes() == merged_pdf.read_bytes()
    assert (result.stamped_archive_dir / stamped_pdf.name).read_bytes() == stamped_pdf.read_bytes()
    assert (result.report_archive_dir / report_csv.name).read_bytes() == report_csv.read_bytes()


@pytest.mark.parametrize(
    "status",
    ["pdf-empty-password", "pdf-rebuilt-poppler", "pdf-blank-check-skipped", "image"],
)
def test_archive_processed_outputs_keeps_review_status_in_report_but_not_path(
    tmp_path: Path, status: str
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    source_pdf = stamped_dir / "repaired.pdf"
    source_pdf.write_bytes(b"stamped repaired PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [
            {
                "product": "repaired",
                "file": "source.pdf",
                "status": status,
                "pages": "1",
                "error": "",
            }
        ],
    )

    result = archive_processed_outputs(
        stamped_dir,
        report_csv,
        _archive_root(tmp_path),
        batch_name=BATCH_NAME,
        stamp_name=STAMP_NAME,
    )

    assert result.counts == {
        NORMAL_STATUS: 0,
        REVIEW_REQUIRED_STATUS: 1,
        MANUAL_ACTION_REQUIRED_STATUS: 0,
    }
    assert (result.stamped_archive_dir / source_pdf.name).read_bytes() == source_pdf.read_bytes()
    assert not (_archive_root(tmp_path) / "01_正常完成").exists()
    assert not (_archive_root(tmp_path) / "02_自动修复完成_需抽查").exists()
    assert not (_archive_root(tmp_path) / "03_失败待处理").exists()


def test_archive_processed_outputs_records_missing_and_failed_files_in_summary(
    tmp_path: Path,
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    normal_source = stamped_dir / "normal.pdf"
    normal_source.write_bytes(b"normal stamped PDF")
    failed_source = stamped_dir / "failed.pdf"
    failed_source.write_bytes(b"failed stamped PDF")
    normal_sha256 = _sha256(normal_source)
    failed_sha256 = _sha256(failed_source)
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [
            {
                "product": "normal",
                "file": "normal-source.pdf",
                "status": "pdf",
                "pages": "1",
                "error": "",
            },
            {
                "product": "failed",
                "file": "failed-source.pdf",
                "status": "failed",
                "pages": "",
                "error": "bad",
            },
            {
                "product": "missing",
                "file": "missing-source.pdf",
                "status": "pdf",
                "pages": "1",
                "error": "",
            },
        ],
    )

    result = archive_processed_outputs(
        stamped_dir,
        report_csv,
        _archive_root(tmp_path),
        batch_name=BATCH_NAME,
        stamp_name=STAMP_NAME,
    )

    assert result.counts == {
        NORMAL_STATUS: 1,
        REVIEW_REQUIRED_STATUS: 0,
        MANUAL_ACTION_REQUIRED_STATUS: 2,
    }
    assert (result.stamped_archive_dir / normal_source.name).is_file()
    assert (result.stamped_archive_dir / failed_source.name).is_file()
    assert not (result.stamped_archive_dir / "missing.pdf").exists()
    assert _sha256(normal_source) == normal_sha256
    assert _sha256(failed_source) == failed_sha256
    with (result.report_archive_dir / "archive_summary.csv").open(
        encoding="utf-8-sig", newline=""
    ) as handle:
        summary = list(csv.DictReader(handle))
    assert [(row["product"], row["quality_status"]) for row in summary] == [
        ("failed", MANUAL_ACTION_REQUIRED_STATUS),
        ("missing", MANUAL_ACTION_REQUIRED_STATUS),
        ("normal", NORMAL_STATUS),
    ]


def test_archive_processed_outputs_rejects_existing_batch_target_without_overwriting(
    tmp_path: Path,
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    source_pdf = stamped_dir / "product.pdf"
    source_pdf.write_bytes(b"new stamped PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [{"product": "product", "file": "source.pdf", "status": "pdf", "pages": "1", "error": ""}],
    )
    existing_target = (
        _archive_root(tmp_path) / STAMPED_DIR / STAMP_NAME / BATCH_NAME / source_pdf.name
    )
    existing_target.parent.mkdir(parents=True)
    existing_target.write_bytes(b"existing archive PDF")

    with pytest.raises(FileExistsError):
        archive_processed_outputs(
            stamped_dir,
            report_csv,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
            stamp_name=STAMP_NAME,
        )

    assert existing_target.read_bytes() == b"existing archive PDF"
    assert source_pdf.read_bytes() == b"new stamped PDF"


@pytest.mark.parametrize("status", ["unknown", ""])
def test_archive_processed_outputs_keeps_unknown_status_output_and_marks_it_failed(
    tmp_path: Path, status: str
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    source_pdf = stamped_dir / "unclassified.pdf"
    source_pdf.write_bytes(b"stamped PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [
            {
                "product": "unclassified",
                "file": "source.pdf",
                "status": status,
                "pages": "1",
                "error": "",
            }
        ],
    )

    result = archive_processed_outputs(
        stamped_dir,
        report_csv,
        _archive_root(tmp_path),
        batch_name=BATCH_NAME,
        stamp_name=STAMP_NAME,
    )

    assert result.counts == {
        NORMAL_STATUS: 0,
        REVIEW_REQUIRED_STATUS: 0,
        MANUAL_ACTION_REQUIRED_STATUS: 1,
    }
    assert (result.stamped_archive_dir / source_pdf.name).is_file()


def test_archive_processed_outputs_rolls_back_all_outputs_when_report_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    source_pdf = stamped_dir / "product.pdf"
    source_pdf.write_bytes(b"stamped PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [{"product": "product", "file": "source.pdf", "status": "pdf", "pages": "1", "error": ""}],
    )
    archive_root = _archive_root(tmp_path)
    original_copy = archive_service._copy_without_overwrite

    def fail_after_copy(source: Path, target: Path) -> None:
        original_copy(source, target)
        if target.name == report_csv.name:
            raise OSError("simulated report copy failure")

    monkeypatch.setattr(archive_service, "_copy_without_overwrite", fail_after_copy)

    with pytest.raises(OSError, match="simulated report copy failure"):
        archive_processed_outputs(
            stamped_dir, report_csv, archive_root, batch_name=BATCH_NAME, stamp_name=STAMP_NAME
        )

    assert not archive_root.exists() or not any(archive_root.rglob("*"))


def test_archive_processed_outputs_rejects_silent_incomplete_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    stamped_pdf = stamped_dir / "产品A.pdf"
    stamped_pdf.write_bytes(b"stamped PDF")
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    merged_pdf = merged_dir / "产品A.pdf"
    merged_pdf.write_bytes(b"merged PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [{"product": "产品A", "file": "source.pdf", "status": "pdf", "pages": "1", "error": ""}],
    )

    monkeypatch.setattr(archive_service, "_publish_staged_file", lambda *args: None)

    with pytest.raises(OSError, match="归档复验失败"):
        archive_processed_outputs(
            stamped_dir,
            report_csv,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
            stamp_name=STAMP_NAME,
            merged_dir=merged_dir,
        )

    assert stamped_pdf.read_bytes() == b"stamped PDF"
    assert merged_pdf.read_bytes() == b"merged PDF"
    archive_root = _archive_root(tmp_path)
    assert not archive_root.exists() or not any(archive_root.rglob("*"))


def test_archive_processed_outputs_reuses_identical_merged_batch_for_another_stamp(
    tmp_path: Path,
) -> None:
    archive_root = _archive_root(tmp_path)
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    (merged_dir / "产品A.pdf").write_bytes(b"same merged PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [{"product": "产品A", "file": "source.pdf", "status": "pdf", "pages": "1", "error": ""}],
    )

    first_stamped = tmp_path / "first-stamped"
    first_stamped.mkdir()
    (first_stamped / "产品A.pdf").write_bytes(b"stamp A")
    archive_processed_outputs(
        first_stamped,
        report_csv,
        archive_root,
        batch_name=BATCH_NAME,
        stamp_name="广供检测章",
        merged_dir=merged_dir,
    )

    second_stamped = tmp_path / "second-stamped"
    second_stamped.mkdir()
    (second_stamped / "产品A.pdf").write_bytes(b"stamp B")
    second = archive_processed_outputs(
        second_stamped,
        report_csv,
        archive_root,
        batch_name=BATCH_NAME,
        stamp_name="招银检测章",
        merged_dir=merged_dir,
    )

    assert (archive_root / MERGED_DIR / BATCH_NAME / "产品A.pdf").read_bytes() == b"same merged PDF"
    assert (
        archive_root / STAMPED_DIR / "广供检测章" / BATCH_NAME / "产品A.pdf"
    ).read_bytes() == b"stamp A"
    assert (second.stamped_archive_dir / "产品A.pdf").read_bytes() == b"stamp B"


def test_archive_processed_outputs_rejects_different_merged_content_for_existing_batch(
    tmp_path: Path,
) -> None:
    archive_root = _archive_root(tmp_path)
    existing_merged = archive_root / MERGED_DIR / BATCH_NAME / "产品A.pdf"
    existing_merged.parent.mkdir(parents=True)
    existing_merged.write_bytes(b"old merged PDF")
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    (merged_dir / "产品A.pdf").write_bytes(b"changed merged PDF")
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    (stamped_dir / "产品A.pdf").write_bytes(b"new stamped PDF")
    report_csv = tmp_path / "merge_report.csv"
    _write_report(
        report_csv,
        [{"product": "产品A", "file": "source.pdf", "status": "pdf", "pages": "1", "error": ""}],
    )

    with pytest.raises(FileExistsError, match="合并归档"):
        archive_processed_outputs(
            stamped_dir,
            report_csv,
            archive_root,
            batch_name=BATCH_NAME,
            stamp_name="招银检测章",
            merged_dir=merged_dir,
        )

    assert existing_merged.read_bytes() == b"old merged PDF"
    assert not (archive_root / STAMPED_DIR / "招银检测章").exists()


@pytest.mark.parametrize("stamp_name", ["", ".", "..", "a/b", "a\\b"])
def test_archive_processed_outputs_rejects_invalid_stamp_name(
    tmp_path: Path, stamp_name: str
) -> None:
    stamped_dir = tmp_path / "stamped"
    stamped_dir.mkdir()
    report_csv = tmp_path / "merge_report.csv"
    _write_report(report_csv, [])

    with pytest.raises(ValueError, match="stamp name"):
        archive_processed_outputs(
            stamped_dir,
            report_csv,
            _archive_root(tmp_path),
            batch_name=BATCH_NAME,
            stamp_name=stamp_name,
        )
