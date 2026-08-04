import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import MonitorPageText, MonitorTextEvidence
from app.services.monitor_index_service import (
    CachedMonitorPageTextProvider,
    MonitorCertificateDetail,
    MonitorMergedDocument,
    MonitorSnapshot,
    extract_product_bag_pages,
    monitor_database_path,
    refresh_monitor_index_incremental,
)
from app.services.monitor_repository import MonitorRepository


def test_cached_page_text_provider_round_trips_evidence_sources(tmp_path: Path) -> None:
    pdf_path = tmp_path / "evidence.pdf"
    pdf_path.write_bytes(b"evidence bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    page = MonitorPageText(
        page_number=1,
        text="检测报告\\n签发日期 2025年01月01日",
        source="mixed",
        evidences=(
            MonitorTextEvidence(source_type="pdf_text", raw_text="检测报告"),
            MonitorTextEvidence(source_type="ocr", raw_text="签发日期 2025年01月01日"),
        ),
    )

    provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: [page],
    )
    first = provider(pdf_path)
    second_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: [],
    )
    second = second_provider(pdf_path)

    assert first == second
    assert [item.source_type for item in second[0].evidences] == ["pdf_text", "ocr"]


def test_cached_page_text_provider_reads_legacy_cache_payload(tmp_path: Path) -> None:
    pdf_path = tmp_path / "legacy-cache.pdf"
    pdf_path.write_bytes(b"legacy bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    provider = CachedMonitorPageTextProvider(repository)
    repository.save_page_text_cache(
        file_path=str(pdf_path.resolve()),
        file_size=pdf_path.stat().st_size,
        modified_ns=pdf_path.stat().st_mtime_ns,
        sha256=provider._sha256(pdf_path),
        extractor_version=provider.extractor_version,
        page_text_json=json.dumps(
            [{"page_number": 1, "text": "检测报告", "source": "ocr"}],
            ensure_ascii=False,
        ),
    )

    pages = provider(pdf_path)

    assert pages[0].evidences == (MonitorTextEvidence(source_type="ocr", raw_text="检测报告"),)


def test_cached_page_text_provider_skips_unchanged_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"same pdf bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    calls = 0

    def extractor(path: Path) -> list[MonitorPageText]:
        nonlocal calls
        calls += 1
        return [MonitorPageText(page_number=1, text="检测报告\n签发日期 2025年01月01日")]

    first_provider = CachedMonitorPageTextProvider(repository, extractor=extractor)
    first = first_provider(pdf_path)
    second_provider = CachedMonitorPageTextProvider(repository, extractor=extractor)
    second = second_provider(pdf_path)

    assert first == second
    assert calls == 1
    assert first_provider.cache_misses == 1
    assert second_provider.cache_hits == 1


def test_cached_page_text_provider_reprocesses_when_ocr_environment_changes(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "same.pdf"
    pdf_path.write_bytes(b"same pdf bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    calls = 0

    def extractor(_path: Path) -> list[MonitorPageText]:
        nonlocal calls
        calls += 1
        return [MonitorPageText(page_number=1, text=f"environment {calls}")]

    first_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=extractor,
        environment_fingerprint="ocr-env-a",
    )
    second_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=extractor,
        environment_fingerprint="ocr-env-b",
    )

    first_provider(pdf_path)
    second_provider(pdf_path)

    assert calls == 2
    assert first_provider.extractor_version != second_provider.extractor_version


def test_cached_page_text_provider_can_reuse_same_hash_for_rule_recalculation(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "same.pdf"
    pdf_path.write_bytes(b"same pdf bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    trusted = [MonitorPageText(page_number=1, text="营业执照\n名称 示例公司")]
    first_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: trusted,
        environment_fingerprint="ocr-env-a",
    )
    first_provider(pdf_path)

    recalculation_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: pytest.fail("相同 PDF 的规则重算不应重新提取"),
        environment_fingerprint="ocr-env-b",
        reuse_same_hash_across_versions=True,
    )

    assert recalculation_provider(pdf_path) == trusted
    assert recalculation_provider.cache_hits == 1
    assert recalculation_provider.cache_misses == 0


def test_cached_page_text_provider_preserves_previous_text_when_new_ocr_is_empty(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "same.pdf"
    pdf_path.write_bytes(b"same pdf bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    trusted = [MonitorPageText(page_number=1, text="检测报告\n签发日期 2025年01月01日")]
    first_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: trusted,
        environment_fingerprint="ocr-env-a",
    )
    second_provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: [MonitorPageText(page_number=1, text="   ")],
        environment_fingerprint="ocr-env-b",
    )

    assert first_provider(pdf_path) == trusted
    assert second_provider(pdf_path) == trusted
    assert second_provider.extraction_failures == 1
    assert second_provider.protected_results == 1


def test_cached_page_text_provider_preserves_each_degraded_page_independently(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "two-pages.pdf"
    pdf_path.write_bytes(b"same two page pdf bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    trusted = [
        MonitorPageText(page_number=1, text="营业执照\n统一社会信用代码 914401010000000000"),
        MonitorPageText(page_number=2, text="食品生产许可证\n有效期至 2030年02月18日"),
    ]
    refreshed = [
        MonitorPageText(
            page_number=1,
            text=("营业执照\n统一社会信用代码 914401010000000000\n经营范围 食品销售\n" * 5),
        ),
        MonitorPageText(page_number=2, text=""),
    ]
    CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: trusted,
        environment_fingerprint="ocr-env-a",
    )(pdf_path)
    provider = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: refreshed,
        environment_fingerprint="ocr-env-b",
    )

    result = provider(pdf_path)

    assert result[0] == refreshed[0]
    assert result[1] == trusted[1]
    assert provider.protected_results == 1


def test_monitor_repository_creates_online_backup(tmp_path: Path) -> None:
    database_path = tmp_path / "monitor" / "qualification_monitor.sqlite3"
    repository = MonitorRepository(database_path)
    repository.replace_snapshot(MonitorSnapshot())

    backup_path = repository.create_online_backup("before-refresh")

    assert backup_path.is_file()
    assert backup_path.parent == database_path.parent / "备份"
    with sqlite3.connect(backup_path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_forced_rescan_preserves_previous_text_when_new_ocr_is_empty(tmp_path: Path) -> None:
    pdf_path = tmp_path / "same.pdf"
    pdf_path.write_bytes(b"same pdf bytes")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    trusted = [MonitorPageText(page_number=1, text="检测报告\n签发日期 2025年01月01日")]
    CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: trusted,
        environment_fingerprint="same-env",
    )(pdf_path)
    forced = CachedMonitorPageTextProvider(
        repository,
        extractor=lambda _path: [],
        environment_fingerprint="same-env",
        force_refresh=True,
    )

    assert forced(pdf_path) == trusted
    assert forced.protected_results == 1


def test_cached_page_text_provider_reprocesses_changed_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"first")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    calls = 0

    def extractor(path: Path) -> list[MonitorPageText]:
        nonlocal calls
        calls += 1
        return [MonitorPageText(page_number=1, text=f"version {calls}")]

    provider = CachedMonitorPageTextProvider(repository, extractor=extractor)
    provider(pdf_path)
    pdf_path.write_bytes(b"second version")
    provider(pdf_path)

    assert calls == 2
    assert provider.cache_misses == 2


def test_incremental_refresh_skips_unchanged_merged_pdf_and_reprocesses_changed_one(
    tmp_path: Path,
) -> None:
    from app.core.paths import ProjectPaths

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_dir = paths.completed_archives / "合并完成" / "批次A"
    merged_dir.mkdir(parents=True, exist_ok=True)
    first_pdf = merged_dir / "白菜.pdf"
    second_pdf = merged_dir / "萝卜.pdf"
    first_pdf.write_bytes(b"first")

    calls: list[str] = []

    def extractor(path: Path) -> list[MonitorPageText]:
        calls.append(path.name)
        return [MonitorPageText(page_number=1, text="检测报告\n签发日期 2025年01月01日")]

    first = refresh_monitor_index_incremental(paths, "task-1", extractor=extractor)
    second = refresh_monitor_index_incremental(paths, "task-2", extractor=extractor)
    second_pdf.write_bytes(b"second")
    third = refresh_monitor_index_incremental(paths, "task-3", extractor=extractor)

    assert first.changed_count == 1
    assert second.changed_count == 0
    assert third.changed_count == 1
    assert calls == ["白菜.pdf", "萝卜.pdf"]


def test_repository_refreshes_expiry_status_without_reindexing(tmp_path: Path) -> None:
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    test_today = date.today()
    expiry_date = test_today.isoformat()
    certificate = MonitorCertificateDetail(
        sequence=1,
        certificate_type="检测报告",
        key_date="2025-07-25",
        expiry_date=expiry_date,
        status="normal",
        days_until_expiry=7,
        rule_code="ISSUE_DATE_PLUS_ONE_YEAR",
        evidence_page=1,
        evidence_label="签发日期",
        evidence_text="签发日期 2025-07-25",
        evidence_source="ocr",
    )
    document = MonitorMergedDocument(
        batch_name="批次A",
        file_name="样品.pdf",
        display_name="样品",
        normalized_name="样品",
        product_code=None,
        file_path=str(tmp_path / "样品.pdf"),
        certificate_type="检测报告",
        key_date="2025-07-25",
        expiry_date=expiry_date,
        status="normal",
        days_until_expiry=7,
        rule_code="ISSUE_DATE_PLUS_ONE_YEAR",
        evidence_page=1,
        evidence_label="签发日期",
        evidence_text="签发日期 2025-07-25",
        evidence_source="ocr",
        certificate_details=(certificate,),
        business_company_name="广州示例食品有限公司",
        report_party_names=("广州示例食品有限公司",),
        report_party_fields=("委托单位=广州示例食品有限公司",),
        company_match_status="matched",
        company_match_detail="营业执照公司名称与委托单位匹配",
    )
    repository.replace_snapshot(MonitorSnapshot(merged_documents=[document]))

    repository.refresh_expiry_statuses(today=test_today)
    refreshed = repository.list_merged_documents()

    assert len(refreshed) == 1
    assert refreshed[0].days_until_expiry == 0
    assert refreshed[0].status == "expired"
    # 过期不自动隔离（用户要求）：刷新后记录保持 active，只有手动隔离才标记
    assert refreshed[0].isolation_state == "active"
    assert refreshed[0].business_company_name == "广州示例食品有限公司"
    assert refreshed[0].report_party_names == ("广州示例食品有限公司",)
    assert refreshed[0].report_party_fields == ("委托单位=广州示例食品有限公司",)
    assert refreshed[0].company_match_status == "matched"


def test_repository_refreshes_company_metadata_from_cached_page_text(tmp_path: Path) -> None:
    pdf_path = tmp_path / "芬达汽水.pdf"
    pdf_path.write_bytes(b"pdf")
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    document = MonitorMergedDocument(
        batch_name="批次A",
        file_name=pdf_path.name,
        display_name="芬达汽水",
        normalized_name="芬达汽水",
        product_code=None,
        file_path=str(pdf_path),
        certificate_type="食品生产许可证",
        key_date="2025-01-01",
        expiry_date="2030-01-01",
        status="normal",
        days_until_expiry=100,
        rule_code="FOOD_LICENSE_EXPLICIT_EXPIRY",
        evidence_page=1,
        evidence_label="有效日期至",
        evidence_text="有效日期至 2030年01月01日",
        evidence_source="ocr",
    )
    repository.replace_snapshot(MonitorSnapshot(merged_documents=[document]))
    provider = CachedMonitorPageTextProvider(repository)
    pages = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text="食品生产许可证\n生产者名称 广东太古可口可乐有限公司",
        ),
        MonitorPageText(
            page_number=2,
            source="text",
            text="检测报告\n委托单位 广东太古可口可乐有限公司",
        ),
    ]
    repository.save_page_text_cache(
        file_path=str(pdf_path),
        file_size=pdf_path.stat().st_size,
        modified_ns=pdf_path.stat().st_mtime_ns,
        sha256=provider._sha256(pdf_path),
        extractor_version=provider.extractor_version,
        page_text_json=provider._serialize(pages),
    )

    assert repository.refresh_company_metadata_from_cache() == 1

    refreshed = repository.list_merged_documents()[0]
    assert refreshed.business_company_name is None
    assert refreshed.report_party_names == ("广东太古可口可乐有限公司",)
    assert refreshed.company_match_status == "pending"
    assert refreshed.company_match_detail == "缺少营业执照公司名称，需人工确认。"


def test_repository_refresh_keeps_long_term_business_license_normal(tmp_path: Path) -> None:
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    certificate = MonitorCertificateDetail(
        sequence=1,
        certificate_type="营业执照",
        key_date="2020-01-01",
        expiry_date=None,
        status="normal",
        days_until_expiry=None,
        rule_code="BUSINESS_LICENSE_LONG_TERM",
        evidence_page=1,
        evidence_label="营业执照长期",
        evidence_text="营业期限 长期",
        evidence_source="ocr",
    )
    document = MonitorMergedDocument(
        batch_name="批次A",
        file_name="长期营业执照.pdf",
        display_name="长期营业执照",
        normalized_name="长期营业执照",
        product_code=None,
        file_path=str(tmp_path / "长期营业执照.pdf"),
        certificate_type="营业执照",
        key_date="2020-01-01",
        expiry_date=None,
        status="normal",
        days_until_expiry=None,
        rule_code="BUSINESS_LICENSE_LONG_TERM",
        evidence_page=1,
        evidence_label="营业执照长期",
        evidence_text="营业期限 长期",
        evidence_source="ocr",
        certificate_details=(certificate,),
    )
    repository.replace_snapshot(MonitorSnapshot(merged_documents=[document]))

    repository.refresh_expiry_statuses(today=date(2026, 7, 21))
    refreshed = repository.list_merged_documents()

    assert len(refreshed) == 1
    assert refreshed[0].status == "normal"
    assert refreshed[0].days_until_expiry is None
    assert refreshed[0].rule_code == "BUSINESS_LICENSE_LONG_TERM"


def test_replace_snapshot_preserves_monitor_metadata(tmp_path: Path) -> None:
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    repository.ensure_schema()
    with sqlite3.connect(repository.database_path) as connection:
        connection.executemany(
            "INSERT INTO monitor_meta (key, value) VALUES (?, ?)",
            [
                ("monitor_rule_fix_0_1_14", "applied"),
                ("last_expiry_refresh_date", "2026-07-22"),
            ],
        )

    indexed_at = repository.replace_snapshot(MonitorSnapshot())

    with sqlite3.connect(repository.database_path) as connection:
        metadata = dict(connection.execute("SELECT key, value FROM monitor_meta"))
    assert metadata["monitor_rule_fix_0_1_14"] == "applied"
    assert metadata["last_expiry_refresh_date"] == "2026-07-22"
    assert metadata["last_indexed_at"] == indexed_at


def test_repository_rule_fix_0_1_14_reuses_cached_food_license_text(tmp_path: Path) -> None:
    repository = MonitorRepository(tmp_path / "monitor.sqlite3")
    file_path = str(tmp_path / "不存在的食品证.pdf")
    certificate = MonitorCertificateDetail(
        sequence=1,
        certificate_type="食品生产许可证",
        key_date=None,
        expiry_date=None,
        status="pending",
        days_until_expiry=None,
        rule_code="FOOD_LICENSE_DATE_INCOMPLETE",
        evidence_page=2,
        evidence_label="许可证日期不完整",
        evidence_text="食品生产许可证只识别到一个日期，需人工确认。",
        evidence_source="ocr",
    )
    document = MonitorMergedDocument(
        batch_name="批次A",
        file_name="食品证.pdf",
        display_name="食品证",
        normalized_name="食品证",
        product_code=None,
        file_path=file_path,
        certificate_type="食品生产许可证",
        key_date=None,
        expiry_date=None,
        status="pending",
        days_until_expiry=None,
        rule_code="FOOD_LICENSE_DATE_INCOMPLETE",
        evidence_page=2,
        evidence_label="许可证日期不完整",
        evidence_text="食品生产许可证只识别到一个日期，需人工确认。",
        evidence_source="ocr",
        certificate_details=(certificate,),
    )
    repository.save_page_text_cache(
        file_path=file_path,
        file_size=123,
        modified_ns=456,
        sha256="cached-food-license",
        extractor_version="monitor-page-text-v4",
        page_text_json=json.dumps(
            [
                {
                    "page_number": 2,
                    "text": "食品生产许可证\n有效日期至：2028年02月08日",
                    "source": "ocr",
                }
            ],
            ensure_ascii=False,
        ),
    )
    repository.replace_snapshot(MonitorSnapshot(merged_documents=[document]))

    repository.refresh_expiry_statuses(today=date(2026, 7, 21))
    refreshed = repository.list_merged_documents()

    assert len(refreshed) == 1
    assert refreshed[0].expiry_date == "2028-02-08"
    assert refreshed[0].status == "normal"
    assert refreshed[0].rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"
    with sqlite3.connect(repository.database_path) as connection:
        marker = connection.execute(
            "SELECT value FROM monitor_meta WHERE key = 'monitor_rule_fix_0_1_14'"
        ).fetchone()
        events_before = connection.execute(
            "SELECT COUNT(*) FROM monitor_record_events WHERE action = '应用0.1.14监控规则修复'"
        ).fetchone()[0]
    assert marker is not None

    repository.refresh_expiry_statuses(today=date(2026, 7, 21))
    with sqlite3.connect(repository.database_path) as connection:
        events_after = connection.execute(
            "SELECT COUNT(*) FROM monitor_record_events WHERE action = '应用0.1.14监控规则修复'"
        ).fetchone()[0]
    assert events_before == 1
    assert events_after == events_before


def test_repository_migrates_existing_database_for_company_fields(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy-monitor.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """CREATE TABLE monitor_merged_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_name TEXT NOT NULL,
            file_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            product_code TEXT,
            file_path TEXT NOT NULL,
            certificate_type TEXT NOT NULL,
            key_date TEXT,
            expiry_date TEXT,
            status TEXT NOT NULL,
            days_until_expiry INTEGER,
            rule_code TEXT NOT NULL,
            evidence_page INTEGER,
            evidence_label TEXT,
            evidence_text TEXT,
            evidence_source TEXT,
            indexed_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """INSERT INTO monitor_merged_documents (
            batch_name,file_name,display_name,normalized_name,file_path,
            certificate_type,status,rule_code,indexed_at
            ) VALUES ('旧批次','旧文件.pdf','旧文件','旧文件','D:/旧文件.pdf',
            '待确认','pending','DATE_CONFIRMATION_REQUIRED','2026-07-20T12:00:00')"""
        )

    repository = MonitorRepository(database_path)
    repository.ensure_schema()
    records = repository.list_merged_documents()

    assert len(records) == 1
    assert records[0].file_name == "旧文件.pdf"
    assert records[0].business_company_name is None
    assert records[0].report_party_names == ()
    assert records[0].company_match_status == "pending"


def test_refresh_monitor_index_incremental_only_extracts_changed_merged_pdfs(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    batch_dir = paths.completed_archives / "合并完成" / "批次A"
    batch_dir.mkdir(parents=True, exist_ok=True)
    first_pdf = batch_dir / "白菜.pdf"
    second_pdf = batch_dir / "白酒.pdf"
    first_pdf.write_bytes(b"first")
    second_pdf.write_bytes(b"second")
    calls: list[str] = []

    def extractor(path: Path) -> list[MonitorPageText]:
        calls.append(path.name)
        return [
            MonitorPageText(
                page_number=1,
                text="检测报告\n签发日期 2026年07月01日",
                source="ocr",
            )
        ]

    first = refresh_monitor_index_incremental(paths, "task-first", extractor=extractor)
    assert first.changed_count == 2
    assert calls == ["白菜.pdf", "白酒.pdf"]

    calls.clear()
    second = refresh_monitor_index_incremental(paths, "task-second", extractor=extractor)
    assert second.changed_count == 0
    assert calls == []

    previous = first_pdf.stat()
    first_pdf.write_bytes(b"first changed")
    bump = previous.st_mtime_ns + 2_000_000_000
    import os

    os.utime(first_pdf, ns=(bump, bump))

    calls.clear()
    third = refresh_monitor_index_incremental(paths, "task-third", extractor=extractor)
    assert third.changed_count == 1
    assert calls == ["白菜.pdf"]


def test_refresh_monitor_index_incremental_preserves_isolated_records(tmp_path: Path) -> None:
    from app.services import isolation_cleanup_service
    from tests.unit.test_isolation_cleanup_service import _create_isolated_record

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)
    isolation_cleanup_service.isolate_expired_archives(paths)

    result = refresh_monitor_index_incremental(
        paths,
        "task-refresh",
        extractor=lambda _path: [
            MonitorPageText(page_number=1, text="检测报告\n签发日期 2026年07月01日")
        ],
    )
    refreshed = MonitorRepository(monitor_database_path(paths)).get_record_detail(record_id)

    assert result.changed_count == 0
    assert refreshed is not None
    assert refreshed.record.isolation_state == "isolated"
    assert "隔离区" in refreshed.record.file_path


def test_extract_product_bag_pages_uses_monitor_ocr_runtime_when_forced_pages_needed(
    tmp_path: Path,
) -> None:
    from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

    pdf_path = tmp_path / "scan-needed.pdf"
    pdf_path.write_bytes(b"pdf")
    ledger_paths = ProjectPaths(tmp_path / "ledger-project")
    ledger_paths.initialize()
    ledger = UnifiedLedger(unified_ledger_path(ledger_paths))
    ledger.ensure_schema()
    calls: dict[str, object] = {}

    def text_extractor(_path: Path) -> list[MonitorPageText]:
        return [MonitorPageText(page_number=1, text="", source="text")]

    def fake_runtime_loader(runtime_root: str | Path):
        calls["runtime_root"] = Path(runtime_root)
        return type(
            "Runtime",
            (),
            {
                "engine": object(),
                "profile_id": "rapidocr-profile",
                "engine_version": "3.9.1",
                "backend_version": "1.27.0",
                "runtime_session_id": "session-001",
                "detection_model_hash": "det-sha",
                "recognition_model_hash": "rec-sha",
                "dictionary_hash": "dict-sha",
            },
        )()

    def fake_render(_path: Path, page_indexes: list[int], *, max_long_side: int):
        calls["page_indexes"] = list(page_indexes)
        calls["max_long_side"] = max_long_side
        return {0: [[0]]}

    def fake_recognize_monitor_page_cached(**kwargs):
        calls["cache_root"] = kwargs["cache_service"].cache_root
        calls["cache_profile_id"] = kwargs["cache_profile_id"]
        return type(
            "Result",
            (),
            {
                "page_number": 1,
                "text_source": "rapidocr",
                "runtime_session_id": "session-001",
                "profile_id": "rapidocr-profile",
                "render_dpi": 200,
                "rotation": 0,
                "preprocess_version": "monitor-page-v1",
                "elapsed_ms": 12.5,
                "cache_hit": False,
                "cache_origin_engine": None,
                "cache_profile_id": None,
                "lines": (
                    {"text": "检测报告", "score": 0.98, "box": [[1, 2], [3, 2], [3, 4], [1, 4]]},
                    {
                        "text": "签发日期 2026年07月01日",
                        "score": 0.96,
                        "box": [[1, 5], [3, 5], [3, 7], [1, 7]],
                    },
                ),
            },
        )()

    from app.services import monitor_index_service as service

    original_render = service.render_pdf_pages_for_ocr
    original_recognize = service.recognize_monitor_page_cached
    service.render_pdf_pages_for_ocr = fake_render
    service.recognize_monitor_page_cached = fake_recognize_monitor_page_cached
    try:
        pages = extract_product_bag_pages(
            pdf_path,
            ledger=ledger,
            text_extractor=text_extractor,
            monitor_ocr_runtime_root=tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5",
            monitor_ocr_cache_root=tmp_path / "cache" / "monitor-ocr",
            monitor_ocr_runtime_loader=fake_runtime_loader,
        )
    finally:
        service.render_pdf_pages_for_ocr = original_render
        service.recognize_monitor_page_cached = original_recognize

    assert calls["runtime_root"] == tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    assert calls["cache_root"] == (tmp_path / "cache" / "monitor-ocr").resolve()
    assert calls["page_indexes"] == [0]
    assert calls["max_long_side"] == 1900
    assert isinstance(calls["cache_profile_id"], str)
    assert pages[0].source == "rapidocr"
    assert any(item.source_type == "rapidocr" for item in pages[0].evidences)
    ocr_evidence = next(item for item in pages[0].evidences if item.source_type == "rapidocr")
    assert ocr_evidence.source_version == "rapidocr-profile"
    assert "签发日期 2026年07月01日" in pages[0].text
