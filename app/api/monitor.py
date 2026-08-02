from __future__ import annotations

from pathlib import Path
from threading import Thread
from uuid import uuid4

from fastapi import APIRouter, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.api.workspace import local_settings_store
from app.core.errors import AppError
from app.core.paths import ProjectPaths
from app.core.resources import resource_path
from app.core.version import APP_VERSION
from app.services.data_scope_service import DataScopeError, ResolvedDataScope, resolve_data_scope
from app.services.isolation_cleanup_service import (
    ExpiredArchiveIsolationError,
    IsolationCleanupError,
    clear_isolated_record,
    isolate_expired_archive_record,
    repair_legacy_usable_archive_states,
    restore_corrected_archive_record,
    sync_expired_archives,
)
from app.services.ledger_excel_export_service import (
    LedgerExportFilters,
    collect_ledger_export_rows,
    create_ledger_excel_export,
    remove_ledger_excel_export,
)
from app.services.local_ocr_service import build_monitor_ocr_environment_fingerprint
from app.services.monitor_current_version_service import (
    CurrentCertificateVersionResult,
    confirm_current_certificate_version,
    revoke_current_certificate_version,
)
from app.services.monitor_ingestion_service import (
    cancel_monitor_ingestion_event,
    list_monitor_ingestion_events,
    reconcile_monitor_archive_registrations,
    register_monitor_source,
    resolve_monitor_ingestion_event_identity,
    retry_monitor_ingestion_event,
)
from app.services.monitor_incremental_processing_service import (
    ensure_published_monitor_rule_version,
    process_incremental_archive_changes,
)
from app.services.monitor_index_service import (
    CachedMonitorPageTextProvider,
    _merged_document_from_record,
    extract_product_bag_pages,
    monitor_database_path,
    refresh_monitor_index_incremental,
    rescan_monitor_records,
)
from app.services.monitor_manual_review_service import (
    ManualFieldConfirmationResult,
    ManualFieldRevocationResult,
    confirm_manual_field,
    preview_shared_certificate_impact,
    revoke_manual_field_confirmation,
)
from app.services.monitor_ocr.runtime import inspect_monitor_ocr_runtime
from app.services.monitor_pending_page_review_service import (
    PendingPageAssignmentResult,
    PendingPageAssignmentRevocationResult,
    assign_pending_page_to_certificate,
    revoke_pending_page_assignment,
)
from app.services.monitor_query_snapshot_service import (
    SnapshotExpiredError,
    SnapshotLimitExceededError,
    SnapshotQueryConflictError,
    assert_monitor_query_snapshot_matches,
    create_monitor_query_snapshot,
    export_monitor_query_snapshot_excel,
    load_monitor_query_snapshot,
)
from app.services.monitor_product_bag_summary_service import (
    ProductBagSummary,
    fetch_product_bag_summary,
)
from app.services.monitor_repository import (
    MonitorCertificateRecord,
    MonitorRecord,
    MonitorRecordDetail,
    MonitorRepository,
)
from app.services.monitor_scan_snapshot_service import (
    MonitorScanTaskProgress,
    create_product_bag_scan_snapshot,
    fetch_scan_task_progress,
    request_scan_task_stop,
    resume_scan_task,
    run_product_bag_scan_task,
)
from app.services.monitor_status_service import MonitorTaskStatus, monitor_status_service
from app.services.official_ledger_query_service import (
    OFFICIAL_LEDGER_FIELD_MAPPING_VERSION,
    OfficialCertificateRecord,
    OfficialLedgerResolver,
    OfficialProductRecord,
    create_official_ledger_excel,
    official_monitor_record_detail_from_product_id,
    official_monitor_record_detail_from_products,
    official_monitor_record_detail_from_products_by_product_id,
    official_monitor_record_detail,
    official_monitor_records_from_products,
    official_monitor_records,
    official_product_certificate_name,
    official_product_pending_reasons,
    official_product_processing_status,
    official_product_review_status,
    official_product_status_counts,
    resolve_formal_data_source_mode,
)
from app.services.operation_log_service import operation_log_service
from app.services.remote_ledger_query_service import RemoteLedgerMonitorRepository
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

router = APIRouter()


class MonitorTaskResponse(BaseModel):
    task_id: str
    running: bool
    state: str
    stage: str
    completed: int
    total: int
    percent: int
    message: str
    started_at: str | None = None
    updated_at: str | None = None
    cancellable: bool = False
    current_item: str | None = None
    current_stage: str | None = None
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None
    failed_items: int = 0
    skipped_items: int = 0
    remaining_items: int = 0


class MonitorStatusResponse(BaseModel):
    repository_scope: str = "local"
    repository_names: list[str] = Field(default_factory=list)
    last_synced_at: str | None = None
    offline: bool = False
    available: bool
    state: str
    merged_document_count: int
    stamped_link_count: int
    source_link_count: int
    pending_path_count: int
    normal_count: int
    warning_count: int
    expired_count: int
    pending_count: int
    isolated_count: int = 0
    last_indexed_at: str | None = None
    task: MonitorTaskResponse | None = None


class MonitorOcrRuntimeResponse(BaseModel):
    ready: bool
    active: bool
    profile_id: str | None = None
    engine: str
    engine_package: str | None = None
    engine_version: str | None = None
    backend: str
    backend_version: str | None = None
    execution_providers: list[str] = Field(default_factory=list)
    detection_model_hash: str | None = None
    recognition_model_hash: str | None = None
    dictionary_hash: str | None = None
    network_download_allowed: bool = False
    fallback_allowed: bool = False
    initialized_at: str | None = None
    error_code: str | None = None
    error: str | None = None


class MonitorRebuildAcceptedResponse(BaseModel):
    task_id: str


class MonitorRefreshRequest(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=200)
    product_ids: list[str] = Field(default_factory=list)
    mode: str = Field(
        default="incremental",
        pattern="^(incremental|full|retry_failed)$",
    )
    overwrite_manual_confirmations: bool = False


class MonitorRecordResponse(BaseModel):
    record_id: int
    batch_name: str
    file_name: str
    display_name: str
    normalized_name: str
    product_code: str | None = None
    file_path: str
    certificate_type: str
    key_date: str | None = None
    expiry_date: str | None = None
    status: str
    days_until_expiry: int | None = None
    rule_code: str
    evidence_page: int | None = None
    evidence_label: str | None = None
    evidence_text: str | None = None
    evidence_source: str | None = None
    stamped_count: int = 0
    primary_stamp_name: str | None = None
    primary_stamped_file_path: str | None = None
    source_count: int = 0
    primary_source_path: str | None = None
    isolation_state: str = "active"
    isolated_at: str | None = None
    clear_after: str | None = None
    cleared_at: str | None = None
    confirmed_at: str | None = None
    note: str | None = None
    business_company_name: str | None = None
    report_party_names: tuple[str, ...] = ()
    report_party_fields: tuple[str, ...] = ()
    company_match_status: str = "pending"
    company_match_detail: str = ""
    business_license_status: str = "pending"
    food_license_expiry_date: str | None = None
    food_license_status: str = "pending"
    production_category: str | None = None
    licensed_scope: str | None = None
    report_company_name: str | None = None
    report_date: str | None = None
    report_status: str = "pending"
    missing_reasons: tuple[str, ...] = ()
    product_id: str | None = None
    document_version_id: str | None = None
    certificate_count: int = 0
    normal_count: int = 0
    warning_count: int = 0
    expired_count: int = 0
    pending_count: int = 0
    failed_count: int = 0
    processing_status: str | None = None
    review_status: str | None = None
    pending_reasons: tuple[str, ...] = ()
    result_version: str | None = None
    status_date: str | None = None
    updated_at: str | None = None


class MonitorRecordListResponse(BaseModel):
    repository_scope: str = "local"
    repository_names: list[str] = Field(default_factory=list)
    last_synced_at: str | None = None
    offline: bool = False
    query_snapshot_id: str | None = None
    result_version_set: list[str] = Field(default_factory=list)
    status_as_of_date: str | None = None
    total_products: int = 0
    total_certificates: int = 0
    page: int = 1
    page_size: int = 50
    total_pages: int = 1
    items: list[MonitorRecordResponse]


class MonitorRecordEventResponse(BaseModel):
    event_id: int
    file_path: str | None = None
    action: str
    outcome: str
    detail: str | None = None
    created_at: str


class MonitorCertificateResponse(BaseModel):
    detail_id: int
    sequence: int
    certificate_type: str
    certificate_name: str | None = None
    certificate_number: str | None = None
    company_name: str | None = None
    key_date: str | None = None
    issue_date: str | None = None
    expiry_date: str | None = None
    source_pages: tuple[int, ...] = ()
    long_term: bool = False
    status: str
    usage_status: str | None = None
    review_status: str | None = None
    pending_reasons: tuple[str, ...] = ()
    days_until_expiry: int | None = None
    rule_code: str
    evidence_page: int | None = None
    evidence_label: str | None = None
    evidence_text: str | None = None
    evidence_source: str | None = None


class MonitorRecordDetailResponse(BaseModel):
    query_snapshot_id: str | None = None
    latest: bool = False
    record: MonitorRecordResponse
    certificates: list[MonitorCertificateResponse]
    related_records: list[MonitorRecordResponse]
    events: list[MonitorRecordEventResponse]


class MonitorConfirmRequest(BaseModel):
    certificate_type: str | None = Field(default=None, max_length=80)
    key_date: str | None = Field(default=None, max_length=30)
    expiry_date: str | None = Field(default=None, max_length=30)
    business_company_name: str | None = Field(default=None, max_length=200)
    report_party_names: list[str] | None = Field(default=None, max_length=20)
    note: str | None = Field(default=None, max_length=300)


class MonitorClearRequest(BaseModel):
    note: str | None = Field(default=None, max_length=300)


class MonitorRetryRequest(BaseModel):
    record_ids: list[int] = Field(default_factory=list)


class MonitorRetryFailureResponse(BaseModel):
    record_id: int
    message: str


class MonitorRetryResponse(BaseModel):
    successes: list[MonitorRecordResponse]
    failures: list[MonitorRetryFailureResponse]


class MonitorIsolationSyncFailureResponse(BaseModel):
    record_id: int
    file_name: str
    message: str


class MonitorIsolationSyncResponse(BaseModel):
    repaired_count: int
    isolated_count: int
    failure_count: int
    failures: list[MonitorIsolationSyncFailureResponse]


class MonitorLedgerExportRequest(BaseModel):
    repository_scope: str | None = None
    query_snapshot_id: str | None = Field(default=None, max_length=120)
    keyword: str | None = Field(default=None, max_length=200)
    certificate_type: str | None = Field(default=None, max_length=80)
    certificate_types: list[str] = Field(default_factory=list, max_length=20)
    stamp_name: str | None = Field(default=None, max_length=120)
    archive_batch: str | None = Field(default=None, max_length=120)
    status: list[str] = Field(default_factory=list, max_length=8)
    review_status: list[str] = Field(default_factory=list, max_length=8)
    pending_reason: str | None = Field(default=None, max_length=200)
    archive_date_from: str | None = Field(default=None, max_length=10)
    archive_date_to: str | None = Field(default=None, max_length=10)
    status_as_of_date: str | None = Field(default=None, max_length=10)
    sort_field: str | None = Field(default=None, max_length=80)
    sort_direction: str | None = Field(default=None, pattern="^(asc|desc)$")


class MonitorManualFieldConfirmRequest(BaseModel):
    document_version_id: str = Field(min_length=1, max_length=160)
    certificate_id: str = Field(min_length=1, max_length=160)
    field_type: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=500)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    rule_version: str | None = Field(default=None, max_length=120)
    candidate_id: str | None = Field(default=None, max_length=160)
    scope: str = Field(default="current_product", max_length=40)
    affected_product_ids: list[str] = Field(default_factory=list, max_length=1000)
    expected_result_version: str | None = Field(default=None, max_length=160)
    expected_row_version: int | None = Field(default=None, ge=0)


class MonitorManualFieldConfirmResponse(BaseModel):
    review_id: str
    lock_id: str
    candidate_id: str
    before_value: str | None
    after_value: str
    lock_status: str
    scope: str
    affected_product_ids: tuple[str, ...]
    current_result_version: str | None = None
    current_result_row_version: int = 0


class MonitorSharedCertificateAffectedProductResponse(BaseModel):
    product_id: str
    product_name: str
    document_version_id: str
    certificate_id: str


class MonitorSharedCertificateImpactResponse(BaseModel):
    certificate_entity_id: str | None
    certificate_entity_version_id: str | None
    is_shared: bool
    products: tuple[MonitorSharedCertificateAffectedProductResponse, ...]


class MonitorManualFieldRevokeRequest(BaseModel):
    document_version_id: str = Field(min_length=1, max_length=160)
    certificate_id: str = Field(min_length=1, max_length=160)
    field_type: str = Field(min_length=1, max_length=80)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    rule_version: str | None = Field(default=None, max_length=120)
    expected_result_version: str | None = Field(default=None, max_length=160)
    expected_row_version: int | None = Field(default=None, ge=0)


class MonitorManualFieldRevokeResponse(BaseModel):
    review_id: str
    lock_id: str
    candidate_id: str
    before_value: str | None
    after_value: str | None
    lock_status: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


class MonitorPendingPageAssignRequest(BaseModel):
    processing_run_id: str = Field(min_length=1, max_length=160)
    document_version_id: str = Field(min_length=1, max_length=160)
    page_number: int = Field(gt=0)
    page_region_id: str | None = Field(default=None, max_length=160)
    certificate_id: str = Field(min_length=1, max_length=160)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    rule_version: str | None = Field(default=None, max_length=120)
    expected_result_version: str | None = Field(default=None, max_length=160)
    expected_row_version: int | None = Field(default=None, ge=0)


class MonitorPendingPageAssignResponse(BaseModel):
    review_id: str
    unclassified_page_id: str
    segment_id: str
    certificate_id: str
    review_status: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


class MonitorPendingPageRevokeRequest(BaseModel):
    assignment_review_id: str = Field(min_length=1, max_length=160)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    rule_version: str | None = Field(default=None, max_length=120)
    expected_result_version: str | None = Field(default=None, max_length=160)
    expected_row_version: int | None = Field(default=None, ge=0)


class MonitorPendingPageRevokeResponse(BaseModel):
    review_id: str
    assignment_review_id: str
    unclassified_page_id: str
    segment_id: str
    certificate_id: str
    review_status: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


class MonitorCurrentVersionConfirmRequest(BaseModel):
    certificate_id: str = Field(min_length=1, max_length=160)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    rule_version: str | None = Field(default=None, max_length=120)
    expected_result_version: str | None = Field(default=None, max_length=160)
    expected_row_version: int | None = Field(default=None, ge=0)


class MonitorCurrentVersionRevokeRequest(BaseModel):
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    rule_version: str | None = Field(default=None, max_length=120)
    expected_result_version: str | None = Field(default=None, max_length=160)
    expected_row_version: int | None = Field(default=None, ge=0)


class MonitorCurrentVersionResponse(BaseModel):
    product_id: str
    slot_type: str
    slot_id: str
    certificate_id: str | None
    occurrence_id: str | None
    selection_source: str
    selection_reason: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


class MonitorSourceRegistrationRequest(BaseModel):
    pdf_path: Path
    idempotency_key: str = Field(min_length=1, max_length=200)
    repository_id: str = Field(default="local", min_length=1, max_length=80)
    archive_kind: str = Field(default="merged", min_length=1, max_length=40)
    caller_pdf_hash: str | None = Field(default=None, min_length=64, max_length=64)
    caller_page_count: int | None = Field(default=None, gt=0)


class MonitorSourceRegistrationResponse(BaseModel):
    registration_event_id: str
    product_id: str | None = None
    document_version_id: str | None = None
    pdf_hash: str
    registration_status: str
    existing_task_id: str | None = None


class MonitorIngestionEventResponse(BaseModel):
    registration_event_id: str
    idempotency_key: str
    status: str
    file_name: str
    display_name: str
    normalized_name: str
    file_path: str
    relative_path: str
    pdf_hash: str
    page_count: int
    retry_count: int
    last_error: str | None = None
    next_retry_at: str | None = None
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None
    identity_conflict_reason: str | None = None
    candidate_product_ids: list[str] = Field(default_factory=list)
    resolution_action: str | None = None
    product_id: str | None = None
    document_version_id: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None
    cancelled_at: str | None = None
    is_dead_letter: bool = False


class MonitorIngestionEventListResponse(BaseModel):
    items: list[MonitorIngestionEventResponse]


class MonitorIngestionReconcileResponse(BaseModel):
    scanned_pdf_count: int
    enqueued_count: int


class MonitorIngestionIdentityResolutionRequest(BaseModel):
    action: str = Field(
        min_length=1,
        max_length=60,
        pattern="^(bind_existing_product|create_new_product|cancel_wrong_merge)$",
    )
    target_product_id: str | None = Field(default=None, min_length=1, max_length=120)


def _current_project_paths() -> ProjectPaths:
    try:
        project_root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        project_root = None
    if project_root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未完成项目初始化，请先选择项目根目录。",
            status_code=status.HTTP_409_CONFLICT,
        )
    return ProjectPaths(project_root)


def _resolve_scope(
    paths: ProjectPaths, requested_scope: str | None = None
) -> ResolvedDataScope:
    machine_scope = local_settings_store().load().active_repository
    selected_scope = requested_scope
    if selected_scope is None:
        selected_scope = None if machine_scope == "local" else machine_scope
    try:
        return resolve_data_scope(paths, selected_scope)
    except (DataScopeError, ValueError) as exc:
        raise AppError(
            code="REPOSITORY_SCOPE_UNAVAILABLE",
            message=str(exc),
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from None


def _repository(paths: ProjectPaths, scope: ResolvedDataScope | None = None):
    selected = scope or _resolve_scope(paths)
    if selected.mode == "standalone":
        repair_legacy_usable_archive_states(paths)
        return MonitorRepository(monitor_database_path(paths))
    return RemoteLedgerMonitorRepository(selected)


def _monitor_ocr_runtime_root(paths: ProjectPaths) -> Path:
    """解析监控 OCR 运行时目录，带工作区→项目内置回退链。

    工作区可能随时切换（安装版模式模型随工作区部署；源码模式模型在
    项目 runtime/ocr/）。优先用工作区内的运行时，缺失时回退项目内置，
    保证切换工作区不影响 OCR 可用性。
    """
    workspace_runtime = paths.resolve_relative(
        Path("runtime") / "ocr" / "rapidocr-ppocrv5"
    )
    if (workspace_runtime / "manifest.json").is_file():
        return workspace_runtime
    packaged_runtime = resource_path(Path("runtime") / "ocr" / "rapidocr-ppocrv5")
    if (packaged_runtime / "manifest.json").is_file():
        return packaged_runtime
    return workspace_runtime


def _monitor_ocr_trusted_manifest_path(paths: ProjectPaths) -> Path:
    del paths
    return resource_path(Path("app") / "services" / "monitor_ocr" / "trusted_manifest.json")


def _legacy_records_for_official_selection(
    paths: ProjectPaths,
    official_records: list[MonitorRecord],
) -> list[MonitorRecord]:
    legacy_records = _repository(paths).list_merged_documents()
    by_path: dict[str, list[MonitorRecord]] = {}
    for record in legacy_records:
        key = str(Path(record.file_path).resolve()).casefold()
        by_path.setdefault(key, []).append(record)

    selected: list[MonitorRecord] = []
    for official in official_records:
        path_matches = by_path.get(
            str(Path(official.file_path).resolve()).casefold(),
            [],
        )
        matches = path_matches
        if not matches:
            matches = [
                item
                for item in legacy_records
                if item.file_name == official.file_name
                and item.display_name == official.display_name
            ]
        if len(matches) == 1:
            selected.append(matches[0])
            continue
        if len(matches) > 1:
            raise AppError(
                code="MONITOR_RESCAN_SOURCE_NOT_UNIQUE",
                message=(
                    f"{official.file_name} 对应多条 OCR 扫描记录，"
                    "请先刷新资料库后再试。"
                ),
                status_code=status.HTTP_409_CONFLICT,
            )
        # 新流程（shadow_official）不维护旧监控快照：官方记录在快照中
        # 找不到时，把官方记录补齐到快照（返回的 record_id 供新旧两条
        # 重扫链路定位），不再报"无法唯一对应"（真实样本：1003海天苹果醋）。
        repository = _repository(paths)
        snapshot_id = repository.insert_merged_document(
            _merged_document_from_record(official)
        )
        detail = repository.get_record_detail(snapshot_id)
        selected.append(detail.record if detail is not None else official)
    return selected


def _require_local_monitor_write(paths: ProjectPaths) -> None:
    if _resolve_scope(paths).mode != "standalone":
        raise AppError(
            code="REMOTE_MONITOR_READ_ONLY",
            message="联网资料库的台账当前为只读镜像，请在资料正式归档后同步更新。",
            status_code=status.HTTP_409_CONFLICT,
        )


def _sync_expired_isolation(paths: ProjectPaths, task_id: str, *, stage: str):
    monitor_status_service.report(
        task_id,
        stage=stage,
        completed=0,
        total=1,
        message="正在把过期 PDF 移入工作区隔离区。",
    )
    repaired = repair_legacy_usable_archive_states(paths)
    result = sync_expired_archives(paths)
    monitor_status_service.report(
        task_id,
        stage=stage,
        completed=1,
        total=1,
        message=(
            f"已隔离 {len(result.isolated)} 份过期文件，"
            f"修复历史状态 {repaired} 份，失败 {len(result.failures)} 份。"
        ),
    )
    for failure in result.failures:
        operation_log_service.append(
            paths.root,
            action="过期实体隔离",
            outcome="failed",
            detail=(
                f"record_id={failure.record_id}; file={failure.file_name}; "
                f"error={failure.message}"
            ),
        )
    return list(result.isolated)


def _isolate_expired_before_finish(paths: ProjectPaths, task_id: str):
    return _sync_expired_isolation(paths, task_id, stage="隔离本轮过期归档")


def _isolate_expired_before_scan(paths: ProjectPaths, task_id: str):
    return _sync_expired_isolation(paths, task_id, stage="补隔离已有过期归档")


def _rescan_finish_message(prefix: str, result, *, isolated_count: int) -> str:
    return (
        f"{prefix}：共 {result.total} 份，自动确认 {result.auto_confirmed} 份，"
        f"仍待确认 {result.still_pending} 份，失败 {result.failed} 份，"
        f"跳过 {result.skipped} 份，剩余 {result.remaining} 份，"
        f"已隔离 {isolated_count} 份过期文件。"
    )

def _task_response(task: MonitorTaskStatus | None) -> MonitorTaskResponse | None:
    if task is None:
        return None
    return MonitorTaskResponse(**task.__dict__)


def _scan_task_progress_response(progress: MonitorScanTaskProgress) -> MonitorTaskResponse:
    state = {
        "queued": "queued",
        "running": "running",
        "stopped": "cancelled",
        "completed": "ready",
        "completed_with_failures": "ready",
        "failed": "failed",
        "interrupted": "interrupted",
    }.get(progress.task_status, progress.task_status)
    running = progress.task_status in {"queued", "running"}
    stage = progress.current_stage or (
        "等待开始"
        if progress.task_status == "queued"
        else "已停止"
        if progress.task_status == "stopped"
        else "完成"
        if progress.task_status in {"completed", "completed_with_failures"}
        else "失败"
        if progress.task_status == "failed"
        else "已中断"
        if progress.task_status == "interrupted"
        else "处理中"
    )
    message = (
        f"产品档案袋扫描进行中，剩余 {progress.remaining_items} 项。"
        if progress.task_status in {"queued", "running"}
        else f"产品档案袋扫描已停止，保留已完成 {progress.completed_items} 项。"
        if progress.task_status == "stopped"
        else (
            f"产品档案袋扫描完成，失败 {progress.failed_items} 项。"
            if progress.failed_items
            else "产品档案袋扫描完成。"
        )
        if progress.task_status in {"completed", "completed_with_failures"}
        else "产品档案袋扫描已中断，请显式恢复后继续。"
        if progress.task_status == "interrupted"
        else "产品档案袋扫描失败。"
    )
    return MonitorTaskResponse(
        task_id=progress.task_id,
        running=running,
        state=state,
        stage=stage,
        completed=progress.completed_items,
        total=progress.total_items,
        percent=progress.percent,
        message=message,
        updated_at=progress.heartbeat_at,
        cancellable=running,
        current_item=progress.current_item,
        current_stage=progress.current_stage,
        lease_owner=progress.lease_owner,
        lease_expires_at=progress.lease_expires_at,
        heartbeat_at=progress.heartbeat_at,
        failed_items=progress.failed_items,
        skipped_items=progress.skipped_items,
        remaining_items=progress.remaining_items,
    )


def _record_response(
    record: MonitorRecord,
    *,
    product_id: str | None = None,
    document_version_id: str | None = None,
    certificate_count: int = 0,
    normal_count: int = 0,
    warning_count: int = 0,
    expired_count: int = 0,
    pending_count: int = 0,
    failed_count: int = 0,
    processing_status: str | None = None,
    review_status: str | None = None,
    pending_reasons: tuple[str, ...] = (),
    result_version: str | None = None,
    status_date: str | None = None,
    updated_at: str | None = None,
) -> MonitorRecordResponse:
    return MonitorRecordResponse(
        **record.__dict__,
        product_id=product_id,
        document_version_id=document_version_id,
        certificate_count=certificate_count,
        normal_count=normal_count,
        warning_count=warning_count,
        expired_count=expired_count,
        pending_count=pending_count,
        failed_count=failed_count,
        processing_status=processing_status,
        review_status=review_status,
        pending_reasons=pending_reasons,
        result_version=result_version,
        status_date=status_date,
        updated_at=updated_at,
    )


def _official_certificate_status(certificate: OfficialCertificateRecord) -> str:
    if certificate.usage_status in {"blocked", "paused", "quarantined"}:
        return "expired"
    if certificate.validity_status == "expired":
        return "expired"
    if certificate.validity_status == "warning":
        return "warning"
    if certificate.validity_status in {"pending", "unknown"}:
        return "pending"
    return "normal"


def _official_certificate_number(certificate: OfficialCertificateRecord) -> str | None:
    return (
        certificate.fields.get("license_number")
        or certificate.fields.get("report_number")
        or certificate.fields.get("certificate_number")
    )


def _official_record_response(
    record: MonitorRecord,
    product: OfficialProductRecord,
    *,
    status_date: str | None,
) -> MonitorRecordResponse:
    counts = official_product_status_counts(product)
    return _record_response(
        record,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        certificate_count=len(product.certificates),
        normal_count=counts["normal"],
        warning_count=counts["warning"],
        expired_count=counts["expired"],
        pending_count=counts["pending"],
        failed_count=counts["failed"],
        processing_status=official_product_processing_status(product),
        review_status=official_product_review_status(product),
        pending_reasons=official_product_pending_reasons(product),
        result_version=product.rule_version_id,
        status_date=status_date,
        updated_at=product.updated_at,
    )


def _product_ids_by_archive_path(paths: ProjectPaths) -> dict[str, str]:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT p.product_id, d.file_path, dl.relative_path
            FROM products p
            JOIN product_document_relations r ON r.product_id=p.product_id
            JOIN document_versions dv ON dv.document_version_id=r.document_version_id
            JOIN documents d ON d.document_id=dv.document_id
            LEFT JOIN document_locations dl
              ON dl.document_version_id=dv.document_version_id AND dl.is_available=1
            WHERE r.relation_type='merged_archive' AND r.is_active=1"""
        ).fetchall()
    result: dict[str, str] = {}
    for row in rows:
        candidates = [row["file_path"]]
        if row["relative_path"]:
            candidates.append(paths.completed_archives / str(row["relative_path"]))
        for candidate in candidates:
            if candidate:
                result[str(Path(candidate).resolve()).casefold()] = str(row["product_id"])
    return result


def _certificate_response(record: MonitorCertificateRecord) -> MonitorCertificateResponse:
    return MonitorCertificateResponse(**record.__dict__)


def _official_certificate_response(
    record: MonitorCertificateRecord,
    certificate: OfficialCertificateRecord,
) -> MonitorCertificateResponse:
    return MonitorCertificateResponse(
        **record.__dict__,
        certificate_name=official_product_certificate_name(certificate),
        certificate_number=_official_certificate_number(certificate),
        company_name=certificate.fields.get("company_name"),
        issue_date=certificate.fields.get("issue_date"),
        source_pages=certificate.page_numbers,
        long_term=certificate.validity_status == "long_term",
        usage_status=certificate.usage_status,
        review_status=certificate.review_status,
        pending_reasons=certificate.pending_reasons,
    )


def _detail_response(
    detail: MonitorRecordDetail,
    *,
    product_id: str | None = None,
) -> MonitorRecordDetailResponse:
    return MonitorRecordDetailResponse(
        record=_record_response(detail.record, product_id=product_id),
        certificates=[_certificate_response(item) for item in detail.certificates],
        related_records=[_record_response(item) for item in detail.related_records],
        events=[MonitorRecordEventResponse(**item.__dict__) for item in detail.events],
    )


def _ingestion_event_response(event) -> MonitorIngestionEventResponse:
    return MonitorIngestionEventResponse(**event.__dict__)


def _summary_response(paths: ProjectPaths) -> MonitorStatusResponse:
    scope = _resolve_scope(paths)
    task = monitor_status_service.latest(str(paths.root.resolve()))
    if (
        scope.mode == "standalone"
        and resolve_formal_data_source_mode(paths) == "shadow_official"
    ):
        records = official_monitor_records(paths)
        counts = {
            state: sum(record.status == state for record in records)
            for state in ("normal", "warning", "expired", "pending")
        }
        values = {
            "available": bool(records),
            "state": "ready" if records else "empty",
            "merged_document_count": len(records),
            "stamped_link_count": 0,
            "source_link_count": 0,
            "pending_path_count": counts["pending"],
            "normal_count": counts["normal"],
            "warning_count": counts["warning"],
            "expired_count": counts["expired"],
            "pending_count": counts["pending"],
            "isolated_count": sum(
                record.isolation_state == "isolated" for record in records
            ),
            "last_indexed_at": None,
        }
    else:
        summary = _repository(paths, scope).summary()
        values = {
            "available": summary.available,
            "state": summary.state,
            "merged_document_count": summary.merged_document_count,
            "stamped_link_count": summary.stamped_link_count,
            "source_link_count": summary.source_link_count,
            "pending_path_count": summary.pending_path_count,
            "normal_count": summary.normal_count,
            "warning_count": summary.warning_count,
            "expired_count": summary.expired_count,
            "pending_count": summary.pending_count,
            "isolated_count": summary.isolated_count,
            "last_indexed_at": summary.last_indexed_at,
        }
    state = str(values.pop("state"))
    if task is not None and task.running:
        state = "scanning"
    elif task is not None and task.state == "failed":
        state = "failed"
    return MonitorStatusResponse(
        repository_scope=scope.effective_scope,
        repository_names=[item.display_name for item in scope.repositories],
        last_synced_at=scope.synced_at,
        offline=scope.offline,
        available=bool(values.pop("available")),
        state=state,
        task=_task_response(task),
        **values,
    )


def _product_bag_page_extractor(paths: ProjectPaths):
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    runtime_root = _monitor_ocr_runtime_root(paths)
    cache_root = paths.cache / "monitor-ocr"
    return lambda path: extract_product_bag_pages(
        path,
        ledger=ledger,
        monitor_ocr_runtime_root=runtime_root,
        monitor_ocr_cache_root=cache_root,
    )


def _write_rescan_to_product_bags(
    paths: ProjectPaths,
    repository: MonitorRepository,
    records: list[MonitorRecord],
    *,
    operator: str,
):
    provider = CachedMonitorPageTextProvider(
        repository,
        extractor=_product_bag_page_extractor(paths),
    )
    return process_incremental_archive_changes(
        paths,
        page_text_provider=provider,
        auto_activate=True,
        operator=operator,
        archive_paths=[Path(record.file_path) for record in records],
        force_reprocess=True,
    )


def _start_product_bag_scan_worker(
    paths: ProjectPaths,
    ledger: UnifiedLedger,
    task_id: str,
) -> None:
    def worker() -> None:
        try:
            repository = MonitorRepository(monitor_database_path(paths))
            provider = CachedMonitorPageTextProvider(
                repository,
                extractor=_product_bag_page_extractor(paths),
            )
            result = run_product_bag_scan_task(
                paths,
                ledger,
                task_id=task_id,
                page_text_provider=provider,
            )
            operation_log_service.append(
                paths.root,
                action="产品档案袋扫描",
                outcome=(
                    "success"
                    if result.task_status == "completed"
                    else "partial"
                    if result.task_status == "completed_with_failures"
                    else "cancelled"
                ),
                detail=(
                    f"task_id={task_id}; completed={result.completed_items}; "
                    f"failed={result.failed_items}; skipped={result.skipped_items}; "
                    f"remaining={result.remaining_items}"
                ),
            )
        except Exception as exc:
            with ledger.connect() as connection:
                connection.execute(
                    """UPDATE monitor_tasks
                    SET task_status='failed', current_stage='failed',
                        updated_at=CURRENT_TIMESTAMP
                    WHERE task_id=?""",
                    (task_id,),
                )
            operation_log_service.append(
                paths.root,
                action="产品档案袋扫描",
                outcome="failed",
                detail=f"task_id={task_id}; error={exc}",
            )

    Thread(target=worker, daemon=True).start()


@router.post(
    "/product-bag-tasks/start",
    response_model=MonitorScanTaskProgress,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_start_product_bag_task() -> MonitorScanTaskProgress:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    settings = local_settings_store().load()
    rule_version_id = ensure_published_monitor_rule_version(ledger)
    snapshot = create_product_bag_scan_snapshot(
        paths,
        ledger,
        repository_id="local",
        terminal_id=settings.terminal_id,
        operator_name=settings.terminal_name,
        rule_version=rule_version_id,
        ocr_version=build_monitor_ocr_environment_fingerprint(),
        app_version=APP_VERSION,
    )
    progress = fetch_scan_task_progress(ledger, task_id=snapshot.task_id)
    operation_log_service.append(
        paths.root,
        action="创建产品档案袋扫描",
        outcome="started",
        detail=(
            f"task_id={snapshot.task_id}; total={snapshot.total_items}; "
            f"snapshot={snapshot.snapshot_count}; reused={snapshot.reused_existing_task}"
        ),
    )
    if not snapshot.reused_existing_task:
        _start_product_bag_scan_worker(paths, ledger, snapshot.task_id)
    return progress


@router.get("/status", response_model=MonitorStatusResponse)
def monitor_status() -> MonitorStatusResponse:
    return _summary_response(_current_project_paths())


@router.get("/ocr-runtime", response_model=MonitorOcrRuntimeResponse)
def monitor_ocr_runtime() -> MonitorOcrRuntimeResponse:
    paths = _current_project_paths()
    runtime_status = inspect_monitor_ocr_runtime(
        _monitor_ocr_runtime_root(paths),
        trusted_manifest_path=_monitor_ocr_trusted_manifest_path(paths),
    )
    return MonitorOcrRuntimeResponse(
        ready=runtime_status.ready,
        active=runtime_status.active,
        profile_id=runtime_status.profile_id,
        engine=runtime_status.engine,
        engine_package=runtime_status.engine_package,
        engine_version=runtime_status.engine_version,
        backend=runtime_status.backend,
        backend_version=runtime_status.backend_version,
        execution_providers=list(runtime_status.execution_providers),
        detection_model_hash=runtime_status.detection_model_hash,
        recognition_model_hash=runtime_status.recognition_model_hash,
        dictionary_hash=runtime_status.dictionary_hash,
        network_download_allowed=runtime_status.network_download_allowed,
        fallback_allowed=runtime_status.fallback_allowed,
        initialized_at=runtime_status.initialized_at,
        error_code=runtime_status.error_code,
        error=runtime_status.error,
    )


@router.get("/product-bags/{product_id}")
def monitor_product_bag_detail(product_id: str) -> ProductBagSummary:
    paths = _current_project_paths()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    summary = fetch_product_bag_summary(ledger, product_id=product_id)
    if summary is None:
        raise AppError(
            code="PRODUCT_BAG_NOT_FOUND",
            message="未找到指定的产品档案袋。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return summary


@router.get(
    "/product-bags/{product_id}/certificates/{certificate_id}/shared-impact",
    response_model=MonitorSharedCertificateImpactResponse,
)
def monitor_shared_certificate_impact(
    product_id: str,
    certificate_id: str,
    document_version_id: str,
) -> MonitorSharedCertificateImpactResponse:
    paths = _current_project_paths()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        impact = preview_shared_certificate_impact(
            ledger,
            product_id=product_id,
            document_version_id=document_version_id,
            certificate_id=certificate_id,
        )
    except ValueError as exc:
        raise AppError(
            code="SHARED_CERTIFICATE_IMPACT_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    return MonitorSharedCertificateImpactResponse(
        certificate_entity_id=impact.certificate_entity_id,
        certificate_entity_version_id=impact.certificate_entity_version_id,
        is_shared=impact.is_shared,
        products=tuple(
            MonitorSharedCertificateAffectedProductResponse(
                product_id=item.product_id,
                product_name=item.product_name,
                document_version_id=item.document_version_id,
                certificate_id=item.certificate_id,
            )
            for item in impact.products
        ),
    )


@router.post(
    "/product-bags/{product_id}/fields/confirm",
    response_model=MonitorManualFieldConfirmResponse,
)
def monitor_confirm_product_bag_field(
    product_id: str,
    request: MonitorManualFieldConfirmRequest,
) -> ManualFieldConfirmationResult:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = confirm_manual_field(
            ledger,
            product_id=product_id,
            document_version_id=request.document_version_id,
            certificate_id=request.certificate_id,
            field_type=request.field_type,
            value=request.value,
            reviewer=request.reviewer,
            reason=request.reason,
            rule_version=request.rule_version,
            candidate_id=request.candidate_id,
            scope=request.scope,
            affected_product_ids=request.affected_product_ids,
            expected_result_version=request.expected_result_version,
            expected_row_version=request.expected_row_version,
        )
    except ValueError as exc:
        raise AppError(
            code="MANUAL_FIELD_CONFIRMATION_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="人工确认档案袋字段",
        outcome="success",
        detail=(
            f"product_id={product_id}; certificate_id={request.certificate_id}; "
            f"field_type={request.field_type}; before={result.before_value}; "
            f"after={result.after_value}; scope={result.scope}; "
            f"affected_products={','.join(result.affected_product_ids)}; "
            f"reviewer={request.reviewer}"
        ),
    )
    return result


@router.post(
    "/product-bags/{product_id}/fields/revoke",
    response_model=MonitorManualFieldRevokeResponse,
)
def monitor_revoke_product_bag_field(
    product_id: str,
    request: MonitorManualFieldRevokeRequest,
) -> ManualFieldRevocationResult:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = revoke_manual_field_confirmation(
            ledger,
            product_id=product_id,
            document_version_id=request.document_version_id,
            certificate_id=request.certificate_id,
            field_type=request.field_type,
            reviewer=request.reviewer,
            reason=request.reason,
            rule_version=request.rule_version,
        )
    except ValueError as exc:
        raise AppError(
            code="MANUAL_FIELD_REVOCATION_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="撤销档案袋字段人工确认",
        outcome="success",
        detail=(
            f"product_id={product_id}; certificate_id={request.certificate_id}; "
            f"field_type={request.field_type}; before={result.before_value}; "
            f"after={result.after_value}; reviewer={request.reviewer}"
        ),
    )
    return result


@router.post(
    "/product-bags/{product_id}/pending-pages/revoke",
    response_model=MonitorPendingPageRevokeResponse,
)
def monitor_revoke_product_bag_pending_page_assignment(
    product_id: str,
    request: MonitorPendingPageRevokeRequest,
) -> PendingPageAssignmentRevocationResult:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = revoke_pending_page_assignment(
            ledger,
            product_id=product_id,
            assignment_review_id=request.assignment_review_id,
            reviewer=request.reviewer,
            reason=request.reason,
            rule_version=request.rule_version,
            expected_result_version=request.expected_result_version,
            expected_row_version=request.expected_row_version,
        )
    except ValueError as exc:
        raise AppError(
            code="PENDING_PAGE_ASSIGNMENT_REVOKE_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="撤销档案袋页面归属",
        outcome="success",
        detail=(
            f"product_id={product_id}; assignment_review_id="
            f"{request.assignment_review_id}; certificate_id={result.certificate_id}; "
            f"reviewer={request.reviewer}"
        ),
    )
    return result


@router.post(
    "/product-bags/{product_id}/pending-pages/assign",
    response_model=MonitorPendingPageAssignResponse,
)
def monitor_assign_product_bag_pending_page(
    product_id: str,
    request: MonitorPendingPageAssignRequest,
) -> PendingPageAssignmentResult:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = assign_pending_page_to_certificate(
            ledger,
            product_id=product_id,
            processing_run_id=request.processing_run_id,
            document_version_id=request.document_version_id,
            page_number=request.page_number,
            page_region_id=request.page_region_id,
            certificate_id=request.certificate_id,
            reviewer=request.reviewer,
            reason=request.reason,
            rule_version=request.rule_version,
            expected_result_version=request.expected_result_version,
            expected_row_version=request.expected_row_version,
        )
    except ValueError as exc:
        raise AppError(
            code="PENDING_PAGE_ASSIGNMENT_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="确认档案袋待归类页面",
        outcome="success",
        detail=(
            f"product_id={product_id}; run_id={request.processing_run_id}; "
            f"page={request.page_number}; region={request.page_region_id}; "
            f"certificate_id={request.certificate_id}; reviewer={request.reviewer}"
        ),
    )
    return result


@router.post(
    "/product-bags/{product_id}/slots/{slot_type}/current",
    response_model=MonitorCurrentVersionResponse,
)
def monitor_confirm_product_bag_current_version(
    product_id: str,
    slot_type: str,
    request: MonitorCurrentVersionConfirmRequest,
) -> CurrentCertificateVersionResult:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = confirm_current_certificate_version(
            ledger,
            product_id=product_id,
            slot_type=slot_type,
            certificate_id=request.certificate_id,
            reviewer=request.reviewer,
            reason=request.reason,
            rule_version=request.rule_version,
            expected_result_version=request.expected_result_version,
            expected_row_version=request.expected_row_version,
        )
        ledger.refresh_product_core_slot_issues(
            product_id,
            rule_version=request.rule_version,
        )
        ledger.refresh_product_company_match_results(
            product_id,
            rule_version=request.rule_version,
        )
    except ValueError as exc:
        raise AppError(
            code="CURRENT_CERTIFICATE_VERSION_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="人工指定当前证件版本",
        outcome="success",
        detail=(
            f"product_id={product_id}; slot_type={slot_type}; "
            f"certificate_id={request.certificate_id}; reviewer={request.reviewer}; "
            f"reason={request.reason}"
        ),
    )
    return result


@router.post(
    "/product-bags/{product_id}/slots/{slot_type}/current/revoke",
    response_model=MonitorCurrentVersionResponse,
)
def monitor_revoke_product_bag_current_version(
    product_id: str,
    slot_type: str,
    request: MonitorCurrentVersionRevokeRequest,
) -> CurrentCertificateVersionResult:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = revoke_current_certificate_version(
            ledger,
            product_id=product_id,
            slot_type=slot_type,
            reviewer=request.reviewer,
            reason=request.reason,
            rule_version=request.rule_version,
            expected_result_version=request.expected_result_version,
            expected_row_version=request.expected_row_version,
        )
    except ValueError as exc:
        raise AppError(
            code="CURRENT_VERSION_REVOKE_INVALID",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="撤销档案袋当前证件版本",
        outcome="success",
        detail=(
            f"product_id={product_id}; slot_type={slot_type}; "
            f"restored_certificate_id={result.certificate_id}; "
            f"reviewer={request.reviewer}"
        ),
    )
    return result


@router.get(
    "/product-bag-tasks/{task_id}",
    response_model=MonitorScanTaskProgress,
)
def monitor_product_bag_task(task_id: str) -> MonitorScanTaskProgress:
    paths = _current_project_paths()
    try:
        return fetch_scan_task_progress(
            UnifiedLedger(unified_ledger_path(paths)),
            task_id=task_id,
        )
    except ValueError as exc:
        raise AppError(
            code="PRODUCT_BAG_TASK_NOT_FOUND",
            message=str(exc),
            status_code=status.HTTP_404_NOT_FOUND,
        ) from None


@router.post(
    "/product-bag-tasks/{task_id}/stop",
    response_model=MonitorScanTaskProgress,
)
def monitor_stop_product_bag_task(task_id: str) -> MonitorScanTaskProgress:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    try:
        return request_scan_task_stop(
            UnifiedLedger(unified_ledger_path(paths)),
            task_id=task_id,
        )
    except ValueError as exc:
        raise AppError(
            code="PRODUCT_BAG_TASK_STOP_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None


@router.post(
    "/product-bag-tasks/{task_id}/resume",
    response_model=MonitorScanTaskProgress,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_resume_product_bag_task(task_id: str) -> MonitorScanTaskProgress:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        result = resume_scan_task(ledger, task_id=task_id)
    except ValueError as exc:
        raise AppError(
            code="PRODUCT_BAG_TASK_RESUME_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    _start_product_bag_scan_worker(paths, ledger, task_id)
    return result


@router.get("/records", response_model=MonitorRecordListResponse)
def monitor_records(
    query_snapshot_id: str | None = None,
    keyword: str | None = None,
    status_filter: list[str] = Query(default_factory=list, alias="status"),
    review_status: list[str] = Query(default_factory=list),
    pending_reason: str | None = None,
    certificate_type: str | None = None,
    certificate_types: list[str] = Query(default_factory=list),
    status_as_of_date: str | None = None,
    sort_field: str | None = None,
    sort_direction: str | None = Query(default=None, pattern="^(asc|desc)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> MonitorRecordListResponse:
    paths = _current_project_paths()
    scope = _resolve_scope(paths)
    shadow_official = (
        scope.mode == "standalone"
        and resolve_formal_data_source_mode(paths) == "shadow_official"
    )
    records: list[MonitorRecord]
    product_ids: dict[str, str]
    official_products: tuple[OfficialProductRecord, ...] = ()
    query_snapshot_value: str | None = None
    result_version_set: list[str] = []
    total_products = 0
    total_certificates = 0
    snapshot_status_date: str | None = None
    if shadow_official:
        try:
            if query_snapshot_id:
                snapshot = load_monitor_query_snapshot(paths, query_snapshot_id)
                assert_monitor_query_snapshot_matches(
                    snapshot,
                    keyword=keyword,
                    status=tuple(status_filter) if status_filter else None,
                    review_status=tuple(review_status) if review_status else None,
                    pending_reason=pending_reason,
                    certificate_type=certificate_type,
                    certificate_types=tuple(certificate_types) if certificate_types else None,
                    status_as_of_date=status_as_of_date,
                    sort_field=sort_field,
                    sort_direction=sort_direction,
                )
            else:
                snapshot = create_monitor_query_snapshot(
                    paths,
                    keyword=keyword,
                    status=tuple(status_filter),
                    review_status=tuple(review_status),
                    pending_reason=pending_reason,
                    certificate_type=certificate_type,
                    certificate_types=tuple(certificate_types),
                    status_as_of_date=status_as_of_date,
                    sort_field=sort_field or "earliest_expiry_date",
                    sort_direction=sort_direction or "asc",
                )
        except SnapshotQueryConflictError as exc:
            raise AppError(
                code="snapshot_query_conflict",
                message=str(exc),
                status_code=status.HTTP_409_CONFLICT,
            ) from None
        except SnapshotExpiredError as exc:
            raise AppError(
                code="snapshot_expired",
                message=str(exc),
                status_code=status.HTTP_410_GONE,
            ) from None
        except SnapshotLimitExceededError as exc:
            raise AppError(
                code="snapshot_limit_exceeded",
                message=str(exc),
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            ) from None
        records = official_monitor_records_from_products(snapshot.products)
        official_products = snapshot.products
        product_ids = {
            product.product_id: product.product_id for product in snapshot.products
        }
        query_snapshot_value = snapshot.snapshot_id
        result_version_set = list(snapshot.result_version_set)
        total_products = snapshot.product_count
        total_certificates = snapshot.certificate_count
        snapshot_status_date = snapshot.status_as_of_date
    else:
        records = _repository(paths, scope).list_merged_documents()
        records = _apply_legacy_filters(
            records,
            keyword=keyword,
            status_filter=status_filter,
            review_status=review_status,
            pending_reason=pending_reason,
            certificate_type=certificate_type,
            certificate_types=certificate_types,
            sort_field=sort_field,
            sort_direction=sort_direction,
        )
        product_ids = _product_ids_by_archive_path(paths) if scope.mode == "standalone" else {}
    total_pages = max(1, (len(records) + page_size - 1) // page_size) if records else 1
    start = (page - 1) * page_size
    selected_records = records[start : start + page_size]
    if shadow_official:
        selected_products = official_products[start : start + page_size]
        items = [
            _official_record_response(
                record,
                product,
                status_date=snapshot_status_date,
            )
            for record, product in zip(selected_records, selected_products, strict=False)
        ]
    else:
        items = [
            _record_response(
                record,
                product_id=product_ids.get(str(Path(record.file_path).resolve()).casefold()),
            )
            for record in selected_records
        ]
    return MonitorRecordListResponse(
        repository_scope=scope.effective_scope,
        repository_names=[item.display_name for item in scope.repositories],
        last_synced_at=scope.synced_at,
        offline=scope.offline,
        query_snapshot_id=query_snapshot_value,
        result_version_set=result_version_set,
        status_as_of_date=snapshot_status_date,
        total_products=total_products or len(records),
        total_certificates=total_certificates,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        items=items,
    )


def _apply_legacy_filters(
    records: list[MonitorRecord],
    *,
    keyword: str | None,
    status_filter: list[str],
    review_status: list[str],
    pending_reason: str | None,
    certificate_type: str | None,
    certificate_types: list[str],
    sort_field: str | None,
    sort_direction: str | None,
) -> list[MonitorRecord]:
    """legacy 模式列表筛选与排序（此前从未实现，筛选条件被全部忽略）。"""
    filtered = records
    if keyword:
        lowered = keyword.casefold()
        filtered = [
            record
            for record in filtered
            if lowered
            in " ".join(
                [
                    record.display_name or "",
                    record.batch_name or "",
                    record.file_name or "",
                    record.certificate_type or "",
                    record.rule_code or "",
                    record.evidence_text or "",
                    record.business_company_name or "",
                    record.production_category or "",
                    record.report_company_name or "",
                ]
            ).casefold()
        ]
    if status_filter:
        wanted_status = set(status_filter)
        filtered = [
            record
            for record in filtered
            if (
                "isolated" in wanted_status
                and record.isolation_state == "isolated"
                or "isolated" not in wanted_status
                and record.status in wanted_status
            )
        ]
    if review_status:
        allowed = set(review_status)
        filtered = [
            record
            for record in filtered
            if (
                "confirmed" in allowed
                and record.confirmed_at is not None
                or "needs_review" in allowed
                and record.confirmed_at is None
                or "partially_confirmed" in allowed
                and _legacy_review_status(record) == "partially_confirmed"
                or "invalidated_by_new_pdf" in allowed
                and _legacy_review_status(record) == "invalidated_by_new_pdf"
                or "not_required" in allowed
                and _legacy_review_status(record) == "not_required"
            )
        ]
    if pending_reason:
        lowered = pending_reason.casefold()
        filtered = [
            record
            for record in filtered
            if lowered in (record.evidence_label or "").casefold()
            or lowered in (record.rule_code or "").casefold()
            or lowered in (record.evidence_text or "").casefold()
        ]
    wanted_types = set(certificate_types)
    if certificate_type:
        wanted_types.add(certificate_type)
    if wanted_types:
        filtered = [
            record
            for record in filtered
            if record.certificate_type in wanted_types
        ]
    if sort_field:
        reverse = sort_direction == "desc"
        if sort_field == "earliest_expiry_date":
            filtered.sort(
                key=lambda record: (record.expiry_date or "9999-12-31", record.display_name),
                reverse=reverse,
            )
        elif sort_field == "product_name":
            filtered.sort(key=lambda record: (record.display_name, record.record_id), reverse=reverse)
        elif sort_field == "review_status":
            filtered.sort(
                key=lambda record: (_legacy_review_status(record), record.display_name),
                reverse=reverse,
            )
        elif sort_field == "updated_at":
            filtered.sort(
                key=lambda record: (record.record_id,),
                reverse=True,
            )
    return filtered


def _legacy_review_status(record: MonitorRecord) -> str:
    """legacy 模式人工确认状态的映射：confirmed/needs_review/not_required。"""
    if record.confirmed_at is not None:
        return "confirmed"
    if record.certificate_type == "营业执照":
        return "not_required"
    return "needs_review"


def _try_parse_record_id(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@router.get("/records/{record_key}", response_model=MonitorRecordDetailResponse)
def monitor_record_detail(
    record_key: str,
    query_snapshot_id: str | None = None,
) -> MonitorRecordDetailResponse:
    paths = _current_project_paths()
    if resolve_formal_data_source_mode(paths) == "shadow_official":
        snapshot_products: tuple[OfficialProductRecord, ...] | None = None
        snapshot_status_date: str | None = None
        try:
            if query_snapshot_id:
                snapshot = load_monitor_query_snapshot(paths, query_snapshot_id)
                snapshot_products = snapshot.products
                snapshot_status_date = snapshot.status_as_of_date
                official = official_monitor_record_detail_from_products_by_product_id(
                    paths,
                    snapshot_products,
                    record_key,
                )
                if official is None:
                    legacy_record_id = _try_parse_record_id(record_key)
                    official = (
                        None
                        if legacy_record_id is None
                        else official_monitor_record_detail_from_products(
                            paths,
                            snapshot_products,
                            legacy_record_id,
                        )
                    )
            else:
                official = official_monitor_record_detail_from_product_id(paths, record_key)
                if official is None:
                    legacy_record_id = _try_parse_record_id(record_key)
                    official = (
                        None
                        if legacy_record_id is None
                        else official_monitor_record_detail(paths, legacy_record_id)
                    )
        except SnapshotExpiredError as exc:
            raise AppError(
                code="snapshot_expired",
                message=str(exc),
                status_code=status.HTTP_410_GONE,
            ) from None
        if official is None:
            raise AppError(
                code="MONITOR_RECORD_NOT_FOUND",
                message="没有找到对应的资质记录。",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        detail, product_id = official
        product = next(
            (
                item
                for item in (
                    snapshot_products
                    if snapshot_products is not None
                    else OfficialLedgerResolver(paths).monitor_rows()
                )
                if item.product_id == product_id
            ),
            None,
        )
        if product is None:
            raise AppError(
                code="MONITOR_RECORD_NOT_FOUND",
                message="没有找到对应的资质记录。",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return MonitorRecordDetailResponse(
            query_snapshot_id=query_snapshot_id,
            latest=query_snapshot_id is None,
            record=_official_record_response(
                detail.record,
                product,
                status_date=snapshot_status_date,
            ),
            certificates=[
                _official_certificate_response(
                    item,
                    product.certificates[item.sequence - 1],
                )
                for item in detail.certificates
            ],
            related_records=[],
            events=[MonitorRecordEventResponse(**item.__dict__) for item in detail.events],
        )
    record_id = _try_parse_record_id(record_key)
    if record_id is None:
        raise AppError(
            code="MONITOR_RECORD_NOT_FOUND",
            message="没有找到对应的资质记录。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    detail = _repository(paths).get_record_detail(record_id)
    if detail is None:
        raise AppError(
            code="MONITOR_RECORD_NOT_FOUND",
            message="没有找到对应的资质记录。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    product_ids = _product_ids_by_archive_path(paths)
    product_id = product_ids.get(
        str(Path(detail.record.file_path).resolve()).casefold()
    )
    return _detail_response(detail, product_id=product_id).model_copy(
        update={"latest": True}
    )


@router.post("/records/{record_id}/confirm-date", response_model=MonitorRecordResponse)
def monitor_confirm_date(record_id: int, request: MonitorConfirmRequest) -> MonitorRecordResponse:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    repository = _repository(paths)
    record = repository.confirm_record(
        record_id,
        certificate_type=request.certificate_type,
        key_date=request.key_date,
        expiry_date=request.expiry_date,
        business_company_name=request.business_company_name,
        report_party_names=request.report_party_names,
        note=request.note,
    )
    if record is None:
        raise AppError(
            code="MONITOR_RECORD_NOT_FOUND",
            message="没有找到对应的资质记录。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if record.status != "expired" and record.isolation_state != "cleared":
        try:
            record = restore_corrected_archive_record(paths, record_id).record
        except ExpiredArchiveIsolationError as exc:
            raise AppError(
                code="MONITOR_CORRECTION_RESTORE_FAILED",
                message=str(exc),
                status_code=status.HTTP_409_CONFLICT,
            ) from None
    operation_log_service.append(
        paths.root,
        action="人工确认监控信息",
        outcome="success",
        detail=f"record_id={record_id}; file={record.file_name}; status={record.status}",
    )
    return _record_response(record)


@router.post("/isolation/{record_id}/clear", response_model=MonitorRecordResponse)
def monitor_clear_isolation(record_id: int, request: MonitorClearRequest) -> MonitorRecordResponse:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    try:
        # Compatibility for records marked isolated before physical quarantine existed.
        record = _repository(paths).get_record_detail(record_id)
        if record is not None and Path(record.record.file_path).is_relative_to(
            paths.completed_archives
        ):
            isolate_expired_archive_record(paths, record_id)
        result = clear_isolated_record(paths, record_id, note=request.note)
    except IsolationCleanupError as exc:
        raise AppError(
            code="ISOLATION_CLEAR_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    record = result.record
    operation_log_service.append(
        paths.root,
        action="清除隔离资质",
        outcome="success",
        detail=(
            f"record_id={record_id}; file={record.file_name}; "
            f"isolation={record.isolation_state}; manifest={result.manifest_path}"
        ),
    )
    return _record_response(record)


@router.post("/isolation/sync-expired", response_model=MonitorIsolationSyncResponse)
def monitor_sync_expired_isolation() -> MonitorIsolationSyncResponse:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    repaired_count = repair_legacy_usable_archive_states(paths)
    result = sync_expired_archives(paths)
    operation_log_service.append(
        paths.root,
        action="执行过期实体隔离",
        outcome="success" if not result.failures else "partial",
        detail=(
            f"repaired={repaired_count}; isolated={len(result.isolated)}; "
            f"failed={len(result.failures)}"
        ),
    )
    return MonitorIsolationSyncResponse(
        repaired_count=repaired_count,
        isolated_count=len(result.isolated),
        failure_count=len(result.failures),
        failures=[
            MonitorIsolationSyncFailureResponse(
                record_id=item.record_id,
                file_name=item.file_name,
                message=item.message,
            )
            for item in result.failures
        ],
    )


@router.post("/export-ledger", response_class=FileResponse)
def monitor_export_ledger(request: MonitorLedgerExportRequest) -> FileResponse:
    paths = _current_project_paths()
    scope = _resolve_scope(paths, request.repository_scope)
    if (
        scope.mode == "standalone"
        and resolve_formal_data_source_mode(paths) == "shadow_official"
    ):
        if not request.query_snapshot_id:
            raise AppError(
                code="snapshot_query_conflict",
                message="导出台账必须使用页面查询快照，请先刷新监控结果后再导出。",
                status_code=status.HTTP_409_CONFLICT,
            )
        try:
            assert_monitor_query_snapshot_matches(
                load_monitor_query_snapshot(
                    paths,
                    request.query_snapshot_id,
                    allow_expired=True,
                ),
                keyword=request.keyword,
                status=tuple(request.status) if request.status else None,
                review_status=tuple(request.review_status) if request.review_status else None,
                pending_reason=request.pending_reason,
                certificate_type=request.certificate_type,
                certificate_types=tuple(request.certificate_types)
                if request.certificate_types
                else None,
                status_as_of_date=request.status_as_of_date,
                sort_field=request.sort_field,
                sort_direction=request.sort_direction,
            )
            export = export_monitor_query_snapshot_excel(paths, request.query_snapshot_id)
        except SnapshotQueryConflictError as exc:
            raise AppError(
                code="snapshot_query_conflict",
                message=str(exc),
                status_code=status.HTTP_409_CONFLICT,
            ) from None
        except SnapshotExpiredError as exc:
            raise AppError(
                code="snapshot_expired",
                message=str(exc),
                status_code=status.HTTP_410_GONE,
            ) from None
        except SnapshotLimitExceededError as exc:
            raise AppError(
                code="snapshot_limit_exceeded",
                message=str(exc),
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            ) from None
        operation_log_service.append(
            paths.root,
            action="导出资料台账",
            outcome="success",
            detail=(
                "data_source=shadow_official; "
                f"query_snapshot_id={request.query_snapshot_id}; "
                f"product_count={export.product_count}; "
                f"certificate_count={export.certificate_count}; "
                f"sha256={export.sha256}"
            ),
        )
        return FileResponse(
            export.path,
            media_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            filename=export.download_name,
            headers={
                "X-Query-Snapshot-Id": request.query_snapshot_id,
                "X-Record-Count": str(export.product_count),
                "X-Certificate-Count": str(export.certificate_count),
                "X-File-Sha256": export.sha256,
                "X-Field-Mapping-Version": OFFICIAL_LEDGER_FIELD_MAPPING_VERSION,
            },
        )
    # 导出跟随页面筛选：状态、证件类型、印章、批次传入过滤器，
    # 与页面看到的一致（此前空过滤器始终导出全部，与用户预期不符）。
    filters = LedgerExportFilters(
        certificate_type=request.certificate_type,
        stamp_name=request.stamp_name,
        archive_batch=request.archive_batch,
        status=tuple(request.status) if request.status else (),
    )
    settings = local_settings_store().load()
    rows = collect_ledger_export_rows(
        paths,
        scope,
        filters,
        terminal_id=settings.terminal_id,
    )
    repository_name = "、".join(item.display_name for item in scope.repositories)
    export = create_ledger_excel_export(
        paths,
        rows,
        repository_name=repository_name or "资料库",
    )
    operation_log_service.append(
        paths.root,
        action="导出资料台账",
        outcome="success",
        detail=(
            f"repository_scope={scope.effective_scope}; "
            f"record_count={export.record_count}; file={export.download_name}; "
            f"status={','.join(request.status) or 'all'}; "
            f"stamp={request.stamp_name or 'all'}; "
            f"batch={request.archive_batch or 'all'}"
        ),
    )
    return FileResponse(
        export.path,
        media_type=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        filename=export.download_name,
        background=BackgroundTask(remove_ledger_excel_export, export.path),
    )


@router.post(
    "/rebuild",
    response_model=MonitorRebuildAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_rebuild() -> MonitorRebuildAcceptedResponse:
    return _monitor_refresh_legacy()


@router.post(
    "/refresh",
    response_model=MonitorRebuildAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_refresh(
    request: MonitorRefreshRequest | None = None,
) -> MonitorRebuildAcceptedResponse:
    if request is not None:
        return _monitor_refresh_persisted(request)
    return _monitor_refresh_legacy()


def _monitor_refresh_persisted(
    request: MonitorRefreshRequest,
) -> MonitorRebuildAcceptedResponse:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    runtime_status = inspect_monitor_ocr_runtime(
        _monitor_ocr_runtime_root(paths),
        trusted_manifest_path=_monitor_ocr_trusted_manifest_path(paths),
    )
    if not runtime_status.ready:
        raise AppError(
            code="OCR_RUNTIME_UNAVAILABLE",
            message="当前 OCR 运行环境不可用，不能创建新的监控刷新任务。",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    settings = local_settings_store().load()
    rule_version_id = ensure_published_monitor_rule_version(ledger)
    snapshot = create_product_bag_scan_snapshot(
        paths,
        ledger,
        repository_id="local",
        mode=request.mode,
        product_ids=request.product_ids,
        terminal_id=settings.terminal_id,
        operator_name=settings.terminal_name,
        rule_version=rule_version_id,
        ocr_version=build_monitor_ocr_environment_fingerprint(),
        app_version=APP_VERSION,
    )
    operation_log_service.append(
        paths.root,
        action="创建监控刷新任务",
        outcome="started",
        detail=(
            f"task_id={snapshot.task_id}; mode={request.mode}; "
            f"total={snapshot.total_items}; snapshot={snapshot.snapshot_count}; "
            f"reused={snapshot.reused_existing_task}; "
            f"idempotency_key={request.idempotency_key}"
        ),
    )
    if not snapshot.reused_existing_task:
        _start_product_bag_scan_worker(paths, ledger, snapshot.task_id)
    return MonitorRebuildAcceptedResponse(task_id=snapshot.task_id)


def _monitor_refresh_legacy() -> MonitorRebuildAcceptedResponse:
    paths = _current_project_paths()
    task_id = uuid4().hex
    started = monitor_status_service.try_start(
        task_id,
        0,
        workspace_root=str(paths.root.resolve()),
        cancellable=True,
    )
    if started is None:
        raise AppError(
            code="MONITOR_TASK_ALREADY_RUNNING",
            message="当前已有监控扫描任务正在运行，请等待完成或先停止当前任务。",
            status_code=status.HTTP_409_CONFLICT,
        )

    def worker() -> None:
        try:
            operation_log_service.append(
                paths.root,
                action="增量刷新有效期监控台账",
                outcome="started",
                detail=f"task_id={task_id}",
            )
            scope = _resolve_scope(paths)
            if scope.mode == "connected":
                monitor_status_service.report(
                    task_id,
                    stage="刷新资料库",
                    completed=0,
                    total=1,
                    message="正在刷新远端资料库台账镜像。",
                )
                monitor_status_service.finish(
                    task_id,
                    f"远端资料库台账已刷新：{scope.effective_scope}",
                )
                return
            if resolve_formal_data_source_mode(paths) == "shadow_official":
                provider = CachedMonitorPageTextProvider(
                    MonitorRepository(monitor_database_path(paths)),
                    extractor=_product_bag_page_extractor(paths),
                    reuse_same_hash_across_versions=True,
                )
                shadow_root = paths.completed_archives / "合并完成"
                shadow_pdfs = (
                    sorted(path for path in shadow_root.glob("*/*.pdf") if path.is_file())
                    if shadow_root.is_dir()
                    else []
                )
                monitor_status_service.report(
                    task_id,
                    stage="刷新资料库",
                    completed=0,
                    total=len(shadow_pdfs),
                    message=f"正在检查 {len(shadow_pdfs)} 份合并完成归档。",
                )

                def report_shadow_progress(
                    index: int, item_total: int, pdf_path: Path
                ) -> None:
                    monitor_status_service.report(
                        task_id,
                        stage="刷新资料库",
                        completed=index,
                        total=item_total,
                        message=f"已检查 {pdf_path.name}",
                    )

                result = process_incremental_archive_changes(
                    paths,
                    page_text_provider=provider,
                    auto_activate=True,
                    progress_callback=report_shadow_progress,
                )
                outcome = "success" if not result.failures else "partial"
                operation_log_service.append(
                    paths.root,
                    action="增量刷新有效期监控台账",
                    outcome=outcome,
                    detail=(
                        "data_source=shadow_official; "
                        f"discovered={result.discovered_count}; "
                        f"processed={result.processed_count}; "
                        f"reused={result.reused_count}; "
                        f"activated={result.activated_count}; "
                        f"candidate={result.candidate_count}; "
                        f"failed={result.failure_count}"
                    ),
                )
                monitor_status_service.finish(
                    task_id,
                    (
                        f"增量检查 {result.discovered_count} 份，"
                        f"跳过未变化 {result.reused_count} 份，"
                        f"新处理 {result.processed_count} 份，"
                        f"自动启用 {result.activated_count} 份，"
                        f"待确认 {result.candidate_count} 份，"
                        f"失败 {result.failure_count} 份。"
                    ),
                )
                return
            _isolate_expired_before_scan(paths, task_id)
            result = refresh_monitor_index_incremental(
                paths,
                task_id,
                extractor=_product_bag_page_extractor(paths),
                finish_status=False,
            )
            changed_ids = [
                record.record_id
                for record in _repository(paths).list_merged_documents()
                if str(Path(record.file_path).resolve()) in set(result.changed_file_paths)
            ]
            rescan_result = None
            formal_result = None
            if changed_ids:
                rescan_result = rescan_monitor_records(
                    paths,
                    task_id,
                    record_ids=changed_ids,
                    finish_status=False,
                )
                if rescan_result.cancelled:
                    monitor_status_service.cancel(
                        task_id,
                        _rescan_finish_message(
                            "扫描已停止",
                            rescan_result,
                            isolated_count=0,
                        ),
                    )
                    operation_log_service.append(
                        paths.root,
                        action="增量刷新有效期监控台账",
                        outcome="cancelled",
                        detail=(
                            f"task_id={task_id}; changed={result.changed_count}; "
                            f"remaining={rescan_result.remaining}"
                        ),
                    )
                    return
                changed_records = _repository(paths).list_records(changed_ids)
                formal_result = _write_rescan_to_product_bags(
                    paths,
                    _repository(paths),
                    changed_records,
                    operator="刷新监控结果",
                )
            isolated = _isolate_expired_before_finish(paths, task_id)
            formal_processed = (
                0 if formal_result is None else formal_result.processed_count
            )
            operation_log_service.append(
                paths.root,
                action="增量刷新有效期监控台账",
                outcome="success",
                detail=(
                    f"task_id={task_id}; changed={result.changed_count}; "
                    f"merged={len(result.snapshot.merged_documents)}; "
                    f"cache_hits={result.cache_hits}; isolated={len(isolated)}"
                    f"; key_page_rescan={0 if rescan_result is None else rescan_result.total}"
                    f"; formal_processed={formal_processed}"
                ),
            )
            monitor_status_service.finish(
                task_id,
                (
                    "增量刷新完成，"
                    f"合并完成 {len(result.snapshot.merged_documents)} 份，"
                    f"本次变化 {result.changed_count} 份，"
                    f"缓存命中 {result.cache_hits}，"
                    f"待处理路径 {len(result.snapshot.unresolved_paths)} 个，"
                    f"已隔离 {len(isolated)} 份过期文件。"
                ),
            )
        except Exception as exc:
            monitor_status_service.fail(task_id, str(exc) or "增量刷新有效期监控台账失败。")
            try:
                operation_log_service.append(
                    paths.root,
                    action="增量刷新有效期监控台账",
                    outcome="failed",
                    detail=f"task_id={task_id}; error={exc}",
                )
            except OSError:
                pass

    Thread(target=worker, daemon=True).start()
    return MonitorRebuildAcceptedResponse(task_id=task_id)


@router.post(
    "/rescan-selected",
    response_model=MonitorRebuildAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_rescan_selected(request: MonitorRetryRequest) -> MonitorRebuildAcceptedResponse:
    if not request.record_ids:
        raise AppError(
            code="MONITOR_RESCAN_EMPTY",
            message="请先选择需要按最新规则重新扫描的记录。",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    repository = _repository(paths)
    official_mode = resolve_formal_data_source_mode(paths) == "shadow_official"
    if official_mode:
        official_by_id = {
            record.record_id: record for record in official_monitor_records(paths)
        }
        selected_official = [
            official_by_id[record_id]
            for record_id in request.record_ids
            if record_id in official_by_id
        ]
        if len(selected_official) != len(set(request.record_ids)):
            raise AppError(
                code="MONITOR_RESCAN_RECORDS_NOT_FOUND",
                message="没有找到部分选中的正式监控记录，请刷新列表后重试。",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        records = _legacy_records_for_official_selection(paths, selected_official)
    else:
        records = repository.list_records(request.record_ids)
    if not records:
        raise AppError(
            code="MONITOR_RESCAN_RECORDS_NOT_FOUND",
            message="没有找到选中的监控记录。",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    task_id = uuid4().hex
    selected_ids = [record.record_id for record in records]
    started = monitor_status_service.try_start(
        task_id,
        len(records),
        workspace_root=str(paths.root.resolve()),
        cancellable=True,
    )
    if started is None:
        raise AppError(
            code="MONITOR_TASK_ALREADY_RUNNING",
            message="当前已有监控扫描任务正在运行，请等待完成或先停止当前任务。",
            status_code=status.HTTP_409_CONFLICT,
        )

    def worker() -> None:
        try:
            operation_log_service.append(
                paths.root,
                action="按最新规则重新扫描",
                outcome="started",
                detail=f"task_id={task_id}; count={len(records)}",
            )
            _isolate_expired_before_scan(paths, task_id)
            result = rescan_monitor_records(
                paths,
                task_id,
                record_ids=selected_ids,
                finish_status=False,
            )
            formal_result = None
            if not result.cancelled:
                current_records = repository.list_records(selected_ids)
                formal_result = _write_rescan_to_product_bags(
                    paths,
                    repository,
                    current_records,
                    operator="按最新规则重新扫描",
                )
            if result.cancelled:
                isolated = []
                monitor_status_service.cancel(
                    task_id,
                    _rescan_finish_message("扫描已停止", result, isolated_count=0),
                )
            else:
                isolated = _isolate_expired_before_finish(paths, task_id)
                monitor_status_service.finish(
                    task_id,
                    _rescan_finish_message(
                        "重新扫描完成",
                        result,
                        isolated_count=len(isolated),
                    )
                    + (
                        ""
                        if formal_result is None
                        else (
                            f" 新候选 {formal_result.processed_count} 份，"
                            f"自动启用 {formal_result.activated_count} 份，"
                            f"待确认 {formal_result.candidate_count} 份。"
                        )
                    ),
                )
            formal_processed = (
                0 if formal_result is None else formal_result.processed_count
            )
            formal_activated = (
                0 if formal_result is None else formal_result.activated_count
            )
            formal_failed = 0 if formal_result is None else formal_result.failure_count
            operation_log_service.append(
                paths.root,
                action="按最新规则重新扫描",
                outcome=(
                    "cancelled"
                    if result.cancelled
                    else "success"
                    if result.failed == 0
                    else "partial"
                ),
                detail=(
                    f"task_id={task_id}; total={result.total}; "
                    f"confirmed={result.auto_confirmed}; pending={result.still_pending}; "
                    f"failed={result.failed}; skipped={result.skipped}; "
                    f"remaining={result.remaining}; isolated={len(isolated)}; "
                    f"formal_processed={formal_processed}; "
                    f"formal_activated={formal_activated}; "
                    f"formal_failed={formal_failed}"
                ),
            )
        except Exception as exc:
            monitor_status_service.fail(task_id, str(exc) or "按最新规则重新扫描失败。")
            try:
                operation_log_service.append(
                    paths.root,
                    action="按最新规则重新扫描",
                    outcome="failed",
                    detail=f"task_id={task_id}; error={exc}",
                )
            except OSError:
                pass

    Thread(target=worker, daemon=True).start()
    return MonitorRebuildAcceptedResponse(task_id=task_id)


@router.post(
    "/rescan-pending",
    response_model=MonitorRebuildAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_rescan_pending(request: MonitorRetryRequest) -> MonitorRebuildAcceptedResponse:
    paths = _current_project_paths()
    _require_local_monitor_write(paths)
    if resolve_formal_data_source_mode(paths) == "shadow_official":
        requested_ids = set(request.record_ids)
        pending_ids = [
            record.record_id
            for record in official_monitor_records(paths)
            if record.status == "pending"
            and (not requested_ids or record.record_id in requested_ids)
        ]
        if not pending_ids:
            raise AppError(
                code="MONITOR_PENDING_RESCAN_EMPTY",
                message="当前没有符合条件的待确认记录。",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        return monitor_rescan_selected(MonitorRetryRequest(record_ids=pending_ids))
    repository = _repository(paths)
    records = repository.list_pending_records(request.record_ids or None)
    if not records:
        raise AppError(
            code="MONITOR_PENDING_RESCAN_EMPTY",
            message="当前没有符合条件的待确认记录。",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    task_id = uuid4().hex
    started = monitor_status_service.try_start(
        task_id,
        len(records),
        workspace_root=str(paths.root.resolve()),
        cancellable=True,
    )
    if started is None:
        raise AppError(
            code="MONITOR_TASK_ALREADY_RUNNING",
            message="当前已有监控扫描任务正在运行，请等待完成或先停止当前任务。",
            status_code=status.HTTP_409_CONFLICT,
        )

    def worker() -> None:
        try:
            operation_log_service.append(
                paths.root,
                action="重新扫描待确认",
                outcome="started",
                detail=f"task_id={task_id}; count={len(records)}",
            )
            _isolate_expired_before_scan(paths, task_id)
            result = rescan_monitor_records(
                paths,
                task_id,
                record_ids=[record.record_id for record in records],
                finish_status=False,
            )
            formal_result = None
            if not result.cancelled:
                current_records = repository.list_records(
                    [record.record_id for record in records]
                )
                formal_result = _write_rescan_to_product_bags(
                    paths,
                    repository,
                    current_records,
                    operator="重新扫描待确认",
                )
            if result.cancelled:
                isolated = []
                monitor_status_service.cancel(
                    task_id,
                    _rescan_finish_message("扫描已停止", result, isolated_count=0),
                )
            else:
                isolated = _isolate_expired_before_finish(paths, task_id)
                monitor_status_service.finish(
                    task_id,
                    _rescan_finish_message("重新扫描完成", result, isolated_count=len(isolated))
                    + (
                        ""
                        if formal_result is None
                        else (
                            f" 新候选 {formal_result.processed_count} 份，"
                            f"自动启用 {formal_result.activated_count} 份，"
                            f"待确认 {formal_result.candidate_count} 份。"
                        )
                    ),
                )
            formal_processed = (
                0 if formal_result is None else formal_result.processed_count
            )
            formal_activated = (
                0 if formal_result is None else formal_result.activated_count
            )
            formal_failed = 0 if formal_result is None else formal_result.failure_count
            operation_log_service.append(
                paths.root,
                action="重新扫描待确认",
                outcome=(
                    "cancelled"
                    if result.cancelled
                    else "success"
                    if result.failed == 0
                    else "partial"
                ),
                detail=(
                    f"formal_processed={formal_processed}; "
                    f"formal_activated={formal_activated}; "
                    f"formal_failed={formal_failed}; "
                    f"task_id={task_id}; total={result.total}; "
                    f"confirmed={result.auto_confirmed}; pending={result.still_pending}; "
                    f"failed={result.failed}; skipped={result.skipped}; "
                    f"remaining={result.remaining}; isolated={len(isolated)}"
                ),
            )
        except Exception as exc:
            monitor_status_service.fail(task_id, str(exc) or "重新扫描待确认失败。")
            try:
                operation_log_service.append(
                    paths.root,
                    action="重新扫描待确认",
                    outcome="failed",
                    detail=f"task_id={task_id}; error={exc}",
                )
            except OSError:
                pass

    Thread(target=worker, daemon=True).start()
    return MonitorRebuildAcceptedResponse(task_id=task_id)


@router.post(
    "/retry-failures",
    response_model=MonitorRebuildAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def monitor_retry_failures(request: MonitorRetryRequest) -> MonitorRebuildAcceptedResponse:
    return monitor_rescan_selected(request)


@router.post("/sources/register", response_model=MonitorSourceRegistrationResponse)
def register_monitor_source_route(
    request: MonitorSourceRegistrationRequest,
) -> MonitorSourceRegistrationResponse:
    paths = _current_project_paths()
    try:
        result = register_monitor_source(
            paths,
            pdf_path=request.pdf_path,
            idempotency_key=request.idempotency_key,
            repository_id=request.repository_id,
            archive_kind=request.archive_kind,
            caller_pdf_hash=request.caller_pdf_hash,
            caller_page_count=request.caller_page_count,
        )
    except ValueError as exc:
        raise AppError(
            code="MONITOR_SOURCE_REGISTER_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    return MonitorSourceRegistrationResponse(**result.__dict__)


@router.get("/ingestion-events", response_model=MonitorIngestionEventListResponse)
def get_monitor_ingestion_events() -> MonitorIngestionEventListResponse:
    paths = _current_project_paths()
    items = [_ingestion_event_response(event) for event in list_monitor_ingestion_events(paths)]
    return MonitorIngestionEventListResponse(items=items)


@router.post(
    "/ingestion-events/{event_id}/retry",
    response_model=MonitorIngestionEventResponse,
)
def retry_monitor_ingestion_event_route(event_id: str) -> MonitorIngestionEventResponse:
    paths = _current_project_paths()
    try:
        event = retry_monitor_ingestion_event(paths, event_id=event_id)
    except ValueError as exc:
        raise AppError(
            code="MONITOR_INGESTION_EVENT_RETRY_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    return _ingestion_event_response(event)


@router.post(
    "/ingestion-events/{event_id}/cancel",
    response_model=MonitorIngestionEventResponse,
)
def cancel_monitor_ingestion_event_route(event_id: str) -> MonitorIngestionEventResponse:
    paths = _current_project_paths()
    try:
        event = cancel_monitor_ingestion_event(paths, event_id=event_id)
    except ValueError as exc:
        raise AppError(
            code="MONITOR_INGESTION_EVENT_CANCEL_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    return _ingestion_event_response(event)


@router.post(
    "/ingestion-events/{event_id}/resolve-identity",
    response_model=MonitorIngestionEventResponse,
)
def resolve_monitor_ingestion_event_identity_route(
    event_id: str,
    request: MonitorIngestionIdentityResolutionRequest,
) -> MonitorIngestionEventResponse:
    paths = _current_project_paths()
    try:
        resolve_monitor_ingestion_event_identity(
            paths,
            event_id=event_id,
            action=request.action,
            target_product_id=request.target_product_id,
        )
        event = next(
            item
            for item in list_monitor_ingestion_events(paths)
            if item.registration_event_id == event_id
        )
    except StopIteration:
        raise AppError(
            code="MONITOR_INGESTION_EVENT_NOT_FOUND",
            message=f"监控登记事件不存在：{event_id}",
            status_code=status.HTTP_404_NOT_FOUND,
        ) from None
    except ValueError as exc:
        raise AppError(
            code="MONITOR_INGESTION_EVENT_IDENTITY_FAILED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    return _ingestion_event_response(event)


@router.post(
    "/ingestion-events/reconcile-archives",
    response_model=MonitorIngestionReconcileResponse,
)
def reconcile_monitor_ingestion_archives() -> MonitorIngestionReconcileResponse:
    paths = _current_project_paths()
    result = reconcile_monitor_archive_registrations(paths)
    return MonitorIngestionReconcileResponse(**result.__dict__)


@router.post("/tasks/{task_id}/cancel", response_model=MonitorTaskResponse)
def monitor_cancel_task(task_id: str) -> MonitorTaskResponse:
    task = monitor_status_service.request_cancel(task_id)
    if task is not None:
        paths = _current_project_paths()
        operation_log_service.append(
            paths.root,
            action="停止有效期扫描",
            outcome="requested",
            detail=f"task_id={task_id}; completed={task.completed}; total={task.total}",
        )
        return MonitorTaskResponse(**task.__dict__)
    paths = _current_project_paths()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        progress = request_scan_task_stop(ledger, task_id=task_id)
    except ValueError:
        current = monitor_status_service.get(task_id)
        if current is None:
            raise AppError(
                code="MONITOR_TASK_NOT_FOUND",
                message="没有找到对应的有效期监控任务。",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        raise AppError(
            code="MONITOR_TASK_NOT_CANCELLABLE",
            message="当前任务已经结束，或不支持中途停止。",
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="停止产品档案袋扫描",
        outcome="requested",
        detail=(
            f"task_id={task_id}; completed={progress.completed_items}; "
            f"total={progress.total_items}; remaining={progress.remaining_items}"
        ),
    )
    return _scan_task_progress_response(progress)


@router.get("/tasks/{task_id}", response_model=MonitorTaskResponse)
def monitor_task(task_id: str) -> MonitorTaskResponse:
    task = monitor_status_service.get(task_id)
    if task is not None:
        return MonitorTaskResponse(**task.__dict__)
    paths = _current_project_paths()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    try:
        progress = fetch_scan_task_progress(ledger, task_id=task_id)
    except ValueError:
        raise AppError(
            code="MONITOR_TASK_NOT_FOUND",
            message="没有找到对应的有效期监控任务。",
            status_code=status.HTTP_404_NOT_FOUND,
        ) from None
    return _scan_task_progress_response(progress)
