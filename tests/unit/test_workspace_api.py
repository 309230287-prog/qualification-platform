from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _write_visible_pdf(path: Path, *, width: float = 595.0, height: float = 842.0) -> None:
    document = canvas.Canvas(str(path), pagesize=(width, height))
    document.setFillColorRGB(0, 0, 0)
    document.rect(36, 36, 72, 72, fill=1, stroke=0)
    document.showPage()
    document.save()


@pytest.mark.anyio
async def test_initialize_workspace_creates_standard_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    root = tmp_path / "资质整理项目"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/workspace/initialize", json={"root_path": str(root)})

    assert response.status_code == 201
    assert response.json()["project_root"] == str(root)
    assert (root / "原始资质文档").is_dir()
    assert (root / "合并完成").is_dir()
    assert (root / "已盖章的").is_dir()
    assert (root / "归档" / "已完成文件").is_dir()


@pytest.mark.anyio
async def test_initialize_workspace_returns_unified_validation_error_for_relative_root() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/initialize", json={"root_path": "relative-root"}
        )

    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "VALIDATION_ERROR",
        "message": "请求参数不正确。",
    }


@pytest.mark.anyio
async def test_initialize_workspace_reports_file_conflict_without_internal_traceback(
    tmp_path: Path,
) -> None:
    root_file = tmp_path / "not-a-directory"
    root_file.write_text("occupied", encoding="utf-8")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/initialize", json={"root_path": str(root_file)}
        )

    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": "WORKSPACE_PATH_ERROR",
        "message": "项目根目录不可用，请选择可写入的文件夹。",
    }


@pytest.mark.anyio
async def test_workspace_cleanup_api_clears_only_working_directories_after_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    merged = project_root / "合并完成" / "产品A.pdf"
    merged.parent.mkdir(parents=True)
    merged.write_bytes(b"merged")
    completed_archives = project_root / "归档" / "已完成文件"
    batch_name = "20260712_测试批次"
    merged_archive_dir = completed_archives / "合并完成" / batch_name
    archive_dir = completed_archives / "已盖章的" / "广供检测章" / batch_name
    merged_archive_dir.mkdir(parents=True)
    archive_dir.mkdir(parents=True)
    (merged_archive_dir / "产品A.pdf").write_bytes(b"merged-archive")
    archived = archive_dir / "产品A.pdf"
    archived.write_bytes(b"archive")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/cleanup",
            json={"archive_dir": str(archive_dir), "confirmed": True},
        )

    assert response.status_code == 200
    assert response.json()["removed_files"] == 1
    assert not merged.exists()
    assert (merged_archive_dir / "产品A.pdf").read_bytes() == b"merged-archive"
    assert archived.read_bytes() == b"archive"


@pytest.mark.anyio
async def test_workspace_cleanup_api_requires_confirmation_and_preserves_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    merged = project_root / "合并完成" / "产品A.pdf"
    merged.parent.mkdir(parents=True)
    merged.write_bytes(b"merged")
    archive_dir = project_root / "归档" / "已完成文件" / "20260712_测试批次"
    archive_dir.mkdir(parents=True)
    (archive_dir / "产品A.pdf").write_bytes(b"archive")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/cleanup",
            json={"archive_dir": str(archive_dir), "confirmed": False},
        )

    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "WORKSPACE_CLEANUP_CONFIRMATION_REQUIRED",
        "message": "请确认后再清空工作区。",
    }
    assert merged.read_bytes() == b"merged"


@pytest.mark.anyio
async def test_import_source_api_copies_external_product_folders_to_current_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-one"
    external_source = tmp_path / "external-source"
    source_file = external_source / "产品A" / "检测报告.pdf"
    source_file.parent.mkdir(parents=True)
    source_file.write_bytes(b"external-source-pdf")
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/source", json={"source_path": str(external_source)}
        )

    assert response.status_code == 200
    assert response.json()["destination_directory"] == str(project_root / "原始资质文档")
    imported_file = project_root / "原始资质文档" / "产品A" / "检测报告.pdf"
    assert imported_file.read_bytes() == b"external-source-pdf"
    assert source_file.read_bytes() == b"external-source-pdf"


@pytest.mark.anyio
async def test_import_source_api_rejects_nonempty_workspace_and_preserves_existing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-source-blocked"
    paths = ProjectPaths(project_root)
    paths.initialize()
    existing = paths.original_documents / "现有资料.pdf"
    existing.write_bytes(b"existing")

    incoming = tmp_path / "incoming"
    product = incoming / "产品A"
    product.mkdir(parents=True)
    source_file = product / "检测报告.pdf"
    source_file.write_bytes(b"source")

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/source",
            json={"source_path": str(incoming)},
        )

    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": "WORKSPACE_IMPORT_FAILED",
        "message": "工作区的“原始资质文档”已有内容，请先清空工作区后再导入。",
    }
    assert existing.read_bytes() == b"existing"
    assert not (paths.original_documents / "产品A").exists()
    assert source_file.read_bytes() == b"source"


@pytest.mark.anyio
async def test_import_merged_api_copies_external_pdfs_to_current_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-two"
    external_source = tmp_path / "external-merged"
    external_source.mkdir()
    source_file = external_source / "产品B.pdf"
    document = canvas.Canvas(str(source_file), pagesize=(501, 842))
    document.rect(36, 36, 72, 72, fill=1, stroke=0)
    document.showPage()
    document.save()
    source_bytes = source_file.read_bytes()
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/merged", json={"source_path": str(external_source)}
        )

    assert response.status_code == 200
    assert response.json()["destination_directory"] == str(project_root / "合并完成")
    imported_file = project_root / "合并完成" / "产品B.pdf"
    imported = PdfReader(imported_file)
    try:
        assert float(imported.pages[0].mediabox.width) == pytest.approx(595.275590551, abs=0.01)
    finally:
        imported.close()
    assert source_file.read_bytes() == source_bytes


@pytest.mark.anyio
async def test_workspace_cleanup_api_allows_confirmed_cleanup_without_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "project-without-archive"
    paths = ProjectPaths(project_root)
    paths.initialize()
    merged = paths.merged_documents / "产品A.pdf"
    merged.write_bytes(b"merged")
    report = paths.reports / "运行日志.txt"
    report.write_bytes(b"keep-report")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/cleanup",
            json={"archive_dir": None, "confirmed": True},
        )

    assert response.status_code == 200
    assert response.json()["removed_files"] == 1
    assert not merged.exists()
    assert report.read_bytes() == b"keep-report"


@pytest.mark.anyio
async def test_workspace_cleanup_api_rejects_cleanup_while_process_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "project-running"
    paths = ProjectPaths(project_root)
    paths.initialize()
    merged = paths.merged_documents / "产品A.pdf"
    merged.write_bytes(b"merged")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        workspace_api,
        "process_status_service",
        SimpleNamespace(snapshot=lambda: SimpleNamespace(running=True)),
        raising=False,
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/cleanup",
            json={"archive_dir": None, "confirmed": True},
        )

    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "WORKSPACE_PROCESS_RUNNING",
        "message": "当前任务仍在运行，完成后才能清空工作区。",
    }
    assert merged.read_bytes() == b"merged"


@pytest.mark.anyio
async def test_import_merged_api_rejects_nonempty_workspace_and_reports_specific_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-merged-blocked"
    paths = ProjectPaths(project_root)
    paths.initialize()
    existing = paths.merged_documents / "现有结果.pdf"
    existing.write_bytes(b"existing-merged")

    incoming = tmp_path / "external-merged"
    incoming.mkdir()
    source_pdf = incoming / "产品C.pdf"
    _write_visible_pdf(source_pdf)
    source_bytes = source_pdf.read_bytes()

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/merged",
            json={"source_path": str(incoming)},
        )

    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": "WORKSPACE_IMPORT_FAILED",
        "message": "工作区的“合并完成”已有内容，请先清空工作区后再导入。",
    }
    assert existing.read_bytes() == b"existing-merged"
    assert sorted(path.name for path in paths.merged_documents.iterdir()) == ["现有结果.pdf"]
    assert source_pdf.read_bytes() == source_bytes


@pytest.mark.anyio
async def test_import_merged_api_uses_pdfs_already_in_current_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-current-merged"
    paths = ProjectPaths(project_root)
    paths.initialize()
    source_file = paths.merged_documents / "产品C.pdf"
    source_file.write_bytes(b"workspace-merged-pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/merged",
            json={"source_path": str(paths.merged_documents)},
        )

    assert response.status_code == 200
    assert response.json()["destination_directory"] == str(paths.merged_documents)
    assert response.json()["using_workspace_files"] is True
    assert response.json()["source_type"] == "workspace_merged"
    assert response.json()["source_reference"] == str(paths.merged_documents.resolve())
    assert source_file.read_bytes() == b"workspace-merged-pdf"


@pytest.mark.anyio
async def test_import_merged_api_copies_archived_batch_back_to_current_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-archive-rework"
    paths = ProjectPaths(project_root)
    paths.initialize()
    archived_batch = paths.completed_archives / "合并完成" / "20260714_返工"
    archived_batch.mkdir(parents=True)
    archived_pdf = archived_batch / "产品D.pdf"
    archived_pdf.write_bytes(b"archived-merged-pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/merged",
            json={"source_path": str(archived_batch)},
        )

    assert response.status_code == 200
    assert response.json()["using_workspace_files"] is False
    assert response.json()["source_type"] == "archive_merged"
    assert response.json()["source_reference"] == str(archived_batch.resolve())
    assert (paths.merged_documents / "产品D.pdf").read_bytes() == b"archived-merged-pdf"
    assert archived_pdf.read_bytes() == b"archived-merged-pdf"


@pytest.mark.anyio
async def test_workspace_backend_records_initialize_import_and_cleanup_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "logged-project"
    incoming = tmp_path / "incoming"
    product = incoming / "产品A"
    product.mkdir(parents=True)
    (product / "资料.txt").write_text("qualification", encoding="utf-8")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        initialized = await client.post(
            "/api/workspace/initialize", json={"root_path": str(project_root)}
        )
        imported = await client.post(
            "/api/workspace/import/source", json={"source_path": str(incoming)}
        )
        cleaned = await client.post(
            "/api/workspace/cleanup", json={"archive_dir": None, "confirmed": True}
        )

    assert initialized.status_code == 201
    assert imported.status_code == 200
    assert cleaned.status_code == 200
    operation_log = (project_root / "系统数据" / "logs" / "operation.log").read_text(
        encoding="utf-8"
    )
    assert "初始化工作区" in operation_log
    assert "导入待合并资料" in operation_log
    assert "清空工作区" in operation_log
    assert "success" in operation_log


@pytest.mark.anyio
async def test_import_selected_merged_files_ignores_incomplete_previous_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api
    from app.services.merge_result_state_service import MergeResultState, save_current_merge_result

    project_root = tmp_path / "workspace-independent-phase2-handoff"
    paths = ProjectPaths(project_root)
    paths.initialize()
    failed_workspace_pdf = paths.merged_documents / "前序成功文件.pdf"
    failed_workspace_pdf.write_bytes(b"previous")
    save_current_merge_result(
        paths,
        MergeResultState(
            batch_name="20260721_部分完成",
            merged_count=1,
            failed_count=2,
            merged_directory=paths.merged_documents,
            report_path=None,
            issues=(
                {"product_name": "失败产品A", "reason": "PDF 无法读取"},
                {"product_name": "失败产品B", "reason": "没有可合并文件"},
            ),
        ),
    )
    archived_batch = paths.completed_archives / "合并完成" / "20260720_历史批次"
    archived_batch.mkdir(parents=True)
    selected = archived_batch / "白菜.pdf"
    selected.write_bytes(b"selected")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/merged-files",
            json={"file_paths": [str(selected)]},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["file_count"] == 1
    assert payload["source_type"] == "archive_merged"
    assert Path(payload["destination_directory"]).joinpath("白菜.pdf").read_bytes() == b"selected"
    assert failed_workspace_pdf.read_bytes() == b"previous"


@pytest.mark.anyio
async def test_import_selected_merged_files_api_stages_phase2_handoff_without_touching_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.workspace as workspace_api

    project_root = tmp_path / "workspace-phase2-handoff"
    paths = ProjectPaths(project_root)
    paths.initialize()
    archived_batch = paths.completed_archives / "合并完成" / "20260717_返工"
    archived_batch.mkdir(parents=True)
    selected_a = archived_batch / "产品A.pdf"
    selected_b = archived_batch / "产品B.pdf"
    selected_a.write_bytes(b"a")
    selected_b.write_bytes(b"b")
    existing_workspace_pdf = paths.merged_documents / "工作区原文件.pdf"
    existing_workspace_pdf.write_bytes(b"keep")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/workspace/import/merged-files",
            json={"file_paths": [str(selected_a), str(selected_b)]},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["file_count"] == 2
    assert payload["using_workspace_files"] is False
    assert payload["source_type"] == "archive_merged"
    handoff_dir = paths.system_data / "phase2-handoff" / "merged"
    assert payload["destination_directory"] == str(handoff_dir)
    assert sorted(path.name for path in handoff_dir.glob("*.pdf")) == ["产品A.pdf", "产品B.pdf"]
    assert existing_workspace_pdf.read_bytes() == b"keep"
