import json
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen import canvas

import app.services.product_merge_service as product_merge_service
from app.core.paths import ProjectPaths
from app.services.workspace_import_service import (
    WorkspaceImportError,
    import_premerged_pdfs,
    import_selected_premerged_pdfs,
    import_source_directory,
)


def _write_visible_pdf(path: Path, *, width: float, height: float) -> None:
    document = canvas.Canvas(str(path), pagesize=(width, height))
    document.setFillColorRGB(0, 0, 0)
    document.rect(36, 36, 72, 72, fill=1, stroke=0)
    document.showPage()
    document.save()


def test_import_source_directory_copies_product_folders_into_workspace_without_mutating_source(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "external-source"
    product_a = source_root / "产品A"
    product_b = source_root / "产品B"
    (product_a / "nested").mkdir(parents=True)
    product_b.mkdir(parents=True)
    source_pdf = product_a / "nested" / "检测报告.pdf"
    source_pdf.write_bytes(b"source-pdf")
    (product_a / "说明.txt").write_text("keep source complete", encoding="utf-8")
    (product_b / "营业执照.png").write_bytes(b"source-image")

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    result = import_source_directory(paths, source_root)

    assert result.destination_directory == paths.original_documents
    assert result.product_count == 2
    assert result.file_count == 3
    imported_pdf = paths.original_documents / "产品A" / "nested" / "检测报告.pdf"
    assert imported_pdf.read_bytes() == b"source-pdf"
    assert (paths.original_documents / "产品A" / "说明.txt").read_text(encoding="utf-8") == (
        "keep source complete"
    )
    assert (paths.original_documents / "产品B" / "营业执照.png").read_bytes() == b"source-image"
    assert source_pdf.read_bytes() == b"source-pdf"
    assert not any(path.is_symlink() for path in paths.original_documents.rglob("*"))


def test_import_source_directory_skips_cloud_drive_control_artifacts(tmp_path: Path) -> None:
    source_root = tmp_path / "external-source"
    product = source_root / "产品A"
    (product / ".Temp").mkdir(parents=True)
    (product / ".Temp" / "cloud.lock").write_bytes(b"control")
    (product / ".WeDrive").write_bytes(b"cloud-marker")
    (product / "检测报告.pdf").write_bytes(b"source-pdf")

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    result = import_source_directory(paths, source_root)

    imported_product = paths.original_documents / "产品A"
    assert result.file_count == 1
    assert (imported_product / "检测报告.pdf").read_bytes() == b"source-pdf"
    assert not (imported_product / ".Temp").exists()
    assert not (imported_product / ".WeDrive").exists()
    assert (product / ".Temp" / "cloud.lock").read_bytes() == b"control"
    assert (product / ".WeDrive").read_bytes() == b"cloud-marker"


def test_import_source_directory_rejects_nonempty_workspace_destination(tmp_path: Path) -> None:
    source_root = tmp_path / "external-source"
    (source_root / "产品A").mkdir(parents=True)
    (source_root / "产品A" / "检测报告.pdf").write_bytes(b"source-pdf")

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    existing_file = paths.original_documents / "existing.pdf"
    existing_file.write_bytes(b"existing")

    with pytest.raises(WorkspaceImportError, match="原始资质文档"):
        import_source_directory(paths, source_root)

    assert existing_file.read_bytes() == b"existing"
    assert (source_root / "产品A" / "检测报告.pdf").read_bytes() == b"source-pdf"


def test_import_premerged_pdfs_copies_only_pdfs_into_workspace_without_mutating_source(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "external-merged"
    source_root.mkdir()
    source_a = source_root / "产品A.pdf"
    source_b = source_root / "产品B.PDF"
    _write_visible_pdf(source_a, width=501, height=842)
    _write_visible_pdf(source_b, width=700, height=842)
    source_a_bytes = source_a.read_bytes()
    source_b_bytes = source_b.read_bytes()
    (source_root / "说明.txt").write_text("not a pdf", encoding="utf-8")

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    result = import_premerged_pdfs(paths, source_root)

    assert result.destination_directory == paths.merged_documents
    assert result.file_count == 2
    assert result.source_type == "external_merged"
    assert result.source_reference == source_root.resolve()
    imported_a = PdfReader(paths.merged_documents / "产品A.pdf")
    imported_b = PdfReader(paths.merged_documents / "产品B.PDF")
    try:
        assert float(imported_a.pages[0].mediabox.width) == pytest.approx(595.275590551, abs=0.01)
        assert float(imported_a.pages[0].mediabox.height) == pytest.approx(841.88976378, abs=0.01)
        assert float(imported_b.pages[0].mediabox.width) == pytest.approx(595.275590551, abs=0.01)
        assert float(imported_b.pages[0].mediabox.height) == pytest.approx(841.88976378, abs=0.01)
    finally:
        imported_a.close()
        imported_b.close()
    assert not (paths.merged_documents / "说明.txt").exists()
    assert source_a.read_bytes() == source_a_bytes
    assert source_b.read_bytes() == source_b_bytes

    state = json.loads(
        (paths.system_data / "config" / "current-input-source.json").read_text(encoding="utf-8")
    )
    assert state == {
        "source_type": "external_merged",
        "source_reference": str(source_root.resolve()),
        "workspace_directory": str(paths.merged_documents),
    }


def test_import_premerged_pdfs_aborts_entire_batch_when_any_pdf_preprocess_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root = tmp_path / "external-merged"
    source_root.mkdir()
    source_a = source_root / "产品A.pdf"
    source_b = source_root / "产品B.pdf"
    source_a.write_bytes(b"pdf-a")
    source_b.write_bytes(b"pdf-b")

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    def fake_preprocess(source_file: Path, target_file: Path) -> None:
        if source_file.name == "产品B.pdf":
            raise RuntimeError("模拟预处理失败")
        target_file.write_bytes(source_file.read_bytes())

    monkeypatch.setattr(
        "app.services.workspace_import_service.preprocess_merged_pdf",
        fake_preprocess,
    )

    with pytest.raises(WorkspaceImportError, match="PDF 预处理失败：产品B.pdf"):
        import_premerged_pdfs(paths, source_root)

    assert not any(paths.merged_documents.iterdir())
    assert source_a.read_bytes() == b"pdf-a"
    assert source_b.read_bytes() == b"pdf-b"


def test_import_external_landscape_premerged_pdf_converts_it_to_portrait_a4(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "external-landscape"
    source_root.mkdir()
    source_pdf = source_root / "横版资质.pdf"
    _write_visible_pdf(source_pdf, width=842, height=595)
    source_bytes = source_pdf.read_bytes()

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    import_premerged_pdfs(paths, source_root)

    imported = PdfReader(paths.merged_documents / source_pdf.name)
    try:
        page = imported.pages[0]
        assert float(page.mediabox.width) == pytest.approx(595.275590551, abs=0.01)
        assert float(page.mediabox.height) == pytest.approx(841.88976378, abs=0.01)
        assert page.rotation == 0
    finally:
        imported.close()
    assert source_pdf.read_bytes() == source_bytes


def test_import_external_premerged_pdf_removes_confirmed_blank_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root = tmp_path / "external-merged"
    source_root.mkdir()
    source_pdf = source_root / "产品A.pdf"
    document = canvas.Canvas(str(source_pdf), pagesize=(501, 842))
    for _ in range(2):
        document.rect(36, 36, 72, 72, fill=1, stroke=0)
        document.showPage()
    document.save()
    source_bytes = source_pdf.read_bytes()

    visible_page = Image.new("RGB", (501, 842), "white")
    visible_page.putpixel((100, 100), (0, 0, 0))
    blank_page = Image.new("RGB", (501, 842), "white")
    monkeypatch.setattr(
        product_merge_service,
        "_render_pdf_pages_for_blank_detection",
        lambda *_: [visible_page, blank_page],
    )

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    result = import_premerged_pdfs(paths, source_root)

    imported = PdfReader(paths.merged_documents / "产品A.pdf")
    try:
        assert len(imported.pages) == 1
        assert float(imported.pages[0].mediabox.width) == pytest.approx(595.275590551, abs=0.01)
    finally:
        imported.close()
    assert result.file_count == 1
    assert source_pdf.read_bytes() == source_bytes


def test_import_premerged_pdfs_uses_current_workspace_merged_directory_without_copying(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    existing_pdf = paths.merged_documents / "产品A.pdf"
    existing_pdf.write_bytes(b"workspace-pdf")
    (paths.merged_documents / "说明.txt").write_text("ignore", encoding="utf-8")

    result = import_premerged_pdfs(paths, paths.merged_documents)

    assert result.source_directory == paths.merged_documents.resolve()
    assert result.destination_directory == paths.merged_documents
    assert result.product_count == 1
    assert result.file_count == 1
    assert result.using_workspace_files is True
    assert existing_pdf.read_bytes() == b"workspace-pdf"

    assert result.source_type == "workspace_merged"
    assert result.source_reference == paths.merged_documents.resolve()


def test_import_premerged_pdfs_still_rejects_other_directory_inside_workspace(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    internal_source = paths.resolve_relative("内部资料")
    internal_source.mkdir()
    (internal_source / "产品A.pdf").write_bytes(b"pdf")

    with pytest.raises(WorkspaceImportError, match="工作区内部"):
        import_premerged_pdfs(paths, internal_source)


def test_import_rejects_source_path_inside_current_workspace(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    source_inside_workspace = paths.resolve_relative("外部资料")
    (source_inside_workspace / "产品A").mkdir(parents=True)
    (source_inside_workspace / "产品A" / "检测报告.pdf").write_bytes(b"source-pdf")

    with pytest.raises(WorkspaceImportError, match="工作区内部"):
        import_source_directory(paths, source_inside_workspace)

    assert not any(paths.original_documents.iterdir())


def test_import_premerged_pdfs_copies_archived_batch_back_into_workspace(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    archived_batch = paths.completed_archives / "合并完成" / "20260714_返工"
    archived_batch.mkdir(parents=True)
    archived_pdf = archived_batch / "产品A.pdf"
    archived_pdf.write_bytes(b"archived-pdf")

    result = import_premerged_pdfs(paths, archived_batch)

    assert result.using_workspace_files is False
    assert result.file_count == 1
    assert (paths.merged_documents / "产品A.pdf").read_bytes() == b"archived-pdf"
    assert archived_pdf.read_bytes() == b"archived-pdf"
    assert result.source_type == "archive_merged"
    assert result.source_reference == archived_batch.resolve()
    state = json.loads(
        (paths.system_data / "config" / "current-input-source.json").read_text(encoding="utf-8")
    )
    assert state["source_type"] == "archive_merged"
    assert state["source_reference"] == str(archived_batch.resolve())


def test_import_premerged_pdfs_rejects_archived_stamped_outputs(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    stamped_batch = paths.completed_archives / "已盖章的" / "旧印章" / "20260714_旧批次"
    stamped_batch.mkdir(parents=True)
    (stamped_batch / "产品A.pdf").write_bytes(b"already-stamped")

    with pytest.raises(WorkspaceImportError, match="合并完成"):
        import_premerged_pdfs(paths, stamped_batch)

    assert not any(paths.merged_documents.iterdir())


def test_import_selected_premerged_pdfs_stages_only_selected_files_for_phase2_handoff(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    archived_batch = paths.completed_archives / "合并完成" / "20260717_返工"
    archived_batch.mkdir(parents=True)
    selected_a = archived_batch / "产品A.pdf"
    selected_b = archived_batch / "产品B.pdf"
    skipped_c = archived_batch / "产品C.pdf"
    selected_a.write_bytes(b"a")
    selected_b.write_bytes(b"b")
    skipped_c.write_bytes(b"c")
    (paths.merged_documents / "当前流程.pdf").write_bytes(b"keep-workspace")

    result = import_selected_premerged_pdfs(paths, [selected_a, selected_b])

    handoff_dir = paths.system_data / "phase2-handoff" / "merged"
    assert result.destination_directory == handoff_dir
    assert result.file_count == 2
    assert result.using_workspace_files is False
    assert sorted(path.name for path in handoff_dir.glob("*.pdf")) == ["产品A.pdf", "产品B.pdf"]
    assert (handoff_dir / "产品A.pdf").read_bytes() == b"a"
    assert (handoff_dir / "产品B.pdf").read_bytes() == b"b"
    assert not (handoff_dir / "产品C.pdf").exists()
    assert (paths.merged_documents / "当前流程.pdf").read_bytes() == b"keep-workspace"

    state = json.loads(
        (paths.system_data / "config" / "current-input-source.json").read_text(encoding="utf-8")
    )
    assert state == {
        "source_type": "archive_merged",
        "source_reference": str(archived_batch.resolve()),
        "workspace_directory": str(handoff_dir),
    }


def test_import_selected_premerged_pdfs_replaces_previous_phase2_handoff_batch(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    external_batch = tmp_path / "external-merged"
    external_batch.mkdir()
    selected_a = external_batch / "产品A.pdf"
    selected_b = external_batch / "产品B.pdf"
    _write_visible_pdf(selected_a, width=501, height=842)
    _write_visible_pdf(selected_b, width=700, height=842)

    first = import_selected_premerged_pdfs(paths, [selected_a])
    assert sorted(path.name for path in first.destination_directory.glob("*.pdf")) == ["产品A.pdf"]

    second = import_selected_premerged_pdfs(paths, [selected_b])

    assert second.destination_directory == first.destination_directory
    assert sorted(path.name for path in second.destination_directory.glob("*.pdf")) == ["产品B.pdf"]
    imported_b = PdfReader(second.destination_directory / "产品B.pdf")
    try:
        assert float(imported_b.pages[0].mediabox.width) == pytest.approx(595.275590551, abs=0.01)
        assert float(imported_b.pages[0].mediabox.height) == pytest.approx(841.88976378, abs=0.01)
    finally:
        imported_b.close()
    assert selected_a.is_file()
    assert selected_b.is_file()
