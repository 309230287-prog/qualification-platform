import csv
import hashlib
import shutil
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas

from app.core.paths import ProjectPaths
from app.services import process_service
from app.services.input_source_state_service import (
    InputSourceState,
    MergedSourceType,
    load_current_input_source,
    save_current_input_source,
)
from app.services.process_service import (
    ProcessError,
    ProcessMode,
    generate_batch_name,
    process_qualifications,
    retry_failed_qualifications,
)
from app.services.stamp_retry_service import load_pending_stamp_retry
from app.services.stamp_service import StampFailure, StampFolderResult
from app.services.workspace_cleanup_service import clear_workspace
from app.services.workspace_import_service import (
    import_delivery_premerged_pdfs,
    import_premerged_pdfs,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_pdf(path: Path) -> None:
    document = canvas.Canvas(str(path), pagesize=(595.28, 841.89))
    document.setFont("Helvetica", 12)
    for y in range(640, 180, -28):
        document.drawString(72, y, "Qualification document body text " * 3)
    document.showPage()
    document.save()


def _write_stamp(path: Path) -> None:
    image = Image.new("RGBA", (80, 80), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((6, 6, 74, 74), fill=(200, 0, 0, 255))
    image.save(path)


def test_generate_batch_name_uses_timestamp_and_increments_existing_collision(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    now = datetime(2026, 7, 14, 20, 30, 45)

    first = generate_batch_name(paths, "广供检测章", now=now)
    assert first == "20260714_203045_资质整理"

    (paths.completed_archives / "合并完成" / first).mkdir(parents=True)
    second = generate_batch_name(paths, "广供检测章", now=now)
    assert second == "20260714_203045_资质整理_02"

    (paths.completed_archives / "已盖章的" / "广供检测章" / "20260714_203045_资质整理_02").mkdir(
        parents=True
    )
    third = generate_batch_name(paths, "广供检测章", now=now)
    assert third == "20260714_203045_资质整理_03"


def test_process_qualifications_merges_stamps_and_archives_without_mutating_source(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    source_dir = tmp_path / "incoming"
    product_dir = source_dir / "产品A"
    product_dir.mkdir(parents=True)
    source_pdf = product_dir / "检测报告.pdf"
    _write_pdf(source_pdf)
    source_sha256 = _sha256(source_pdf)
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)

    result = process_qualifications(
        paths,
        source_dir,
        stamp_png,
        mode=ProcessMode.SOURCE,
        batch_name="20260712_测试批次",
    )

    assert result.merged_count == 1
    assert result.stamped_count == 1
    assert result.archive_counts["normal"] == 1
    assert (
        result.archive_dir == paths.completed_archives / "已盖章的" / "stamp" / "20260712_测试批次"
    )
    assert result.merged_archive_dir == (
        paths.completed_archives / "合并完成" / "20260712_测试批次"
    )
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert (paths.stamped_documents / "产品A.pdf").is_file()
    assert (result.archive_dir / "产品A.pdf").is_file()
    assert (result.merged_archive_dir / "产品A.pdf").is_file()
    assert _sha256(source_pdf) == source_sha256


def test_process_qualifications_stamps_premerged_pdfs_and_creates_a_report(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_source = tmp_path / "past-merged"
    merged_source.mkdir()
    source_pdf = merged_source / "产品B.pdf"
    _write_pdf(source_pdf)
    source_sha256 = _sha256(source_pdf)
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)

    result = process_qualifications(
        paths,
        merged_source,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260712_已合并",
    )

    assert result.merged_count == 1
    assert result.stamped_count == 1
    assert result.report_path.parent == paths.reports
    assert result.report_path.is_file()
    assert (paths.stamped_documents / "产品B.pdf").is_file()
    assert result.archive_dir == paths.completed_archives / "已盖章的" / "stamp" / "20260712_已合并"
    assert result.merged_archive_dir == paths.completed_archives / "合并完成" / "20260712_已合并"
    assert (result.archive_dir / "产品B.pdf").is_file()
    assert (result.merged_archive_dir / "产品B.pdf").is_file()
    assert _sha256(source_pdf) == source_sha256


def test_process_qualifications_reuses_archived_merged_master_without_archiving_it_again(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    archived_batch = paths.completed_archives / "合并完成" / "20260710_历史母版"
    archived_batch.mkdir(parents=True)
    archived_pdf = archived_batch / "产品B.pdf"
    _write_pdf(archived_pdf)
    archived_sha256 = _sha256(archived_pdf)
    import_result = import_premerged_pdfs(paths, archived_batch)
    stamp_png = tmp_path / "new-stamp.png"
    _write_stamp(stamp_png)

    result = process_qualifications(
        paths,
        import_result.destination_directory,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260714_历史返工",
    )

    assert result.stamped_count == 1
    assert result.merged_archive_dir == archived_batch.resolve()
    assert not (paths.completed_archives / "合并完成" / "20260714_历史返工").exists()
    assert (
        paths.completed_archives / "已盖章的" / "new-stamp" / "20260714_历史返工" / "产品B.pdf"
    ).is_file()
    assert _sha256(archived_pdf) == archived_sha256


def test_delivery_restamp_across_archive_batches_does_not_duplicate_merged_archive(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    first_batch = paths.completed_archives / "合并完成" / "历史批次A"
    second_batch = paths.completed_archives / "合并完成" / "历史批次B"
    first_batch.mkdir(parents=True)
    second_batch.mkdir(parents=True)
    first_pdf = first_batch / "产品A.pdf"
    second_pdf = second_batch / "产品B.pdf"
    _write_pdf(first_pdf)
    _write_pdf(second_pdf)
    first_hash = _sha256(first_pdf)
    second_hash = _sha256(second_pdf)
    imported = import_delivery_premerged_pdfs(
        paths,
        [first_pdf, second_pdf],
        delivery_batch_id="DELIVERY-TEST",
    )
    stamp_png = tmp_path / "新检测章.png"
    _write_stamp(stamp_png)

    result = process_qualifications(
        paths,
        imported.destination_directory,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260724_订单换章",
    )

    assert result.delivery_batch_id == "DELIVERY-TEST"
    assert result.merged_source_files == {
        "产品A.pdf": first_pdf.resolve(),
        "产品B.pdf": second_pdf.resolve(),
    }
    assert not (paths.completed_archives / "合并完成" / "20260724_订单换章").exists()
    assert (result.archive_dir / "产品A.pdf").is_file()
    assert (result.archive_dir / "产品B.pdf").is_file()
    assert _sha256(first_pdf) == first_hash
    assert _sha256(second_pdf) == second_hash


def test_process_qualifications_reuses_first_archive_when_workspace_master_is_restamped(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    external_merged = tmp_path / "external-merged"
    external_merged.mkdir()
    _write_pdf(external_merged / "产品A.pdf")
    import_result = import_premerged_pdfs(paths, external_merged)
    first_stamp = tmp_path / "广供检测章.png"
    second_stamp = tmp_path / "招银检测章.png"
    _write_stamp(first_stamp)
    _write_stamp(second_stamp)

    first_result = process_qualifications(
        paths,
        import_result.destination_directory,
        first_stamp,
        mode=ProcessMode.MERGED,
        batch_name="20260714_首次归档",
    )
    second_result = process_qualifications(
        paths,
        import_result.destination_directory,
        second_stamp,
        mode=ProcessMode.MERGED,
        batch_name="20260714_换章返工",
    )

    assert first_result.merged_archive_dir == (
        paths.completed_archives / "合并完成" / "20260714_首次归档"
    )
    assert second_result.merged_archive_dir == first_result.merged_archive_dir.resolve()
    assert not (paths.completed_archives / "合并完成" / "20260714_换章返工").exists()
    assert (
        paths.completed_archives / "已盖章的" / "招银检测章" / "20260714_换章返工" / "产品A.pdf"
    ).is_file()


def test_merge_workspace_sources_generates_merged_pdfs_without_stamping(
    tmp_path: Path,
) -> None:
    from app.services.process_service import merge_workspace_sources

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    source_pdf = paths.original_documents / "产品A" / "检测报告.pdf"
    source_pdf.parent.mkdir(parents=True)
    _write_pdf(source_pdf)
    source_sha256 = _sha256(source_pdf)

    result = merge_workspace_sources(paths)

    assert result.merged_count == 1
    assert result.report_path.is_file()
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert not list(paths.stamped_documents.glob("*.pdf"))
    source_state = load_current_input_source(paths)
    assert source_state is not None
    assert source_state.source_type is MergedSourceType.WORKSPACE
    assert source_state.workspace_directory.resolve() == paths.merged_documents.resolve()
    assert _sha256(source_pdf) == source_sha256


def test_merge_workspace_sources_replaces_stale_archived_source_state(tmp_path: Path) -> None:
    from app.services.process_service import merge_workspace_sources

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    stale_archive = paths.completed_archives / "合并完成" / "旧批次"
    stale_archive.mkdir(parents=True)
    _write_pdf(stale_archive / "旧产品.pdf")
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.ARCHIVE,
            source_reference=stale_archive,
            workspace_directory=paths.merged_documents,
        ),
    )
    source_pdf = paths.original_documents / "新产品" / "检测报告.pdf"
    source_pdf.parent.mkdir(parents=True)
    _write_pdf(source_pdf)

    merge_workspace_sources(paths)

    source_state = load_current_input_source(paths)
    assert source_state is not None
    assert source_state.source_type is MergedSourceType.WORKSPACE
    assert source_state.source_reference.resolve() == paths.merged_documents.resolve()


def test_process_rejects_changed_workspace_when_reusing_historical_merged_archive(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    archived_batch = paths.completed_archives / "合并完成" / "20260710_历史母版"
    archived_batch.mkdir(parents=True)
    _write_pdf(archived_batch / "产品A.pdf")
    import_result = import_premerged_pdfs(paths, archived_batch)
    (import_result.destination_directory / "产品A.pdf").write_bytes(b"changed after import")
    stamp_png = tmp_path / "new-stamp.png"
    _write_stamp(stamp_png)

    with pytest.raises(ProcessError, match="历史合并归档文件内容不一致"):
        process_qualifications(
            paths,
            import_result.destination_directory,
            stamp_png,
            mode=ProcessMode.MERGED,
            batch_name="20260714_历史返工",
        )

    assert not list((paths.completed_archives / "已盖章的").rglob("*.pdf"))


def test_process_qualifications_reports_merge_stamp_and_archive_progress(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    source_dir = tmp_path / "incoming"
    product_dir = source_dir / "产品A"
    product_dir.mkdir(parents=True)
    _write_pdf(product_dir / "检测报告.pdf")
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)
    events: list[tuple[str, int, int, str, str]] = []

    process_qualifications(
        paths,
        source_dir,
        stamp_png,
        mode=ProcessMode.SOURCE,
        batch_name="20260712_进度测试",
        on_progress=events.append,
    )

    assert events[0] == ("merge", 0, 1, "产品A", "正在合并")
    assert ("stamp", 0, 1, "产品A.pdf", "正在盖章") in events
    assert events[-1] == ("archive", 1, 1, "", "归档完成")


def test_merge_workspace_sources_keeps_partial_result_when_any_product_fails(
    tmp_path: Path,
) -> None:
    from app.services.merge_result_state_service import load_current_merge_result
    from app.services.process_service import archive_current_merged_outputs, merge_workspace_sources

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    good_product = paths.original_documents / "产品A"
    bad_product = paths.original_documents / "产品B"
    good_product.mkdir(parents=True)
    bad_product.mkdir()
    _write_pdf(good_product / "检测报告.pdf")
    (bad_product / "损坏.pdf").write_bytes(b"not a PDF")

    result = merge_workspace_sources(paths)

    assert result.merged_count == 1
    assert result.failed_count == 1
    assert result.issues[0].product == "产品B"
    assert "损坏.pdf" in result.issues[0].path
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert not (paths.merged_documents / "产品B.pdf").exists()
    assert not list(paths.stamped_documents.glob("*.pdf"))
    state = load_current_merge_result(paths)
    assert state is not None
    assert state.merged_count == 1
    assert state.failed_count == 1
    assert state.issues[0]["product"] == "产品B"
    assert "损坏.pdf" in state.issues[0]["path"]

    archived = archive_current_merged_outputs(paths)

    assert archived.merged_count == 1
    assert (archived.merged_archive_dir / "产品A.pdf").is_file()


def test_retry_failed_workspace_merges_only_reprocesses_failed_products(tmp_path: Path) -> None:
    from app.services.process_service import merge_workspace_sources, retry_failed_workspace_merges

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    good_product = paths.original_documents / "产品A"
    bad_product = paths.original_documents / "产品B"
    good_product.mkdir(parents=True)
    bad_product.mkdir()
    _write_pdf(good_product / "检测报告.pdf")
    damaged = bad_product / "损坏.pdf"
    damaged.write_bytes(b"not a PDF")
    first = merge_workspace_sources(paths)
    good_output = paths.merged_documents / "产品A.pdf"
    good_hash = _sha256(good_output)
    damaged.unlink()
    _write_pdf(bad_product / "修复后.pdf")
    events: list[tuple[str, int, int, str, str]] = []

    retried = retry_failed_workspace_merges(paths, on_progress=events.append)

    assert retried.merged_count == 2
    assert retried.failed_count == 0
    assert retried.batch_name == first.batch_name
    assert _sha256(good_output) == good_hash
    assert (paths.merged_documents / "产品B.pdf").is_file()
    assert events[0] == ("merge", 0, 1, "产品B", "正在合并")
    assert all(event[3] != "产品A" for event in events)


def test_merge_workspace_sources_fails_when_no_product_succeeds(tmp_path: Path) -> None:
    from app.services.process_service import merge_workspace_sources

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    bad_product = paths.original_documents / "产品B"
    bad_product.mkdir(parents=True)
    (bad_product / "损坏.pdf").write_bytes(b"not a PDF")

    with pytest.raises(ProcessError, match="没有生成可合并的 PDF 文件"):
        merge_workspace_sources(paths)


def test_process_qualifications_stops_before_stamp_and_archive_when_merge_fails(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    source_dir = tmp_path / "incoming"
    good_product = source_dir / "产品A"
    bad_product = source_dir / "产品B"
    good_product.mkdir(parents=True)
    bad_product.mkdir()
    _write_pdf(good_product / "检测报告.pdf")
    (bad_product / "损坏.pdf").write_bytes(b"not a PDF")
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)

    with pytest.raises(ProcessError, match="已停止盖章和归档") as exc_info:
        process_qualifications(
            paths,
            source_dir,
            stamp_png,
            mode=ProcessMode.SOURCE,
            batch_name="20260713_失败测试",
        )

    assert "merge_report.csv" in str(exc_info.value)
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert not list(paths.stamped_documents.glob("*.pdf"))


def test_process_qualifications_passes_requested_width_to_stamp_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_source = tmp_path / "merged"
    merged_source.mkdir()
    source_pdf = merged_source / "产品A.pdf"
    _write_pdf(source_pdf)
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)
    captured: dict[str, float] = {}

    def fake_stamp_folder(
        folder: Path,
        selected_stamp: Path,
        output_dir: Path,
        *,
        stamp_width_mm: float,
        on_progress: object = None,
    ) -> StampFolderResult:
        captured["stamp_width_mm"] = stamp_width_mm
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / source_pdf.name
        shutil.copy2(source_pdf, destination)
        return StampFolderResult(succeeded=((source_pdf, destination),), failed=())

    monkeypatch.setattr(process_service, "stamp_folder_with_a4_normalization", fake_stamp_folder)

    process_qualifications(
        paths,
        merged_source,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260713_尺寸传递",
        stamp_width_mm=72,
    )

    assert captured["stamp_width_mm"] == 72


def test_process_qualifications_archives_successes_and_reports_stamp_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_source = tmp_path / "merged"
    merged_source.mkdir()
    good_pdf = merged_source / "产品A.pdf"
    failed_pdf = merged_source / "产品B.pdf"
    _write_pdf(good_pdf)
    _write_pdf(failed_pdf)
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)
    stale_report = paths.reports / "20260714_失败续跑_已合并文件报告.csv"
    stale_report.parent.mkdir(parents=True, exist_ok=True)
    stale_report.write_text("stale report", encoding="utf-8")

    def fake_stamp_folder(
        folder: Path,
        selected_stamp: Path,
        output_dir: Path,
        *,
        stamp_width_mm: float,
        on_progress: object = None,
    ) -> StampFolderResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / good_pdf.name
        shutil.copy2(good_pdf, destination)
        return StampFolderResult(
            succeeded=((good_pdf, destination),),
            failed=(StampFailure(failed_pdf, "未识别到可安全盖章的正文区域。"),),
        )

    monkeypatch.setattr(process_service, "stamp_folder_with_a4_normalization", fake_stamp_folder)

    result = process_qualifications(
        paths,
        merged_source,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260714_失败续跑",
    )

    assert result.stamped_count == 1
    assert result.failed_count == 1
    assert (result.archive_dir / "产品A.pdf").is_file()
    assert not (result.archive_dir / "产品B.pdf").exists()
    assert (result.merged_archive_dir / "产品A.pdf").is_file()
    assert (result.merged_archive_dir / "产品B.pdf").is_file()
    assert result.archive_counts["manual_action_required"] == 1
    with result.report_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert any(
        row["product"] == "产品B" and row["status"] == "failed" and "安全盖章" in row["error"]
        for row in rows
    )
    pending = load_pending_stamp_retry(paths)
    assert pending is not None
    assert pending.merged_archive_dir == result.merged_archive_dir.resolve()
    assert pending.stamp_name == "stamp"
    assert pending.stamp_width_mm == 55
    assert pending.failures[0].file_name == "产品B.pdf"
    assert pending.failures[0].product_name == "产品B"
    assert pending.failures[0].status == "failed"
    assert pending.failures[0].retry_count == 0
    assert pending.failures[0].first_failed_at
    assert pending.failures[0].last_failed_at == pending.failures[0].first_failed_at
    assert pending.stamp_png.is_file()


def test_retry_failure_metadata_keeps_first_time_and_increments_count() -> None:
    previous = process_service.RetryFailure(
        file_name="产品B.pdf",
        error="首次失败",
        product_name="产品B",
        retry_count=2,
        first_failed_at="2026-07-18T20:10:00",
        last_failed_at="2026-07-18T20:20:00",
    )

    updated = process_service._build_retry_failure(
        StampFailure(Path("产品B.pdf"), "再次未找到安全盖章位置"),
        failed_at="2026-07-18T20:30:00",
        previous=previous,
    )

    assert updated.product_name == "产品B"
    assert updated.error == "再次未找到安全盖章位置"
    assert updated.retry_count == 3
    assert updated.first_failed_at == "2026-07-18T20:10:00"
    assert updated.last_failed_at == "2026-07-18T20:30:00"


def test_process_reports_failed_when_no_pdf_can_be_stamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_source = paths.merged_documents
    failed_pdf = merged_source / "产品A.pdf"
    _write_pdf(failed_pdf)
    stamp_png = tmp_path / "广供检测章.png"
    _write_stamp(stamp_png)

    def fake_stamp_folder(*args: object, **kwargs: object) -> StampFolderResult:
        return StampFolderResult(
            succeeded=(),
            failed=(StampFailure(failed_pdf, "未识别到可安全盖章的正文区域。"),),
        )

    monkeypatch.setattr(process_service, "stamp_folder_with_a4_normalization", fake_stamp_folder)

    result = process_qualifications(
        paths,
        merged_source,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260718_全部失败",
    )

    assert result.completion_status == "failed"
    assert result.stamped_count == 0
    assert result.failed_count == 1
    assert result.merged_archive_dir.is_dir()
    assert not result.archive_dir.exists()
    assert load_pending_stamp_retry(paths) is not None


def test_process_reports_partial_completion_when_only_some_pdfs_are_stamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_source = paths.merged_documents
    good_pdf = merged_source / "产品A.pdf"
    failed_pdf = merged_source / "产品B.pdf"
    _write_pdf(good_pdf)
    _write_pdf(failed_pdf)
    stamp_png = tmp_path / "广供检测章.png"
    _write_stamp(stamp_png)

    def fake_stamp_folder(
        folder: Path, selected_stamp: Path, output_dir: Path, **kwargs: object
    ) -> StampFolderResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        stamped_pdf = output_dir / good_pdf.name
        shutil.copy2(good_pdf, stamped_pdf)
        return StampFolderResult(
            succeeded=((good_pdf, stamped_pdf),),
            failed=(StampFailure(failed_pdf, "盖章位置冲突。"),),
        )

    monkeypatch.setattr(process_service, "stamp_folder_with_a4_normalization", fake_stamp_folder)

    result = process_qualifications(
        paths,
        merged_source,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260718_部分完成",
    )

    assert result.completion_status == "partial"
    assert (result.archive_dir / good_pdf.name).is_file()
    assert not (result.archive_dir / failed_pdf.name).exists()


def test_retry_failed_qualifications_only_processes_failures_after_workspace_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_source = paths.merged_documents
    good_pdf = merged_source / "产品A.pdf"
    failed_pdf = merged_source / "产品B.pdf"
    _write_pdf(good_pdf)
    _write_pdf(failed_pdf)
    stamp_png = tmp_path / "广供检测章.png"
    _write_stamp(stamp_png)
    calls = 0

    def fake_stamp_folder(
        folder: Path,
        selected_stamp: Path,
        output_dir: Path,
        *,
        stamp_width_mm: float,
        on_progress: object = None,
    ) -> StampFolderResult:
        nonlocal calls
        calls += 1
        source_pdfs = sorted(folder.glob("*.pdf"))
        output_dir.mkdir(parents=True, exist_ok=True)
        if calls == 1:
            assert [path.name for path in source_pdfs] == ["产品A.pdf", "产品B.pdf"]
            destination = output_dir / good_pdf.name
            shutil.copy2(good_pdf, destination)
            return StampFolderResult(
                succeeded=((good_pdf, destination),),
                failed=(StampFailure(failed_pdf, "首次未找到安全盖章位置"),),
            )
        assert [path.name for path in source_pdfs] == ["产品B.pdf"]
        retry_source = source_pdfs[0]
        destination = output_dir / retry_source.name
        shutil.copy2(retry_source, destination)
        return StampFolderResult(succeeded=((retry_source, destination),), failed=())

    monkeypatch.setattr(process_service, "stamp_folder_with_a4_normalization", fake_stamp_folder)
    first = process_qualifications(
        paths,
        merged_source,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260714_部分完成",
        stamp_width_mm=65,
    )
    assert first.failed_count == 1
    clear_workspace(paths, archive_dir=None)
    stamp_png.unlink()

    retried = retry_failed_qualifications(paths)

    assert retried.stamped_count == 1
    assert retried.failed_count == 0
    assert retried.merged_archive_dir == first.merged_archive_dir.resolve()
    assert (retried.archive_dir / "产品B.pdf").is_file()
    assert not (retried.archive_dir / "产品A.pdf").exists()
    assert load_pending_stamp_retry(paths) is None
    assert list((paths.completed_archives / "合并完成").iterdir()) == [first.merged_archive_dir]


def test_archive_current_merged_outputs_reuses_remote_history_without_creating_new_merged_archive(
    tmp_path: Path,
) -> None:
    from app.core.repository_adapter import LocalRepositoryAdapter
    from app.services.process_service import archive_current_merged_outputs
    from app.services.remote_merged_import_service import import_remote_merged_archive_pdfs

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LocalRepositoryAdapter(remote_root)

    import_result = import_remote_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        ["合并完成/20260720_历史批次/产品A.pdf"],
    )

    result = archive_current_merged_outputs(paths)

    assert result.already_archived is True
    assert result.batch_name == "20260720_历史批次"
    assert result.merged_archive_dir == import_result.source_reference.resolve()
    assert not (paths.completed_archives / "合并完成" / "20260720_历史批次").exists()


def test_process_qualifications_rejects_unrelated_repository_cache_reference(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    workspace_pdf = paths.merged_documents / "产品B.pdf"
    _write_pdf(workspace_pdf)
    fake_reference = paths.system_data / "repository-cache" / "misc" / "snapshot-2"
    fake_reference.mkdir(parents=True)
    _write_pdf(fake_reference / workspace_pdf.name)
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.REMOTE_ARCHIVE,
            source_reference=fake_reference,
            workspace_directory=paths.merged_documents,
        ),
    )
    stamp_png = tmp_path / "new-stamp.png"
    _write_stamp(stamp_png)

    with pytest.raises(ProcessError, match="不属于当前工作区归档"):
        process_qualifications(
            paths,
            paths.merged_documents,
            stamp_png,
            mode=ProcessMode.MERGED,
            batch_name="20260720_非法返工",
        )


def test_archive_current_merged_outputs_rejects_unrelated_repository_cache_reference(
    tmp_path: Path,
) -> None:
    from app.services.process_service import archive_current_merged_outputs

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    workspace_pdf = paths.merged_documents / "产品A.pdf"
    _write_pdf(workspace_pdf)
    fake_reference = paths.system_data / "repository-cache" / "misc" / "snapshot-1"
    fake_reference.mkdir(parents=True)
    _write_pdf(fake_reference / workspace_pdf.name)
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.REMOTE_ARCHIVE,
            source_reference=fake_reference,
            workspace_directory=paths.merged_documents,
        ),
    )

    with pytest.raises(ProcessError, match="不属于当前工作区归档"):
        archive_current_merged_outputs(paths)


def test_process_qualifications_reuses_remote_history_without_creating_new_merged_archive(
    tmp_path: Path,
) -> None:
    from app.core.repository_adapter import LocalRepositoryAdapter
    from app.services.remote_merged_import_service import import_remote_merged_archive_pdfs

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    archived_pdf = batch_dir / "产品B.pdf"
    _write_pdf(archived_pdf)
    archived_sha256 = _sha256(archived_pdf)
    adapter = LocalRepositoryAdapter(remote_root)
    import_result = import_remote_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        ["合并完成/20260720_历史批次/产品B.pdf"],
    )
    stamp_png = tmp_path / "new-stamp.png"
    _write_stamp(stamp_png)

    result = process_qualifications(
        paths,
        import_result.destination_directory,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260720_远端返工",
    )

    assert result.stamped_count == 1
    assert result.merged_archive_dir == import_result.source_reference.resolve()
    assert not (paths.completed_archives / "合并完成" / "20260720_远端返工").exists()
    assert (
        paths.completed_archives / "已盖章的" / "new-stamp" / "20260720_远端返工" / "产品B.pdf"
    ).is_file()
    assert _sha256(archived_pdf) == archived_sha256


def test_archive_current_merged_outputs_reuses_lan_history_without_new_merged_archive(
    tmp_path: Path,
) -> None:
    from app.core.repository_adapter import LanFileRepositoryAdapter
    from app.services.process_service import archive_current_merged_outputs
    from app.services.remote_merged_import_service import import_lan_merged_archive_pdfs

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    remote_root = tmp_path / "lan-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LanFileRepositoryAdapter(remote_root)

    import_result = import_lan_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        ["合并完成/20260720_历史批次/产品A.pdf"],
    )

    result = archive_current_merged_outputs(paths)

    assert result.already_archived is True
    assert result.batch_name == "20260720_历史批次"
    assert result.merged_archive_dir == import_result.source_reference.resolve()
    assert not (paths.completed_archives / "合并完成" / "20260720_历史批次").exists()


def test_process_qualifications_reuses_lan_remote_history_without_creating_new_merged_archive(
    tmp_path: Path,
) -> None:
    from app.core.repository_adapter import LanFileRepositoryAdapter
    from app.services.remote_merged_import_service import import_lan_merged_archive_pdfs

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    remote_root = tmp_path / "lan-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    archived_pdf = batch_dir / "产品B.pdf"
    _write_pdf(archived_pdf)
    archived_sha256 = _sha256(archived_pdf)
    adapter = LanFileRepositoryAdapter(remote_root)
    import_result = import_lan_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        ["合并完成/20260720_历史批次/产品B.pdf"],
    )
    stamp_png = tmp_path / "new-stamp.png"
    _write_stamp(stamp_png)

    result = process_qualifications(
        paths,
        import_result.destination_directory,
        stamp_png,
        mode=ProcessMode.MERGED,
        batch_name="20260720_LAN返工",
    )

    assert result.stamped_count == 1
    assert result.merged_archive_dir == import_result.source_reference.resolve()
    assert not (paths.completed_archives / "合并完成" / "20260720_LAN返工").exists()
    assert (
        paths.completed_archives / "已盖章的" / "new-stamp" / "20260720_LAN返工" / "产品B.pdf"
    ).is_file()
    assert _sha256(archived_pdf) == archived_sha256
