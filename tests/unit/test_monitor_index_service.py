import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import MonitorPageText, MonitorTextEvidence
from app.services.monitor_index_service import (
    CachedMonitorPageTextProvider,
    MonitorCertificatePageHint,
    MonitorMergedDocument,
    MonitorSnapshot,
    _load_ledger_rescan_evidence,
    build_monitor_snapshot,
    extract_pdf_text_layer,
    extract_product_bag_pages,
    monitor_database_path,
    plan_monitor_key_page_rescan,
    plan_monitor_report_date_probe,
    refresh_monitor_index_incremental,
    update_monitor_after_archive,
)
from app.services.monitor_repository import MonitorRepository
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))


def test_monitor_rescan_plan_only_schedules_missing_certificate_covers_first() -> None:
    pages = [
        MonitorPageText(1, "营业执照\n统一社会信用代码 914401010000000000", "replay"),
        MonitorPageText(2, "", "replay"),
        MonitorPageText(3, "检测报告\n报告编号 BG2026001\n委托单位 广州示例公司", "replay"),
        MonitorPageText(4, "", "replay"),
        MonitorPageText(5, "", "replay"),
        MonitorPageText(6, "检验项目明细\n第 3 页", "replay"),
    ]

    selected = plan_monitor_key_page_rescan(
        pages,
        certificate_hints=(
            MonitorCertificatePageHint("营业执照", (1, 2)),
            MonitorCertificatePageHint("检测报告", (3, 4, 5, 6)),
        ),
    )

    assert selected == ()


def test_monitor_cache_provider_default_never_starts_legacy_full_pdf_ocr(
    tmp_path: Path,
) -> None:
    provider = CachedMonitorPageTextProvider(
        MonitorRepository(tmp_path / "monitor.sqlite3")
    )

    assert provider.extractor is extract_pdf_text_layer


def test_product_bag_extractor_reuses_trusted_historical_ocr_without_rescanning(
    tmp_path: Path,
) -> None:
    ocr_calls: list[set[int]] = []

    def fake_ocr(_path: Path, *, ocr_page_numbers: set[int]):
        ocr_calls.append(ocr_page_numbers)
        return []

    historical = MonitorPageText(
        page_number=1,
        text="营业执照\n名称 广州示例食品有限公司\n统一社会信用代码 914401010000000000",
        source="ocr",
        evidences=(
            MonitorTextEvidence(
                source_type="ocr",
                raw_text="营业执照\n名称 广州示例食品有限公司\n统一社会信用代码 914401010000000000",
                source_version="PP-OCRv5",
                confidence=0.96,
                layout_json='[{"text":"营业执照","box":[[1,1],[2,1],[2,2],[1,2]]}]',
            ),
        ),
    )

    pages = extract_product_bag_pages(
        tmp_path / "产品.pdf",
        ledger=UnifiedLedger(tmp_path / "ledger.sqlite3"),
        text_extractor=lambda _path: [MonitorPageText(1, "", "text")],
        historical_page_loader=lambda _ledger, _path: [historical],
        ocr_extractor=fake_ocr,
    )

    assert ocr_calls == []
    assert pages[0].text.startswith("营业执照")
    assert any(evidence.source_type == "ocr" for evidence in pages[0].evidences)


def test_product_bag_extractor_sends_image_only_document_pages_to_ocr(
    tmp_path: Path,
) -> None:
    ocr_calls: list[set[int]] = []

    def fake_ocr(_path: Path, *, ocr_page_numbers: set[int]):
        ocr_calls.append(ocr_page_numbers)
        return [
            MonitorPageText(
                1,
                "营业执照\n名称 广州示例食品有限公司",
                "ocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="营业执照\n名称 广州示例食品有限公司",
                        layout_json='[{"text":"营业执照","box":[[1,1],[2,1],[2,2],[1,2]]}]',
                    ),
                ),
            ),
        ]

    pages = extract_product_bag_pages(
        tmp_path / "产品.pdf",
        ledger=UnifiedLedger(tmp_path / "ledger.sqlite3"),
        text_extractor=lambda _path: [
            MonitorPageText(1, "", "text"),
            MonitorPageText(2, "", "text"),
        ],
        historical_page_loader=lambda _ledger, _path: [],
        ocr_extractor=fake_ocr,
    )

    # 全页质量门禁：两页均无文字 → 都进入 OCR（不再只扫首页）
    assert ocr_calls == [{1, 2}]
    assert [page.source for page in pages] == ["ocr", "text"]


def test_product_bag_extractor_uses_ocr_when_embedded_text_is_unusable(
    tmp_path: Path,
) -> None:
    ocr_calls: list[set[int]] = []

    def fake_ocr(_path: Path, *, ocr_page_numbers: set[int]):
        ocr_calls.append(ocr_page_numbers)
        return [
            MonitorPageText(
                1,
                "营业执照\n统一社会信用代码 914401010000000000",
                "rapidocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="rapidocr",
                        raw_text="营业执照\n统一社会信用代码 914401010000000000",
                        layout_json='[{"text":"营业执照","box":[[1,1],[2,1],[2,2],[1,2]]}]',
                    ),
                ),
            ),
        ]

    pages = extract_product_bag_pages(
        tmp_path / "产品.pdf",
        ledger=UnifiedLedger(tmp_path / "ledger.sqlite3"),
        text_extractor=lambda _path: [MonitorPageText(1, "白芷", "embedded_text")],
        historical_page_loader=lambda _ledger, _path: [],
        ocr_extractor=fake_ocr,
    )

    assert ocr_calls == [{1}]
    assert pages[0].source == "mixed"
    assert any(evidence.source_type == "rapidocr" for evidence in pages[0].evidences)
    assert pages[0].text.startswith("营业执照")


def test_monitor_rescan_plan_does_not_schedule_every_empty_page() -> None:
    pages = [MonitorPageText(number, "", "replay") for number in range(1, 11)]

    selected = plan_monitor_key_page_rescan(pages)

    assert selected == (1,)


def test_monitor_report_probe_schedules_all_missing_pages_in_one_batch() -> None:
    hint = (MonitorCertificatePageHint("检测报告", (1, 2, 3, 4)),)
    pages = [
        MonitorPageText(1, "检测报告\n报告编号 BG2026001\n委托单位 广州示例公司", "ocr"),
        MonitorPageText(2, "", "replay"),
        MonitorPageText(3, "", "replay"),
        MonitorPageText(4, "", "replay"),
    ]

    assert plan_monitor_report_date_probe(
        pages,
        certificate_hints=hint,
        already_scanned={1},
    ) == (2, 3, 4)

    pages[1] = MonitorPageText(2, "检验项目\n结果 合格", "ocr")
    assert plan_monitor_report_date_probe(
        pages,
        certificate_hints=hint,
        already_scanned={1, 2},
    ) == (3, 4)

    pages[2] = MonitorPageText(3, "签发日期 2026年07月20日", "ocr")
    assert plan_monitor_report_date_probe(
        pages,
        certificate_hints=hint,
        already_scanned={1, 2, 3},
    ) == ()


def test_monitor_report_probe_does_not_expand_non_report_document() -> None:
    pages = [
        MonitorPageText(1, "营业执照\n统一社会信用代码 914401010000000000", "ocr"),
        MonitorPageText(2, "", "replay"),
        MonitorPageText(3, "", "replay"),
    ]

    assert plan_monitor_report_date_probe(pages, already_scanned={1}) == ()


def test_ledger_rescan_evidence_falls_back_to_sha_when_path_changed(tmp_path: Path) -> None:
    current_path = tmp_path / "已过期文件" / "产品.pdf"
    _write_chinese_pdf(current_path, [["营业执照"]])
    digest = hashlib.sha256(current_path.read_bytes()).hexdigest()
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    registered = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged_archive",
        file_name=current_path.name,
        display_name="产品",
        normalized_name="产品",
        product_code=None,
        file_path=str(tmp_path / "原归档" / current_path.name),
        relative_path="原归档/产品.pdf",
        sha256=digest,
        file_size=current_path.stat().st_size,
        page_count=1,
    )

    version_id, pages, _hints = _load_ledger_rescan_evidence(
        ledger,
        current_path,
        sha256=digest,
    )

    assert version_id == registered.document_version_id
    assert len(pages) == 1


def test_ledger_rescan_evidence_prefers_complete_certificate_text_over_crop_confidence(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "产品.pdf"
    _write_chinese_pdf(pdf_path, [["食品生产许可证"]])
    digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    registered = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged_archive",
        file_name=pdf_path.name,
        display_name="产品",
        normalized_name="产品",
        product_code=None,
        file_path=str(pdf_path),
        relative_path="产品.pdf",
        sha256=digest,
        file_size=pdf_path.stat().st_size,
        page_count=1,
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO page_extractions (
                extraction_id, document_version_id, page_number, source_type,
                source_version, preprocessing_profile, raw_text, layout_json,
                confidence, created_at
            ) VALUES ('CROP', ?, 1, 'enhanced_ocr', 'ocr-v1', 'keyword_crop',
                      '有效日期至', '[]', 0.95, CURRENT_TIMESTAMP),
                     ('FULL', ?, 1, 'ocr', 'ocr-v1', 'original',
                      '许可证编号 SC12345678901234\n生产者名称 广州示例食品有限公司',
                      '[]', 0.75, CURRENT_TIMESTAMP)""",
            (registered.document_version_id, registered.document_version_id),
        )

    _version_id, pages, _hints = _load_ledger_rescan_evidence(
        ledger,
        pdf_path,
        sha256=digest,
    )

    assert "SC12345678901234" in pages[0].text


def test_monitor_rescan_plan_does_not_treat_watermark_as_usable_cover_text() -> None:
    selected = plan_monitor_key_page_rescan(
        [MonitorPageText(1, "扫描全能王 CAMSCANNER", "replay")],
        certificate_hints=(MonitorCertificatePageHint("营业执照", (1,)),),
    )

    assert selected == (1,)


def test_monitor_rescan_plan_advances_after_failed_key_page() -> None:
    pages = [
        MonitorPageText(1, "扫描全能王 CAMSCANNER", "replay"),
        MonitorPageText(2, "印章遮挡无法识别", "replay"),
        MonitorPageText(3, "食品生产许可证\n许可证编号 SC12345678901234", "replay"),
    ]
    hints = (MonitorCertificatePageHint("食品生产许可证", (1, 2, 3)),)

    assert plan_monitor_key_page_rescan(
        pages,
        certificate_hints=hints,
        already_scanned={1},
    ) == (2,)
    assert plan_monitor_key_page_rescan(
        pages,
        certificate_hints=hints,
        already_scanned={1, 2},
    ) == ()


def test_page_text_cache_round_trip_preserves_ocr_runtime_error() -> None:
    pages = [
        MonitorPageText(
            page_number=1,
            text="",
            evidences=(
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text="",
                    source_version="PP-OCRv5_mobile",
                    error_message="模型初始化失败",
                    layout_json='[{"text":"测试","box":[[1,2],[3,4]]}]',
                ),
            ),
        )
    ]

    restored = CachedMonitorPageTextProvider._deserialize(
        CachedMonitorPageTextProvider._serialize(pages)
    )

    assert restored[0].evidences[0].error_message == "模型初始化失败"
    assert restored[0].evidences[0].layout_json == '[{"text":"测试","box":[[1,2],[3,4]]}]'


def test_extract_pdf_text_layer_marks_embedded_text_source(tmp_path: Path) -> None:
    pdf_path = tmp_path / "embedded-text.pdf"
    _write_pdf(pdf_path, "embedded text")

    pages = extract_pdf_text_layer(pdf_path)

    assert len(pages) == 1
    assert pages[0].source == "embedded_text"
    assert pages[0].evidences[0].source_type == "embedded_text"
    assert "embedded text" in pages[0].text


def _write_pdf(path: Path, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 780, title)
    pdf.showPage()
    pdf.save()


def _write_chinese_pdf(path: Path, pages: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.setFont("STSong-Light", 12)
    for lines in pages:
        text = pdf.beginText(72, 780)
        text.setFont("STSong-Light", 12)
        for line in lines:
            text.textLine(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()


def test_build_monitor_snapshot_uses_only_merged_archives_as_primary_records(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷.pdf", "白芷")
    _write_pdf(
        paths.completed_archives / "20260716_旧批次" / "已合并" / "900金奕兴牛肉丸.pdf",
        "牛肉丸",
    )
    _write_pdf(
        paths.completed_archives / "已盖章的" / "广供检测章" / "20260717_批次A" / "842白芷.pdf",
        "白芷盖章",
    )
    _write_pdf(
        paths.completed_archives / "已盖章的" / "测试章" / "20260717_批次A" / "999不存在.pdf",
        "孤立盖章",
    )
    _write_pdf(paths.completed_archives / "散乱目录" / "孤儿.pdf", "未知结构")

    snapshot = build_monitor_snapshot(
        paths,
        page_text_provider=lambda pdf_path: [
            MonitorPageText(page_number=1, text=pdf_path.stem, source="text")
        ],
    )

    assert len(snapshot.merged_documents) == 2
    assert {record.display_name for record in snapshot.merged_documents} == {
        "842白芷",
        "900金奕兴牛肉丸",
    }
    assert {record.status for record in snapshot.merged_documents} == {"pending"}
    assert {record.rule_code for record in snapshot.merged_documents} == {
        "DATE_CONFIRMATION_REQUIRED"
    }
    assert {record.certificate_type for record in snapshot.merged_documents} == {"待确认"}
    assert {record.evidence_source for record in snapshot.merged_documents} == {"text"}
    assert len(snapshot.stamped_links) == 1
    assert snapshot.stamped_links[0].stamp_name == "广供检测章"
    assert snapshot.source_links == []
    assert len(snapshot.unresolved_paths) == 2
    assert {record.reason for record in snapshot.unresolved_paths} == {
        "ORPHAN_STAMPED_FILE",
        "UNKNOWN_ARCHIVE_LAYOUT",
    }


def test_build_monitor_snapshot_links_legacy_source_product_directories(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    batch = paths.completed_archives / "2026-7-8"
    _write_pdf(batch / "已合并" / "111金奕兴牛肉丸.pdf", "牛肉丸")
    source_product = batch / "源文件" / "111金奕兴牛肉丸"
    _write_pdf(source_product / "检测报告.pdf", "检测报告")
    (source_product / "营业执照.jpg").write_bytes(b"image")

    snapshot = build_monitor_snapshot(paths)

    assert len(snapshot.merged_documents) == 1
    assert len(snapshot.source_links) == 1
    assert snapshot.source_links[0].batch_name == "2026-7-8"
    assert Path(snapshot.source_links[0].file_path) == source_product
    assert not any(
        item.path.endswith("检测报告.pdf") and item.reason == "UNKNOWN_ARCHIVE_LAYOUT"
        for item in snapshot.unresolved_paths
    )


def test_build_monitor_snapshot_does_not_guess_ambiguous_source_link(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf", "白芷A")
    _write_pdf(paths.completed_archives / "合并完成" / "批次B" / "842白芷.pdf", "白芷B")
    source_product = paths.completed_archives / "旧批次" / "源文件" / "842白芷"
    _write_pdf(source_product / "检测报告.pdf", "检测报告")

    snapshot = build_monitor_snapshot(paths)

    assert snapshot.source_links == []
    assert any(
        item.path == str(source_product) and item.reason == "ORPHAN_SOURCE_DIRECTORY"
        for item in snapshot.unresolved_paths
    )


def test_build_monitor_snapshot_keeps_certificate_details_and_worst_status(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "二锅头.pdf",
        [
            ["检测报告", "检验日期 2025年05月21日"],
            [
                "食品生产许可证",
                "发证日期 2024年07月22日",
                "有效期至 2029年07月21日",
            ],
        ],
    )

    snapshot = build_monitor_snapshot(paths, today=date(2026, 7, 18))

    assert len(snapshot.merged_documents) == 1
    record = snapshot.merged_documents[0]
    assert record.status == "expired"
    assert record.certificate_type == "检测报告"
    assert [item.certificate_type for item in record.certificate_details] == [
        "检测报告",
        "食品生产许可证",
    ]
    assert [item.expiry_date for item in record.certificate_details] == [
        "2026-05-21",
        "2029-07-21",
    ]


def test_build_monitor_snapshot_keeps_business_and_report_party_names(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "示例产品.pdf",
        [
            ["营业执照", "名称 广州示例食品有限公司"],
            [
                "检测报告",
                "委托单位 广州示例食品有限公司",
                "送样单位 广州示例食品有限公司",
                "签发日期 2025年07月20日",
            ],
        ],
    )

    snapshot = build_monitor_snapshot(paths, today=date(2026, 7, 21))

    record = snapshot.merged_documents[0]
    assert record.business_company_name == "广州示例食品有限公司"
    assert record.report_party_names == ("广州示例食品有限公司",)
    assert record.report_party_fields == (
        "委托单位=广州示例食品有限公司",
        "送样单位=广州示例食品有限公司",
    )
    assert record.company_match_status == "matched"
    assert "公司名称一致" in record.company_match_detail


def _simple_merged_document(path: Path, *, display_name: str) -> MonitorMergedDocument:
    return MonitorMergedDocument(
        batch_name="批次A",
        file_name=path.name,
        display_name=display_name,
        normalized_name=display_name,
        product_code=None,
        file_path=str(path.resolve()),
        certificate_type="business_license",
        key_date=None,
        expiry_date=None,
        status="normal",
        days_until_expiry=None,
        rule_code="TEST",
        evidence_page=None,
        evidence_label=None,
        evidence_text=None,
        evidence_source="text",
    )


def test_apply_archive_update_rolls_back_all_tables_on_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from app.services import monitor_index_service

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    repository = MonitorRepository(monitor_database_path(paths))

    first_merged = paths.completed_archives / "合并完成" / "批次A" / "旧产品.pdf"
    first_merged.parent.mkdir(parents=True, exist_ok=True)
    first_merged.write_bytes(b"old")
    repository.apply_archive_update(
        MonitorSnapshot(
            merged_documents=[
                _simple_merged_document(first_merged, display_name="旧产品")
            ]
        )
    )
    assert [record.display_name for record in repository.list_merged_documents()] == ["旧产品"]

    # _sync_auto_isolation 失败 → 整个事务必须回滚，不允许半清空
    real_sync = repository._sync_auto_isolation

    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(repository, "_sync_auto_isolation", _boom)

    second_merged = paths.completed_archives / "合并完成" / "批次B" / "新产品.pdf"
    second_merged.parent.mkdir(parents=True, exist_ok=True)
    second_merged.write_bytes(b"new")
    with pytest.raises(RuntimeError):
        repository.apply_archive_update(
            MonitorSnapshot(
                merged_documents=[
                    _simple_merged_document(second_merged, display_name="新产品")
                ]
            )
        )

    # 恢复后再验证：回滚后旧数据完整保留，且没有插入任何新记录
    monkeypatch.setattr(repository, "_sync_auto_isolation", real_sync)
    records = repository.list_merged_documents()
    assert [record.display_name for record in records] == ["旧产品"]


def test_ledger_update_failure_records_pending_and_recovers_on_rerun(
    tmp_path: Path, monkeypatch
) -> None:
    from app.services import monitor_index_service

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    batch_dir = paths.completed_archives / "合并完成" / "20260802_批次"
    pdf_path = batch_dir / "882.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"fake-pdf-payload")

    monkeypatch.setattr(
        monitor_index_service.CachedMonitorPageTextProvider,
        "__call__",
        lambda self, path: [
            monitor_index_service.MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州示例食品有限公司\n统一社会信用代码 914401010000000000",
            ),
        ],
    )

    # 第一次：台账更新失败 → 任务抛异常，路径进入待补偿列表
    real_update = monitor_index_service._update_unified_ledger_after_archive

    def _fail(*_args, **_kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(
        monitor_index_service, "_update_unified_ledger_after_archive", _fail
    )
    with pytest.raises(RuntimeError):
        update_monitor_after_archive(paths, merged_archive_dir=batch_dir)

    repository = MonitorRepository(monitor_database_path(paths))
    pending = json.loads(repository.get_meta("ledger_pending_sync") or "[]")
    assert pending == [str(pdf_path.resolve())]
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0

    # 第二次：台账恢复，重跑时由 _sync_pending_ledger_registrations 补注册，
    # 保证台账不因上次失败而永久缺记录
    monkeypatch.setattr(
        monitor_index_service, "_update_unified_ledger_after_archive", real_update
    )
    update_monitor_after_archive(paths, merged_archive_dir=batch_dir)

    assert repository.get_meta("ledger_pending_sync") in (None, "[]")
    with ledger.connect() as connection:
        products = connection.execute("SELECT display_name FROM products").fetchall()
    assert [tuple(row) for row in products] == [("882",)]


def test_ledger_pending_sync_skips_documents_missing_from_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    from app.services import monitor_index_service

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    repository = MonitorRepository(monitor_database_path(paths))
    ghost = str((paths.completed_archives / "已消失.pdf").resolve())
    repository.set_meta("ledger_pending_sync", json.dumps([ghost]))

    calls: list[object] = []
    monkeypatch.setattr(
        monitor_index_service,
        "_update_unified_ledger_after_archive",
        lambda *args, **kwargs: calls.append(args),
    )
    monitor_index_service._sync_pending_ledger_registrations(
        paths,
        lambda path: [],
    )

    assert calls == []
    assert repository.get_meta("ledger_pending_sync") in (None, "[]")


def test_report_party_names_found_on_continuation_page(
    tmp_path: Path,
) -> None:
    """#23: 检测报告公司名出现在续页时仍应提取（不只搜第 1 页）。"""
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "多页报告产品.pdf",
        [
            ["检测报告", "报告编号 BG2026001"],
            ["委托单位 广州示例食品有限公司", "签发日期 2025年07月20日", "第2页 共2页"],
        ],
    )

    snapshot = build_monitor_snapshot(paths, today=date(2026, 7, 21))

    record = snapshot.merged_documents[0]
    assert record.report_party_names == ("广州示例食品有限公司",)
    assert record.report_party_fields == ("委托单位=广州示例食品有限公司",)
