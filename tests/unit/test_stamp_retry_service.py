import json
from pathlib import Path

from PIL import Image

from app.core.paths import ProjectPaths
from app.services.stamp_retry_service import (
    PendingStampRetry,
    RetryFailure,
    clear_pending_stamp_retry,
    load_pending_stamp_retry,
    save_pending_stamp_retry,
)


def test_pending_stamp_retry_round_trip_keeps_stable_stamp_copy(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_archive = paths.completed_archives / "合并完成" / "20260714_首次处理"
    merged_archive.mkdir(parents=True)
    (merged_archive / "产品B.pdf").write_bytes(b"merged-pdf")
    stamp_png = tmp_path / "广供检测章.png"
    Image.new("RGBA", (80, 80), (200, 0, 0, 255)).save(stamp_png)

    saved = save_pending_stamp_retry(
        paths,
        PendingStampRetry(
            original_batch_name="20260714_首次处理",
            merged_archive_dir=merged_archive,
            stamp_name="广供检测章",
            stamp_png=stamp_png,
            stamp_width_mm=65,
            failures=(
                RetryFailure(
                    file_name="产品B.pdf",
                    error="未找到安全盖章位置",
                    product_name="产品B",
                    retry_count=2,
                    first_failed_at="2026-07-18T20:10:00",
                    last_failed_at="2026-07-18T20:20:00",
                ),
            ),
        ),
    )
    stamp_png.unlink()

    loaded = load_pending_stamp_retry(paths)

    assert loaded is not None
    assert loaded.original_batch_name == "20260714_首次处理"
    assert loaded.merged_archive_dir == merged_archive.resolve()
    assert loaded.stamp_name == "广供检测章"
    assert loaded.stamp_width_mm == 65
    assert loaded.failures == (
        RetryFailure(
            file_name="产品B.pdf",
            error="未找到安全盖章位置",
            product_name="产品B",
            retry_count=2,
            first_failed_at="2026-07-18T20:10:00",
            last_failed_at="2026-07-18T20:20:00",
        ),
    )
    assert loaded.stamp_png == saved.stamp_png
    assert loaded.stamp_png.is_file()
    assert loaded.stamp_png.is_relative_to(paths.system_data)

    clear_pending_stamp_retry(paths)

    assert load_pending_stamp_retry(paths) is None


def test_loading_legacy_retry_record_supplies_metadata_defaults(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged_archive = paths.completed_archives / "合并完成" / "20260714_旧记录"
    merged_archive.mkdir(parents=True)
    stamp_png = paths.system_data / "stamps" / "旧章" / "20260714_旧记录.png"
    stamp_png.parent.mkdir(parents=True)
    Image.new("RGBA", (80, 80), (200, 0, 0, 255)).save(stamp_png)
    retry_path = paths.system_data / "config" / "pending-stamp-retry.json"
    retry_path.write_text(
        json.dumps(
            {
                "version": 1,
                "original_batch_name": "20260714_旧记录",
                "merged_archive_dir": str(merged_archive),
                "stamp_name": "旧章",
                "stamp_png": str(stamp_png),
                "stamp_width_mm": 55,
                "failures": [{"file_name": "产品A.pdf", "error": "旧错误"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    loaded = load_pending_stamp_retry(paths)

    assert loaded is not None
    assert loaded.failures[0].retry_count == 0
    assert loaded.failures[0].first_failed_at == ""
    assert loaded.failures[0].last_failed_at == ""
