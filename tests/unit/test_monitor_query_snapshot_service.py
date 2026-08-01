from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.paths import ProjectPaths
from app.services.monitor_query_snapshot_service import (
    MonitorQuerySnapshotFilters,
    MonitorQuerySnapshotSort,
    SnapshotQueryConflictError,
    assert_monitor_query_snapshot_matches,
    create_monitor_query_snapshot,
)
from app.services.official_ledger_query_service import (
    OfficialCertificateRecord,
    OfficialLedgerSnapshot,
    OfficialProductRecord,
)


def _snapshot_products() -> tuple[OfficialProductRecord, ...]:
    return (
        OfficialProductRecord(
            product_id="PROD-001",
            product_name="阿胶糕",
            product_code="P001",
            document_version_id="DOCV-001",
            file_name="阿胶糕.pdf",
            file_path=str(Path(r"D:\工作区\合并完成\批次A\阿胶糕.pdf")),
            sha256="a" * 64,
            processing_run_id="RUN-001",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "阿胶食品有限公司"},
            certificates=(
                OfficialCertificateRecord(
                    certificate_id="CERT-001",
                    slot_type="business_license",
                    certificate_type="business_license",
                    validity_status="normal",
                    usage_status="usable",
                    review_status="confirmed",
                    page_numbers=(1,),
                    pending_reasons=(),
                    fields={"company_name": "阿胶食品有限公司"},
                ),
            ),
            pending_reasons=(),
            open_issues=(),
            pending_pages=(),
            updated_at="2026-07-30T09:00:00+08:00",
        ),
        OfficialProductRecord(
            product_id="PROD-002",
            product_name="陈皮丸",
            product_code="P002",
            document_version_id="DOCV-002",
            file_name="陈皮丸.pdf",
            file_path=str(Path(r"D:\工作区\合并完成\批次A\陈皮丸.pdf")),
            sha256="b" * 64,
            processing_run_id="RUN-002",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "陈皮食品有限公司"},
            certificates=(
                OfficialCertificateRecord(
                    certificate_id="CERT-002",
                    slot_type="food_production_license",
                    certificate_type="food_production_license",
                    validity_status="pending",
                    usage_status="usable",
                    review_status="needs_review",
                    page_numbers=(2, 3),
                    pending_reasons=("许可证附页待确认",),
                    fields={
                        "company_name": "陈皮食品有限公司",
                        "expiry_date": "2027-10-01",
                    },
                ),
            ),
            pending_reasons=("许可证附页待确认",),
            open_issues=("关键页待复核",),
            pending_pages=("第 3 页待重新归页",),
            updated_at="2026-07-30T09:05:00+08:00",
        ),
        OfficialProductRecord(
            product_id="PROD-003",
            product_name="枸杞原浆",
            product_code="P003",
            document_version_id="DOCV-003",
            file_name="枸杞原浆.pdf",
            file_path=str(Path(r"D:\工作区\合并完成\批次A\枸杞原浆.pdf")),
            sha256="c" * 64,
            processing_run_id="RUN-003",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "枸杞食品有限公司"},
            certificates=(
                OfficialCertificateRecord(
                    certificate_id="CERT-003",
                    slot_type="inspection_report",
                    certificate_type="inspection_report",
                    validity_status="pending",
                    usage_status="usable",
                    review_status="needs_review",
                    page_numbers=(4,),
                    pending_reasons=("许可证附页待确认",),
                    fields={
                        "company_name": "枸杞食品有限公司",
                        "report_date": "2026-07-20",
                    },
                ),
            ),
            pending_reasons=("许可证附页待确认",),
            open_issues=(),
            pending_pages=(),
            updated_at="2026-07-30T09:10:00+08:00",
        ),
    )


def test_create_query_snapshot_supports_multi_certificate_filters_review_status_and_sort(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()

    from app.services import monitor_query_snapshot_service as service

    monkeypatch.setattr(
        service,
        "OfficialLedgerResolver",
        lambda _paths: SimpleNamespace(
            snapshot=lambda: OfficialLedgerSnapshot(
                products=_snapshot_products(),
                rule_version_ids=("RULE-OFFICIAL",),
            )
        ),
    )

    snapshot = create_monitor_query_snapshot(
        paths,
        review_status=("needs_review",),
        pending_reason="许可证附页待确认",
        certificate_types=("food_production_license", "inspection_report"),
        sort_field="product_name",
        sort_direction="desc",
    )

    assert snapshot.filters.review_status == ("needs_review",)
    assert snapshot.filters.pending_reason == "许可证附页待确认"
    assert snapshot.filters.certificate_types == (
        "food_production_license",
        "inspection_report",
    )
    assert snapshot.sort.field == "product_name"
    assert snapshot.sort.direction == "desc"
    assert [product.product_id for product in snapshot.products] == ["PROD-002", "PROD-003"]


def test_query_snapshot_match_rejects_changed_review_filter_and_sort(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()

    from app.services.monitor_query_snapshot_service import persist_monitor_query_snapshot

    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_snapshot_products()[1:],
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
        filters=MonitorQuerySnapshotFilters(
            review_status=("needs_review",),
            pending_reason="许可证附页待确认",
            certificate_types=("food_production_license", "inspection_report"),
        ),
        sort=MonitorQuerySnapshotSort(field="product_name", direction="desc"),
    )

    with pytest.raises(SnapshotQueryConflictError):
        assert_monitor_query_snapshot_matches(
            snapshot,
            review_status=("confirmed",),
            certificate_types=("food_production_license", "inspection_report"),
            sort_field="product_name",
            sort_direction="desc",
        )
