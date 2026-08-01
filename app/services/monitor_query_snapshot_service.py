from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from app.core.paths import ProjectPaths
from app.services.official_ledger_query_service import (
    OfficialCertificateRecord,
    OfficialLedgerExcelExport,
    OfficialLedgerResolver,
    OfficialProductRecord,
    create_official_ledger_excel_from_products,
    official_product_pending_reasons,
    official_product_review_status,
    official_product_summary,
)

DEFAULT_QUERY_SNAPSHOT_TTL = timedelta(hours=8)
DEFAULT_MAX_QUERY_SNAPSHOT_PRODUCTS = 5000
DEFAULT_MAX_ACTIVE_QUERY_SNAPSHOTS = 50


class MonitorQuerySnapshotError(RuntimeError):
    pass


class SnapshotExpiredError(MonitorQuerySnapshotError):
    pass


class SnapshotQueryConflictError(MonitorQuerySnapshotError):
    pass


class SnapshotLimitExceededError(MonitorQuerySnapshotError):
    pass


@dataclass(frozen=True)
class MonitorQuerySnapshotFilters:
    keyword: str | None = None
    status: tuple[str, ...] = ()
    review_status: tuple[str, ...] = ()
    pending_reason: str | None = None
    certificate_type: str | None = None
    certificate_types: tuple[str, ...] = ()


@dataclass(frozen=True)
class MonitorQuerySnapshotSort:
    field: str = "earliest_expiry_date"
    direction: str = "asc"


@dataclass(frozen=True)
class MonitorQueryExportArtifact:
    format: str
    relative_path: str
    sha256: str
    product_count: int
    certificate_count: int
    generated_at: str
    download_name: str


@dataclass(frozen=True)
class MonitorQuerySnapshot:
    snapshot_id: str
    created_at: str
    expires_at: str
    status_as_of_date: str
    date_ruleset_version: str
    result_version_set: tuple[str, ...]
    filters: MonitorQuerySnapshotFilters
    sort: MonitorQuerySnapshotSort
    product_count: int
    certificate_count: int
    products: tuple[OfficialProductRecord, ...]
    exports: tuple[MonitorQueryExportArtifact, ...] = field(default_factory=tuple)


def monitor_query_snapshot_root(paths: ProjectPaths) -> Path:
    return paths.system_data / "monitor-query-snapshots"


def monitor_query_snapshot_metadata_path(paths: ProjectPaths, snapshot_id: str) -> Path:
    return monitor_query_snapshot_root(paths) / "snapshots" / f"{snapshot_id}.json"


def monitor_query_snapshot_export_path(
    paths: ProjectPaths,
    snapshot_id: str,
    export_format: str = "xlsx",
) -> Path:
    return monitor_query_snapshot_root(paths) / "exports" / f"{snapshot_id}.{export_format}"


def create_monitor_query_snapshot(
    paths: ProjectPaths,
    *,
    keyword: str | None = None,
    status: tuple[str, ...] = (),
    review_status: tuple[str, ...] = (),
    pending_reason: str | None = None,
    certificate_type: str | None = None,
    certificate_types: tuple[str, ...] = (),
    status_as_of_date: str | None = None,
    sort_field: str = "earliest_expiry_date",
    sort_direction: str = "asc",
) -> MonitorQuerySnapshot:
    filtered = _filter_products(
        OfficialLedgerResolver(paths).snapshot().products,
        keyword=keyword,
        status=status,
        review_status=review_status,
        pending_reason=pending_reason,
        certificate_type=certificate_type,
        certificate_types=certificate_types,
    )
    sorted_products = _sort_products(
        filtered,
        field=sort_field,
        direction=sort_direction,
    )
    resolver_snapshot = OfficialLedgerResolver(paths).snapshot()
    return persist_monitor_query_snapshot(
        paths,
        products=sorted_products,
        result_version_set=resolver_snapshot.rule_version_ids,
        status_as_of_date=status_as_of_date or date.today().isoformat(),
        filters=MonitorQuerySnapshotFilters(
            keyword=(None if not keyword else keyword.strip()),
            status=tuple(dict.fromkeys(status)),
            review_status=tuple(dict.fromkeys(review_status)),
            pending_reason=(None if not pending_reason else pending_reason.strip()),
            certificate_type=certificate_type,
            certificate_types=tuple(dict.fromkeys(certificate_types)),
        ),
        sort=MonitorQuerySnapshotSort(field=sort_field, direction=sort_direction),
    )


def persist_monitor_query_snapshot(
    paths: ProjectPaths,
    *,
    products: tuple[OfficialProductRecord, ...],
    result_version_set: tuple[str, ...],
    status_as_of_date: str,
    filters: MonitorQuerySnapshotFilters | None = None,
    sort: MonitorQuerySnapshotSort | None = None,
    expires_at: str | None = None,
) -> MonitorQuerySnapshot:
    _cleanup_expired_query_snapshots(paths)
    active_count = len(list((monitor_query_snapshot_root(paths) / "snapshots").glob("*.json")))
    if active_count >= DEFAULT_MAX_ACTIVE_QUERY_SNAPSHOTS:
        raise SnapshotLimitExceededError("活动查询快照数量已达上限，请稍后重试。")
    if len(products) > DEFAULT_MAX_QUERY_SNAPSHOT_PRODUCTS:
        raise SnapshotLimitExceededError("当前查询结果超过快照安全上限，请先缩小范围。")
    snapshots_dir = monitor_query_snapshot_root(paths) / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    snapshot_id = f"QSNP-{uuid4().hex}"
    now = _now()
    selected_filters = filters or MonitorQuerySnapshotFilters()
    selected_sort = sort or MonitorQuerySnapshotSort()
    snapshot = MonitorQuerySnapshot(
        snapshot_id=snapshot_id,
        created_at=now.isoformat(timespec="seconds"),
        expires_at=expires_at or (now + DEFAULT_QUERY_SNAPSHOT_TTL).isoformat(timespec="seconds"),
        status_as_of_date=status_as_of_date,
        date_ruleset_version=_date_ruleset_version(result_version_set),
        result_version_set=tuple(result_version_set),
        filters=selected_filters,
        sort=selected_sort,
        product_count=len(products),
        certificate_count=sum(len(item.certificates) for item in products),
        products=tuple(products),
    )
    _write_snapshot(paths, snapshot)
    return snapshot


def load_monitor_query_snapshot(
    paths: ProjectPaths,
    snapshot_id: str,
    *,
    allow_expired: bool = False,
) -> MonitorQuerySnapshot:
    metadata_path = monitor_query_snapshot_metadata_path(paths, snapshot_id)
    if not metadata_path.is_file():
        raise SnapshotExpiredError("查询快照不存在，请刷新监控结果后重试。")
    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    snapshot = _snapshot_from_payload(payload)
    if not allow_expired and _is_expired(snapshot.expires_at):
        raise SnapshotExpiredError("查询快照已过期，请刷新监控结果后重试。")
    return snapshot


def assert_monitor_query_snapshot_matches(
    snapshot: MonitorQuerySnapshot,
    *,
    keyword: str | None = None,
    status: tuple[str, ...] | None = None,
    review_status: tuple[str, ...] | None = None,
    pending_reason: str | None = None,
    certificate_type: str | None = None,
    certificate_types: tuple[str, ...] | None = None,
    status_as_of_date: str | None = None,
    sort_field: str | None = None,
    sort_direction: str | None = None,
) -> None:
    if keyword is not None and (keyword.strip() or None) != snapshot.filters.keyword:
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if status is not None and tuple(dict.fromkeys(status)) != snapshot.filters.status:
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if (
        review_status is not None
        and tuple(dict.fromkeys(review_status)) != snapshot.filters.review_status
    ):
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if (
        pending_reason is not None
        and (pending_reason.strip() or None) != snapshot.filters.pending_reason
    ):
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if certificate_type is not None and certificate_type != snapshot.filters.certificate_type:
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if (
        certificate_types is not None
        and tuple(dict.fromkeys(certificate_types)) != snapshot.filters.certificate_types
    ):
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if status_as_of_date is not None and status_as_of_date != snapshot.status_as_of_date:
        raise SnapshotQueryConflictError("当前导出条件与查询快照不一致，请先刷新监控结果。")
    if sort_field is not None and sort_field != snapshot.sort.field:
        raise SnapshotQueryConflictError("当前导出排序与查询快照不一致，请先刷新监控结果。")
    if sort_direction is not None and sort_direction != snapshot.sort.direction:
        raise SnapshotQueryConflictError("当前导出排序与查询快照不一致，请先刷新监控结果。")


def export_monitor_query_snapshot_excel(
    paths: ProjectPaths,
    snapshot_id: str,
) -> OfficialLedgerExcelExport:
    snapshot = load_monitor_query_snapshot(paths, snapshot_id, allow_expired=True)
    cached = next((item for item in snapshot.exports if item.format == "xlsx"), None)
    if cached is not None:
        export_path = (monitor_query_snapshot_root(paths) / cached.relative_path).resolve()
        if export_path.is_file():
            return OfficialLedgerExcelExport(
                path=export_path,
                product_count=cached.product_count,
                certificate_count=cached.certificate_count,
                sha256=cached.sha256,
                download_name=cached.download_name,
            )
    if _is_expired(snapshot.expires_at):
        raise SnapshotExpiredError("查询快照已过期，请刷新监控结果后重试。")
    export_path = monitor_query_snapshot_export_path(paths, snapshot.snapshot_id)
    export_path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = _now().isoformat(timespec="seconds")
    download_name = (
        f"监控台账_{snapshot.status_as_of_date.replace('-', '')}_"
        f"{snapshot.snapshot_id[-8:]}_{generated_at[:19].replace('-', '').replace(':', '').replace('T', '_')}.xlsx"
    )
    export = create_official_ledger_excel_from_products(
        paths,
        snapshot.products,
        output_name=f"{snapshot.snapshot_id}.xlsx",
        download_name=download_name,
        query_snapshot_id=snapshot.snapshot_id,
        status_as_of_date=snapshot.status_as_of_date,
    )
    shutil.move(str(export.path), export_path)
    persisted = OfficialLedgerExcelExport(
        path=export_path,
        product_count=export.product_count,
        certificate_count=export.certificate_count,
        sha256=export.sha256,
        download_name=download_name,
    )
    artifact = MonitorQueryExportArtifact(
        format="xlsx",
        relative_path=export_path.relative_to(monitor_query_snapshot_root(paths)).as_posix(),
        sha256=persisted.sha256,
        product_count=persisted.product_count,
        certificate_count=persisted.certificate_count,
        generated_at=generated_at,
        download_name=download_name,
    )
    _write_snapshot(
        paths,
        MonitorQuerySnapshot(
            snapshot_id=snapshot.snapshot_id,
            created_at=snapshot.created_at,
            expires_at=snapshot.expires_at,
            status_as_of_date=snapshot.status_as_of_date,
            date_ruleset_version=snapshot.date_ruleset_version,
            result_version_set=snapshot.result_version_set,
            filters=snapshot.filters,
            sort=snapshot.sort,
            product_count=snapshot.product_count,
            certificate_count=snapshot.certificate_count,
            products=snapshot.products,
            exports=(*snapshot.exports, artifact),
        )
    )
    return persisted


def _write_snapshot(paths: ProjectPaths, snapshot: MonitorQuerySnapshot) -> None:
    metadata_path = monitor_query_snapshot_metadata_path(paths, snapshot.snapshot_id)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps(asdict(snapshot), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _snapshot_from_payload(payload: dict[str, object]) -> MonitorQuerySnapshot:
    filters_payload = dict(payload.get("filters") or {})
    sort_payload = dict(payload.get("sort") or {})
    products = tuple(_product_from_payload(item) for item in payload.get("products", []))
    exports = tuple(
        MonitorQueryExportArtifact(
            format=str(item["format"]),
            relative_path=str(item["relative_path"]),
            sha256=str(item["sha256"]),
            product_count=int(item["product_count"]),
            certificate_count=int(item["certificate_count"]),
            generated_at=str(item["generated_at"]),
            download_name=str(item["download_name"]),
        )
        for item in payload.get("exports", [])
    )
    return MonitorQuerySnapshot(
        snapshot_id=str(payload["snapshot_id"]),
        created_at=str(payload["created_at"]),
        expires_at=str(payload["expires_at"]),
        status_as_of_date=str(payload["status_as_of_date"]),
        date_ruleset_version=str(payload["date_ruleset_version"]),
        result_version_set=tuple(str(item) for item in payload.get("result_version_set", [])),
        filters=MonitorQuerySnapshotFilters(
            keyword=(
                None if filters_payload.get("keyword") in (None, "") else str(filters_payload["keyword"])
            ),
            status=tuple(str(item) for item in filters_payload.get("status", [])),
            review_status=tuple(
                str(item) for item in filters_payload.get("review_status", [])
            ),
            pending_reason=(
                None
                if filters_payload.get("pending_reason") in (None, "")
                else str(filters_payload["pending_reason"])
            ),
            certificate_type=(
                None
                if filters_payload.get("certificate_type") in (None, "")
                else str(filters_payload["certificate_type"])
            ),
            certificate_types=tuple(
                str(item) for item in filters_payload.get("certificate_types", [])
            ),
        ),
        sort=MonitorQuerySnapshotSort(
            field=str(sort_payload.get("field", "earliest_expiry_date")),
            direction=str(sort_payload.get("direction", "asc")),
        ),
        product_count=int(payload["product_count"]),
        certificate_count=int(payload["certificate_count"]),
        products=products,
        exports=exports,
    )


def _product_from_payload(payload: dict[str, object]) -> OfficialProductRecord:
    return OfficialProductRecord(
        product_id=str(payload["product_id"]),
        product_name=str(payload["product_name"]),
        product_code=(
            None if payload.get("product_code") in (None, "") else str(payload["product_code"])
        ),
        document_version_id=str(payload["document_version_id"]),
        file_name=str(payload["file_name"]),
        file_path=str(payload["file_path"]),
        sha256=str(payload["sha256"]),
        processing_run_id=str(payload["processing_run_id"]),
        rule_version_id=str(payload["rule_version_id"]),
        pending_new_version=bool(payload["pending_new_version"]),
        fields={str(key): str(value) for key, value in dict(payload.get("fields") or {}).items()},
        certificates=tuple(
            OfficialCertificateRecord(
                certificate_id=str(item["certificate_id"]),
                slot_type=str(item["slot_type"]),
                certificate_type=str(item["certificate_type"]),
                validity_status=str(item["validity_status"]),
                usage_status=str(item["usage_status"]),
                review_status=str(item.get("review_status", "not_required")),
                page_numbers=tuple(int(value) for value in item.get("page_numbers", [])),
                pending_reasons=tuple(
                    str(value) for value in item.get("pending_reasons", [])
                ),
                fields={
                    str(key): str(value)
                    for key, value in dict(item.get("fields") or {}).items()
                },
            )
            for item in payload.get("certificates", [])
        ),
        pending_reasons=tuple(str(item) for item in payload.get("pending_reasons", [])),
        open_issues=tuple(str(item) for item in payload.get("open_issues", [])),
        pending_pages=tuple(str(item) for item in payload.get("pending_pages", [])),
        updated_at=(
            None if payload.get("updated_at") in (None, "") else str(payload.get("updated_at"))
        ),
    )


def _filter_products(
    products: tuple[OfficialProductRecord, ...],
    *,
    keyword: str | None,
    status: tuple[str, ...],
    review_status: tuple[str, ...],
    pending_reason: str | None,
    certificate_type: str | None,
    certificate_types: tuple[str, ...],
) -> tuple[OfficialProductRecord, ...]:
    selected = products
    normalized_keyword = "" if not keyword else keyword.strip().casefold()
    if normalized_keyword:
        selected = tuple(
            item
            for item in selected
            if normalized_keyword
            in " ".join(
                [
                    item.product_name,
                    item.product_code or "",
                    item.file_name,
                    *item.fields.values(),
                    *official_product_pending_reasons(item),
                ]
            ).casefold()
        )
    if status:
        allowed = set(status)
        selected = tuple(
            item
            for item in selected
            if official_product_summary(item).overall_status in allowed
        )
    if review_status:
        allowed_review = set(review_status)
        selected = tuple(
            item
            for item in selected
            if official_product_review_status(item) in allowed_review
        )
    if pending_reason:
        normalized_reason = pending_reason.strip().casefold()
        selected = tuple(
            item
            for item in selected
            if any(
                normalized_reason in reason.casefold()
                for reason in official_product_pending_reasons(item)
            )
        )
    if certificate_type:
        selected = tuple(
            item
            for item in selected
            if any(cert.certificate_type == certificate_type for cert in item.certificates)
        )
    if certificate_types:
        allowed_types = set(certificate_types)
        selected = tuple(
            item
            for item in selected
            if any(cert.certificate_type in allowed_types for cert in item.certificates)
        )
    return selected


def _sort_products(
    products: tuple[OfficialProductRecord, ...],
    *,
    field: str,
    direction: str,
) -> tuple[OfficialProductRecord, ...]:
    if field not in {
        "earliest_expiry_date",
        "product_name",
        "product_code",
        "review_status",
        "updated_at",
    }:
        raise SnapshotQueryConflictError("当前排序字段不受支持，请刷新监控结果。")
    if direction not in {"asc", "desc"}:
        raise SnapshotQueryConflictError("当前排序方向不受支持，请刷新监控结果。")
    reverse = direction == "desc"
    def sort_key(item: OfficialProductRecord) -> tuple[object, ...]:
        summary = official_product_summary(item)
        primary: object
        if field == "product_name":
            primary = item.product_name
        elif field == "product_code":
            primary = item.product_code or ""
        elif field == "review_status":
            primary = official_product_review_status(item)
        elif field == "updated_at":
            primary = item.updated_at or ""
        else:
            primary = summary.food_license_expiry_date or "9999-12-31"
        return (primary, item.product_name, item.product_id)
    return tuple(
        sorted(
            products,
            key=sort_key,
            reverse=reverse,
        )
    )


def _date_ruleset_version(result_version_set: tuple[str, ...]) -> str:
    return "monitor-date-rules:" + ",".join(result_version_set)


def _cleanup_expired_query_snapshots(paths: ProjectPaths) -> None:
    snapshots_dir = monitor_query_snapshot_root(paths) / "snapshots"
    if not snapshots_dir.is_dir():
        return
    for metadata_path in snapshots_dir.glob("*.json"):
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            expires_at = str(payload["expires_at"])
        except Exception:
            continue
        if _is_expired(expires_at):
            metadata_path.unlink(missing_ok=True)


def _is_expired(expires_at: str) -> bool:
    return datetime.fromisoformat(expires_at) <= _now()


def _now() -> datetime:
    return datetime.now().astimezone()
