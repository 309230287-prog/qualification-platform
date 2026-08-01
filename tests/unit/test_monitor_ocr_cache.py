import json
import os
from pathlib import Path

import pytest

from app.services.monitor_ocr.cache import (
    MonitorOcrCacheConflictError,
    MonitorOcrCacheService,
    build_cache_profile_id,
    recognize_monitor_page_cached,
)


def _sample_payload(**overrides: object) -> dict[str, object]:
    payload = {
        "pdf_hash": "pdf-sha",
        "page_number": 1,
        "text_source": "rapidocr",
        "runtime_session_id": "session-001",
        "profile_id": "profile-001",
        "render_dpi": 200,
        "rotation": 0,
        "preprocess_version": "monitor-page-v1",
        "lines": [{"text": "营业执照", "score": 0.99, "box": [[1, 2], [3, 2], [3, 4], [1, 4]]}],
        "elapsed_ms": 10.0,
        "cache_hit": False,
        "cache_origin_engine": None,
        "cache_profile_id": None,
        "completed_at": "2026-07-31T10:00:01+08:00",
    }
    payload.update(overrides)
    return payload


def test_cache_profile_id_tracks_full_runtime_identity() -> None:
    first = build_cache_profile_id(
        pdf_hash="pdf-sha",
        page_number=1,
        text_source="rapidocr",
        rapidocr_version="3.9.1",
        backend_version="1.27.0",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
        render_dpi=200,
        color_mode="rgb",
        rotation=0,
        preprocess_version="monitor-page-v1",
        cache_format_version="v1",
    )
    second = build_cache_profile_id(
        pdf_hash="pdf-sha",
        page_number=1,
        text_source="rapidocr",
        rapidocr_version="3.9.1",
        backend_version="1.27.0",
        detection_model_hash="det-sha",
        recognition_model_hash="other-rec",
        dictionary_hash="dict-sha",
        render_dpi=200,
        color_mode="rgb",
        rotation=0,
        preprocess_version="monitor-page-v1",
        cache_format_version="v1",
    )
    third = build_cache_profile_id(
        pdf_hash="pdf-sha",
        page_number=1,
        text_source="rapidocr",
        rapidocr_version="3.9.1",
        backend_version="1.27.0",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
        render_dpi=200,
        color_mode="rgb",
        rotation=90,
        preprocess_version="monitor-page-v1",
        cache_format_version="v1",
    )

    assert first != second
    assert first != third


def test_cache_reader_rejects_legacy_paddle_payload(tmp_path: Path) -> None:
    service = MonitorOcrCacheService(tmp_path)
    legacy = service.cache_path("pdf-sha", 1, "legacy-profile")
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(_sample_payload(text_source="paddleocr", profile_id=None), ensure_ascii=False),
        encoding="utf-8",
    )

    assert service.read_page_cache("pdf-sha", 1, "legacy-profile") is None


def test_cache_reader_isolates_corrupt_json_before_retry(tmp_path: Path) -> None:
    service = MonitorOcrCacheService(tmp_path)
    cache_path = service.cache_path("pdf-sha", 1, "profile-001")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text("{broken", encoding="utf-8")

    assert service.read_page_cache("pdf-sha", 1, "profile-001") is None
    assert not cache_path.exists()
    assert any(path.name.endswith(".corrupt") for path in cache_path.parent.iterdir())


def test_cache_writer_uses_atomic_replace_and_unique_temp_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = MonitorOcrCacheService(tmp_path)
    payload = _sample_payload()
    recorded: list[tuple[str, str]] = []
    real_replace = os.replace

    monkeypatch.setattr("app.services.monitor_ocr.cache.uuid4", lambda: "cafebabe")

    def tracking_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        recorded.append((str(source), str(target)))
        real_replace(source, target)

    monkeypatch.setattr("app.services.monitor_ocr.cache.os.replace", tracking_replace)

    written = service.write_page_cache_atomic(
        pdf_hash="pdf-sha",
        page_number=1,
        cache_profile_id="profile-001",
        payload=payload,
        writer_token="task-001",
    )

    assert written.exists()
    assert recorded
    assert "task-001" in Path(recorded[0][0]).name
    assert "cafebabe" in Path(recorded[0][0]).name
    assert Path(recorded[0][1]) == written


def test_cache_writer_detects_lock_conflict(tmp_path: Path) -> None:
    service = MonitorOcrCacheService(tmp_path)
    lock_path = service.lock_path("pdf-sha", 1, "profile-001")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("busy", encoding="utf-8")

    with pytest.raises(MonitorOcrCacheConflictError, match="占用|冲突"):
        service.write_page_cache_atomic(
            pdf_hash="pdf-sha",
            page_number=1,
            cache_profile_id="profile-001",
            payload=_sample_payload(),
            writer_token="task-001",
        )


def test_cached_page_result_returns_cache_metadata_without_reinvoking_ocr(
    tmp_path: Path,
) -> None:
    service = MonitorOcrCacheService(tmp_path)
    cache_path = service.write_page_cache_atomic(
        pdf_hash="pdf-sha",
        page_number=1,
        cache_profile_id="profile-001",
        payload=_sample_payload(profile_id="profile-001"),
        writer_token="task-001",
    )
    assert cache_path.exists()

    class UnexpectedEngine:
        def __call__(self, *_args, **_kwargs):
            raise AssertionError("cache hit should not invoke OCR again")

    runtime = type(
        "Runtime",
        (),
        {
            "engine": UnexpectedEngine(),
            "profile_id": "profile-001",
            "runtime_session_id": "session-001",
            "detection_model_hash": "det-sha",
            "recognition_model_hash": "rec-sha",
            "dictionary_hash": "dict-sha",
        },
    )()

    result = recognize_monitor_page_cached(
        cache_service=service,
        runtime=runtime,
        image=[[0]],
        pdf_hash="pdf-sha",
        page_number=1,
        render_dpi=200,
        rotation=0,
        preprocess_version="monitor-page-v1",
        cache_profile_id="profile-001",
        writer_token="task-001",
    )

    assert result.cache_hit is True
    assert result.cache_origin_engine == "rapidocr"
    assert result.cache_profile_id == "profile-001"
    assert result.text_source == "rapidocr"
    assert result.lines[0]["text"] == "营业执照"
    assert result.completed_at == "2026-07-31T10:00:01+08:00"


def test_untrusted_cache_payload_is_recomputed_with_fresh_runtime_result(
    tmp_path: Path,
) -> None:
    service = MonitorOcrCacheService(tmp_path)
    service.write_page_cache_atomic(
        pdf_hash="pdf-sha",
        page_number=1,
        cache_profile_id="profile-001",
        payload=_sample_payload(text_source="paddleocr", profile_id="profile-001"),
        writer_token="task-001",
    )

    class FreshEngine:
        def __call__(self, *_args, **_kwargs):
            return type(
                "Output",
                (),
                {
                    "txts": ["有效期至2027-12-31"],
                    "scores": [0.98],
                    "boxes": [[[1, 2], [3, 2], [3, 4], [1, 4]]],
                    "word_results": [],
                    "elapse": 0.02,
                },
            )()

    runtime = type(
        "Runtime",
        (),
        {
            "engine": FreshEngine(),
            "profile_id": "profile-001",
            "runtime_session_id": "session-002",
            "detection_model_hash": "det-sha",
            "recognition_model_hash": "rec-sha",
            "dictionary_hash": "dict-sha",
        },
    )()

    result = recognize_monitor_page_cached(
        cache_service=service,
        runtime=runtime,
        image=[[0]],
        pdf_hash="pdf-sha",
        page_number=1,
        render_dpi=200,
        rotation=0,
        preprocess_version="monitor-page-v1",
        cache_profile_id="profile-001",
        writer_token="task-002",
    )

    assert result.cache_hit is False
    assert result.cache_origin_engine is None
    assert result.cache_profile_id is None
    assert result.runtime_session_id == "session-002"
    assert result.lines[0]["text"] == "有效期至2027-12-31"
    assert result.completed_at
