import pytest

from app.core.config import RuntimeSettings


def test_runtime_settings_use_phase_one_defaults() -> None:
    settings = RuntimeSettings()

    assert settings.bind_host == "127.0.0.1"
    assert settings.bind_port == 8773
    assert settings.default_stamp_width_mm == 55.0
    assert settings.a4_tolerance_pt == 1.0
    assert settings.max_parallel_jobs == 1
    assert settings.admin_session_timeout_seconds == 1800
    assert settings.admin_max_failed_attempts == 5
    assert settings.admin_lockout_seconds == 300


def test_runtime_settings_allow_environment_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUALIFICATION_BIND_PORT", "9876")
    monkeypatch.setenv("QUALIFICATION_DEFAULT_STAMP_WIDTH_MM", "60")
    monkeypatch.setenv("QUALIFICATION_ADMIN_SESSION_TIMEOUT_SECONDS", "600")

    settings = RuntimeSettings()

    assert settings.bind_port == 9876
    assert settings.default_stamp_width_mm == 60.0
    assert settings.admin_session_timeout_seconds == 600


def test_phase_four_collaboration_feature_is_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QUALIFICATION_PHASE4_COLLABORATION_ENABLED", raising=False)
    assert RuntimeSettings().phase4_collaboration_enabled is False

    monkeypatch.setenv("QUALIFICATION_PHASE4_COLLABORATION_ENABLED", "true")
    assert RuntimeSettings().phase4_collaboration_enabled is True
