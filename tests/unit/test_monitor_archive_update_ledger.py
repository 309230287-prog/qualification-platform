from __future__ import annotations

from datetime import date
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.monitor_index_service import monitor_database_path, update_monitor_after_archive
from app.services.monitor_repository import MonitorRepository
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def test_archive_update_refreshes_monitor_database_and_unified_product_bag_ledger(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    batch_dir = paths.completed_archives / "合并完成" / "20260724_资质整理"
    pdf_path = batch_dir / "白菜.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"fake-pdf-payload")

    from app.services import monitor_index_service

    monkeypatch.setattr(
        monitor_index_service,
        "date",
        type("FrozenDate", (), {"today": staticmethod(lambda: date(2026, 7, 24))}),
    )
    monkeypatch.setattr(
        monitor_index_service.CachedMonitorPageTextProvider,
        "__call__",
        lambda self, path: [
            monitor_index_service.MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            monitor_index_service.MonitorPageText(
                page_number=2,
                text="食品生产许可证\n生产者名称 广州市测试食品有限公司\n有效期至 2028年06月30日",
            ),
            monitor_index_service.MonitorPageText(
                page_number=3,
                text="检测报告\n委托单位 广州市测试食品有限公司\n报告签发日期 2026年07月01日",
            ),
            monitor_index_service.MonitorPageText(
                page_number=4,
                text="其他资料\n授权经销本产品",
            ),
        ],
    )

    snapshot = update_monitor_after_archive(paths, merged_archive_dir=batch_dir)

    records = MonitorRepository(monitor_database_path(paths)).list_merged_documents()
    assert len(snapshot.merged_documents) == 1
    assert [record.display_name for record in records] == ["白菜"]
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        products = connection.execute("SELECT display_name FROM products").fetchall()
        slots = connection.execute(
            "SELECT slot_type FROM product_certificate_slots ORDER BY slot_order"
        ).fetchall()
        certificates = connection.execute(
            "SELECT certificate_type FROM certificate_instances ORDER BY sequence"
        ).fetchall()

    assert [tuple(row) for row in products] == [("白菜",)]
    assert [tuple(row) for row in slots] == [
        ("business_license",),
        ("food_production_license",),
        ("food_operation_license",),
        ("food_related",),
        ("inspection_report",),
        ("other_materials",),
    ]
    assert [tuple(row) for row in certificates] == [
        ("business_license",),
        ("food_production_license",),
        ("inspection_report",),
        ("unknown_document",),
    ]
