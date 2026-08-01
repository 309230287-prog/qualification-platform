from pathlib import Path

import fitz
import numpy as np
import pytest

from app.services import local_ocr_service
from app.services.local_ocr_service import (
    OcrRecognition,
    OcrTextLine,
    PaddleOcrV5Engine,
    PaddleOcrV5ModelPaths,
    PaddleStructureV3ModelPaths,
    PaddleStructureV3Reviewer,
    build_difficult_ocr_variants,
    build_keyword_crops,
    build_monitor_ocr_environment_fingerprint,
    find_paddle_ocr_v5_model_paths,
    get_local_ocr_engine,
    get_local_ocr_engines,
    is_orientation_suspicious,
    recommended_ocr_runtime,
    render_pdf_pages_for_ocr,
)


def _write_two_page_pdf(path: Path) -> None:
    with fitz.open() as document:
        document.new_page(width=595, height=842)
        document.new_page(width=842, height=595)
        document.save(path)


def test_recommended_ocr_runtime_uses_controlled_parallelism() -> None:
    assert recommended_ocr_runtime(4).worker_count == 1
    assert recommended_ocr_runtime(8).worker_count == 2
    assert recommended_ocr_runtime(16).worker_count == 2
    assert recommended_ocr_runtime(16).threads_per_worker == 4


def test_render_pdf_pages_opens_document_once_and_caps_long_edge(
    tmp_path: Path, monkeypatch
) -> None:
    pdf_path = tmp_path / "two-pages.pdf"
    _write_two_page_pdf(pdf_path)
    real_open = fitz.open
    open_count = 0

    def counting_open(*args, **kwargs):
        nonlocal open_count
        open_count += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr("app.services.local_ocr_service.fitz.open", counting_open)

    images = render_pdf_pages_for_ocr(
        pdf_path,
        [0, 1],
        max_long_side=1900,
    )

    assert open_count == 1
    assert set(images) == {0, 1}
    assert max(images[0].shape[:2]) == 1900
    assert max(images[1].shape[:2]) == 1900


def test_keyword_crop_uses_tight_horizontal_region_around_label() -> None:
    image = np.zeros((1000, 1000, 3), dtype=np.uint8)
    image[:, :, 0] = np.arange(1000, dtype=np.uint16).clip(max=255).astype(np.uint8)
    recognition = OcrRecognition(
        text="有效日期至",
        lines=(
            OcrTextLine(
                text="有效日期至",
                confidence=0.99,
                box=((400, 400), (500, 400), (500, 430), (400, 430)),
            ),
        ),
        elapsed_ms=10,
    )

    crops = build_keyword_crops(
        image,
        recognition,
        keywords=("有效日期至",),
        max_long_side=1900,
    )

    assert len(crops) == 1
    assert int(crops[0][0, 0, 0]) > 0


def test_difficult_ocr_variants_suppress_red_seal_without_mutating_source() -> None:
    image = np.full((120, 180, 3), 255, dtype=np.uint8)
    image[35:85, 25:75] = (230, 20, 20)
    image[50:70, 95:150] = (0, 0, 0)
    original = image.copy()

    variants = dict(build_difficult_ocr_variants(image, max_long_side=360))

    assert np.array_equal(image, original)
    assert "red_seal_suppressed_v1" in variants
    suppressed = variants["red_seal_suppressed_v1"]
    assert int(suppressed[100, 100, 0]) == 255
    assert int(suppressed[120, 245, 0]) == 0


def test_difficult_ocr_variants_detect_red_seal_in_bgr_input() -> None:
    image = np.full((120, 180, 3), 255, dtype=np.uint8)
    image[35:85, 25:75] = (20, 20, 230)

    variants = dict(build_difficult_ocr_variants(image, max_long_side=360))

    assert "red_seal_suppressed_v1" in variants


def test_orientation_suspicious_accepts_near_half_vertical_lines() -> None:
    vertical_lines = tuple(
        OcrTextLine(
            text=f"竖排{index}",
            confidence=0.95,
            box=((10.0, 10.0), (30.0, 10.0), (30.0, 110.0), (10.0, 110.0)),
        )
        for index in range(28)
    )
    horizontal_lines = tuple(
        OcrTextLine(
            text=f"横排{index}",
            confidence=0.95,
            box=((10.0, 10.0), (110.0, 10.0), (110.0, 30.0), (10.0, 30.0)),
        )
        for index in range(30)
    )
    recognition = OcrRecognition(
        text="\n".join(line.text for line in vertical_lines + horizontal_lines),
        lines=vertical_lines + horizontal_lines,
        elapsed_ms=1.0,
    )

    assert is_orientation_suspicious(recognition) is True


def test_ocr_environment_fingerprint_changes_when_model_files_change(
    tmp_path: Path,
    monkeypatch,
) -> None:
    model_root = tmp_path / "ocr-models"
    paths = _write_fake_paddle_models(model_root)
    model_file = paths.text_recognition / "inference.pdmodel"
    model_file.write_bytes(b"version-one")
    monkeypatch.setenv("QUALIFICATION_OCR_MODEL_ROOT", str(model_root))

    first = build_monitor_ocr_environment_fingerprint()
    model_file.write_bytes(b"version-two-with-different-size")
    second = build_monitor_ocr_environment_fingerprint()

    assert first != second


def _write_fake_paddle_models(root: Path) -> PaddleOcrV5ModelPaths:
    paths = PaddleOcrV5ModelPaths.from_root(root)
    paths.text_detection.mkdir(parents=True)
    paths.text_recognition.mkdir(parents=True)
    return paths


def test_paddle_ocr_v5_uses_local_mobile_models_and_cpu(tmp_path: Path) -> None:
    paths = _write_fake_paddle_models(tmp_path / "ocr-models")
    created: list[dict[str, object]] = []

    class Pipeline:
        def predict(self, _source: object):
            return []

    def factory(**kwargs):
        created.append(kwargs)
        return Pipeline()

    engine = PaddleOcrV5Engine(paths=paths, pipeline_factory=factory)

    engine.recognize_detailed(np.zeros((20, 40, 3), dtype=np.uint8))
    engine.recognize_detailed(np.zeros((20, 40, 3), dtype=np.uint8))

    assert len(created) == 1
    assert created[0]["text_detection_model_name"] == "PP-OCRv5_mobile_det"
    assert created[0]["text_recognition_model_name"] == "PP-OCRv5_mobile_rec"
    assert created[0]["text_detection_model_dir"] == str(paths.text_detection.resolve())
    assert created[0]["text_recognition_model_dir"] == str(paths.text_recognition.resolve())
    assert created[0]["device"] == "cpu"
    assert created[0]["enable_mkldnn"] is False


def test_paddle_ocr_v5_requires_complete_local_models(tmp_path: Path) -> None:
    paths = PaddleOcrV5ModelPaths.from_root(tmp_path / "missing")
    engine = PaddleOcrV5Engine(paths=paths, pipeline_factory=lambda **_kwargs: object())

    with pytest.raises(FileNotFoundError, match="PP-OCRv5.*本地模型"):
        engine.recognize_detailed(np.zeros((20, 40, 3), dtype=np.uint8))


def test_paddle_ocr_v5_rejects_network_input(tmp_path: Path) -> None:
    paths = _write_fake_paddle_models(tmp_path / "ocr-models")
    engine = PaddleOcrV5Engine(paths=paths, pipeline_factory=lambda **_kwargs: object())

    with pytest.raises(ValueError, match="网络"):
        engine.recognize_detailed("https://example.com/license.png")


def test_paddle_ocr_v5_parses_text_scores_polygons_and_metadata(tmp_path: Path) -> None:
    paths = _write_fake_paddle_models(tmp_path / "ocr-models")

    class Result:
        @property
        def json(self):
            return {
                "res": {
                    "rec_texts": ["食品生产许可证", "有效期至 2027年10月27日"],
                    "rec_scores": [0.98, 0.96],
                    "rec_polys": [
                        [[10, 10], [210, 10], [210, 40], [10, 40]],
                        [[10, 60], [310, 60], [310, 90], [10, 90]],
                    ],
                }
            }

    class Pipeline:
        def predict(self, _source: object):
            return [Result()]

    engine = PaddleOcrV5Engine(
        paths=paths,
        pipeline_factory=lambda **_kwargs: Pipeline(),
    )

    result = engine.recognize_detailed(np.zeros((100, 400, 3), dtype=np.uint8))

    assert result.text == "食品生产许可证\n有效期至 2027年10月27日"
    assert [line.confidence for line in result.lines] == [0.98, 0.96]
    assert result.lines[1].bounds == (10.0, 60.0, 310.0, 90.0)
    assert result.source_version == "PP-OCRv5_mobile"
    assert result.preprocessing_profile == "original"
    assert result.error_message is None


def test_paddle_ocr_v5_keeps_runtime_failure_as_error_result(tmp_path: Path) -> None:
    paths = _write_fake_paddle_models(tmp_path / "ocr-models")

    class Pipeline:
        def predict(self, _source: object):
            raise RuntimeError("模型推理失败")

    engine = PaddleOcrV5Engine(
        paths=paths,
        pipeline_factory=lambda **_kwargs: Pipeline(),
    )

    result = engine.recognize_detailed(np.zeros((20, 40, 3), dtype=np.uint8))

    assert result.text == ""
    assert result.source_version == "PP-OCRv5_mobile"
    assert result.error_message == "模型推理失败"


def _write_fake_structure_models(root: Path) -> PaddleStructureV3ModelPaths:
    paths = PaddleStructureV3ModelPaths.from_root(root)
    paths.text_detection.mkdir(parents=True)
    paths.text_recognition.mkdir(parents=True)
    paths.layout_detection.mkdir(parents=True)
    return paths


def test_structure_v3_is_lazy_and_disables_unneeded_heavy_modules(tmp_path: Path) -> None:
    paths = _write_fake_structure_models(tmp_path / "ocr-models")
    created: list[dict[str, object]] = []

    class Pipeline:
        def predict(self, _source: object):
            return []

    def factory(**kwargs):
        created.append(kwargs)
        return Pipeline()

    reviewer = PaddleStructureV3Reviewer(paths=paths, pipeline_factory=factory)

    assert created == []
    reviewer.recognize_detailed(np.zeros((20, 40, 3), dtype=np.uint8))
    reviewer.recognize_detailed(np.zeros((20, 40, 3), dtype=np.uint8))

    assert len(created) == 1
    assert created[0]["layout_detection_model_name"] == "PP-DocLayout_plus-L"
    assert created[0]["text_detection_model_name"] == "PP-OCRv5_mobile_det"
    assert created[0]["text_recognition_model_name"] == "PP-OCRv5_mobile_rec"
    assert created[0]["use_table_recognition"] is False
    assert created[0]["use_formula_recognition"] is False
    assert created[0]["use_chart_recognition"] is False
    assert created[0]["device"] == "cpu"
    assert created[0]["enable_mkldnn"] is False


def test_structure_v3_parses_overall_ocr_evidence(tmp_path: Path) -> None:
    paths = _write_fake_structure_models(tmp_path / "ocr-models")

    class Pipeline:
        def predict(self, _source: object):
            return [
                {
                    "res": {
                        "overall_ocr_res": {
                            "rec_texts": ["食品生产许可证", "有效期至 2027-10-27"],
                            "rec_scores": [0.97, 0.95],
                            "rec_polys": [
                                [[1, 2], [101, 2], [101, 22], [1, 22]],
                                [[1, 30], [201, 30], [201, 50], [1, 50]],
                            ],
                        }
                    }
                }
            ]

    reviewer = PaddleStructureV3Reviewer(
        paths=paths,
        pipeline_factory=lambda **_kwargs: Pipeline(),
    )

    result = reviewer.recognize_detailed(np.zeros((60, 220, 3), dtype=np.uint8))

    assert result.text == "食品生产许可证\n有效期至 2027-10-27"
    assert result.source_version == "PP-StructureV3_layout_review"
    assert result.preprocessing_profile == "structure_review"
    assert result.lines[1].bounds == (1.0, 30.0, 201.0, 50.0)


def test_paddle_model_discovery_prefers_configured_root(
    tmp_path: Path, monkeypatch
) -> None:
    configured = tmp_path / "configured"
    bundled = tmp_path / "bundle" / "native" / "ocr"
    configured_paths = _write_fake_paddle_models(configured)
    _write_fake_paddle_models(bundled)
    monkeypatch.setenv("QUALIFICATION_OCR_MODEL_ROOT", str(configured))
    monkeypatch.setattr(local_ocr_service.sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)

    discovered = find_paddle_ocr_v5_model_paths()

    assert discovered == configured_paths


def test_packaged_model_discovery_does_not_fall_back_to_user_cache(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("QUALIFICATION_OCR_MODEL_ROOT", raising=False)
    monkeypatch.setattr(local_ocr_service.sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)

    candidates = local_ocr_service._paddle_ocr_model_candidates()

    assert Path.home() / ".paddlex" / "official_models" not in candidates


def test_packaged_models_are_staged_to_ascii_cache_from_non_ascii_install_path(
    tmp_path: Path, monkeypatch
) -> None:
    bundled = tmp_path / "中文安装目录" / "native" / "ocr"
    source_paths = _write_fake_paddle_models(bundled)
    source_paths.text_detection.joinpath("inference.json").write_text("{}")
    source_paths.text_recognition.joinpath("inference.json").write_text("{}")
    cache_parent = tmp_path / "ascii-cache"
    monkeypatch.delenv("QUALIFICATION_OCR_MODEL_ROOT", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(cache_parent))
    monkeypatch.setattr(
        local_ocr_service.sys,
        "_MEIPASS",
        str(tmp_path / "中文安装目录"),
        raising=False,
    )

    discovered = find_paddle_ocr_v5_model_paths()

    assert discovered is not None
    assert discovered != source_paths
    assert str(discovered.text_detection).isascii()
    assert str(discovered.text_recognition).isascii()
    assert discovered.text_detection.joinpath("inference.json").read_text() == "{}"
    assert source_paths.text_detection.joinpath("inference.json").read_text() == "{}"

    discovered.text_detection.joinpath("inference.json").write_text("broken")
    repaired = find_paddle_ocr_v5_model_paths()

    assert repaired == discovered
    assert repaired.text_detection.joinpath("inference.json").read_text() == "{}"
    assert any(
        path.name.endswith(".invalid")
        for path in repaired.text_detection.parents[2].iterdir()
    )


def test_ascii_ocr_cache_falls_back_to_program_data_for_non_ascii_user_paths(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("QUALIFICATION_OCR_RUNTIME_ROOT", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "中文用户" / "Local"))
    monkeypatch.setenv("TEMP", str(tmp_path / "中文用户" / "Temp"))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "program-data"))

    cache = local_ocr_service._ascii_ocr_cache_root()

    assert str(cache).isascii()
    expected = (
        tmp_path / "program-data" / "QualificationPlatformRuntime" / "ocr-models"
    ).resolve()
    assert cache == expected


def test_default_local_ocr_engine_is_one_cached_paddle_instance(
    tmp_path: Path, monkeypatch
) -> None:
    configured = tmp_path / "configured"
    _write_fake_paddle_models(configured)
    monkeypatch.setenv("QUALIFICATION_OCR_MODEL_ROOT", str(configured))
    monkeypatch.delattr(local_ocr_service.sys, "_MEIPASS", raising=False)
    get_local_ocr_engine.cache_clear()
    get_local_ocr_engines.cache_clear()
    try:
        first = get_local_ocr_engine()
        second = get_local_ocr_engine()
        engines = get_local_ocr_engines()

        assert isinstance(first, PaddleOcrV5Engine)
        assert first is second
        assert engines == (first,)
    finally:
        get_local_ocr_engine.cache_clear()
        get_local_ocr_engines.cache_clear()


def test_missing_paddle_models_do_not_fall_back_to_rapidocr(monkeypatch) -> None:
    monkeypatch.setattr(local_ocr_service, "find_paddle_ocr_v5_model_paths", lambda: None)
    get_local_ocr_engine.cache_clear()
    get_local_ocr_engines.cache_clear()
    try:
        assert get_local_ocr_engines() == ()
        assert get_local_ocr_engine() is None
    finally:
        get_local_ocr_engine.cache_clear()
        get_local_ocr_engines.cache_clear()
