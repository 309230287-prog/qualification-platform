from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.admin_security import (
    AdminAuthenticationError,
    AdminConfigConflictError,
    AdminDomainAlreadyInitializedError,
    AdminDomainService,
    AdminSessionLockedError,
    AdminSessionManager,
    Argon2IdHasher,
    PasswordHasherConfig,
    SharedAdminConfigStore,
)


class FakeClock:
    def __init__(self, now: datetime | None = None) -> None:
        self.current = now or datetime(2026, 7, 20, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, *, seconds: int = 0, minutes: int = 0) -> None:
        self.current += timedelta(seconds=seconds, minutes=minutes)


def build_service(config_path: Path, clock: FakeClock | None = None) -> AdminDomainService:
    clock = clock or FakeClock()
    hasher = Argon2IdHasher(
        PasswordHasherConfig(
            time_cost=1,
            memory_cost_kib=8,
            parallelism=1,
            hash_length=16,
            salt_length=8,
        )
    )
    store = SharedAdminConfigStore(config_path, hasher=hasher, clock=clock)
    sessions = AdminSessionManager(
        session_timeout_seconds=30,
        max_failed_attempts=2,
        lockout_seconds=60,
        clock=clock,
    )
    return AdminDomainService(store, sessions)


def test_bootstrap_creates_hashed_shared_admin_config(tmp_path: Path) -> None:
    config_path = tmp_path / "shared-admin.json"
    service = build_service(config_path)

    result = service.bootstrap("Manager#2026")
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    text = config_path.read_text(encoding="utf-8")

    assert config_path.is_file()
    assert payload["admin_domain_id"] == result.config.admin_domain_id
    assert payload["version"] == 1
    assert payload["password"]["algorithm"] == "argon2id"
    assert payload["password"]["salt_base64"]
    assert payload["password"]["hash_base64"]
    assert "Manager#2026" not in text
    assert result.recovery_key not in text


def test_existing_shared_admin_domain_cannot_be_bootstrapped_twice(tmp_path: Path) -> None:
    config_path = tmp_path / "shared-admin.json"
    first = build_service(config_path)
    second = build_service(config_path)

    first.bootstrap("Manager#2026")

    with pytest.raises(AdminDomainAlreadyInitializedError):
        second.bootstrap("Other#2026")


def test_unlock_uses_correct_password_and_expires_after_timeout(tmp_path: Path) -> None:
    clock = FakeClock()
    service = build_service(tmp_path / "shared-admin.json", clock)
    service.bootstrap("Manager#2026")

    session = service.unlock("Manager#2026")

    assert service.is_unlocked() is True
    assert session.unlocked_until == clock.current + timedelta(seconds=30)

    clock.advance(seconds=31)

    assert service.is_unlocked() is False


def test_unlock_rejects_wrong_password_and_enforces_temporary_lockout(tmp_path: Path) -> None:
    clock = FakeClock()
    service = build_service(tmp_path / "shared-admin.json", clock)
    service.bootstrap("Manager#2026")

    with pytest.raises(AdminAuthenticationError):
        service.unlock("wrong-1")
    with pytest.raises(AdminAuthenticationError):
        service.unlock("wrong-2")
    with pytest.raises(AdminSessionLockedError):
        service.unlock("Manager#2026")

    clock.advance(seconds=61)

    session = service.unlock("Manager#2026")
    assert session.admin_domain_id == service.load_config().admin_domain_id


def test_change_password_rotates_version_and_invalidates_old_password(tmp_path: Path) -> None:
    service = build_service(tmp_path / "shared-admin.json")
    service.bootstrap("Manager#2026")

    result = service.change_password("Manager#2026", "Manager#2027")

    assert result.config.version == 2
    with pytest.raises(AdminAuthenticationError):
        service.unlock("Manager#2026")

    session = service.unlock("Manager#2027")
    assert session.admin_domain_id == result.config.admin_domain_id


def test_recovery_key_can_reset_password_and_invalidate_old_key(
    tmp_path: Path,
) -> None:
    service = build_service(tmp_path / "shared-admin.json")
    bootstrap = service.bootstrap("Manager#2026")

    rotated = service.reset_password_with_recovery_key(
        bootstrap.recovery_key,
        "Manager#2028",
    )

    assert rotated.config.version == 2
    with pytest.raises(AdminAuthenticationError):
        service.unlock("Manager#2026")
    service.unlock("Manager#2028")
    with pytest.raises(AdminAuthenticationError):
        service.reset_password_with_recovery_key(bootstrap.recovery_key, "Manager#2029")


def test_concurrent_first_bootstrap_allows_only_one_domain_owner(tmp_path: Path) -> None:
    config_path = tmp_path / "shared-admin.json"
    barrier = threading.Barrier(2)

    def attempt(password: str) -> str:
        service = build_service(config_path)
        barrier.wait()
        try:
            service.bootstrap(password)
            return "created"
        except AdminDomainAlreadyInitializedError:
            return "existing"

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(attempt, "Manager#A")
        second = executor.submit(attempt, "Manager#B")

    assert sorted([first.result(), second.result()]) == ["created", "existing"]


def test_new_process_starts_locked_even_after_previous_unlock(tmp_path: Path) -> None:
    config_path = tmp_path / "shared-admin.json"
    first = build_service(config_path)
    first.bootstrap("Manager#2026")
    first.unlock("Manager#2026")

    restarted = build_service(config_path)

    assert restarted.is_unlocked() is False


def test_bootstrap_supports_nested_chinese_shared_path(tmp_path: Path) -> None:
    config_path = tmp_path / "系统配置" / "管理员" / "shared-admin.json"
    service = build_service(config_path)

    result = service.bootstrap("Manager#2026")

    assert service.load_config().admin_domain_id == result.config.admin_domain_id


def test_untrusted_argon2_parameters_are_rejected_before_verification(tmp_path: Path) -> None:
    config_path = tmp_path / "shared-admin.json"
    service = build_service(config_path)
    service.bootstrap("Manager#2026")
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["password"]["memory_cost_kib"] = 2_000_000
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="Argon2id"):
        service.unlock("Manager#2026")


def test_shared_config_version_change_invalidates_existing_unlock_session(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "shared-admin.json"
    first = build_service(config_path)
    second = build_service(config_path)
    first.bootstrap("Manager#2026")
    first.unlock("Manager#2026")

    second.change_password("Manager#2026", "Manager#2027")

    assert first.is_unlocked() is False


def test_concurrent_password_changes_cannot_overwrite_each_other(tmp_path: Path) -> None:
    config_path = tmp_path / "shared-admin.json"
    build_service(config_path).bootstrap("Manager#2026")
    first = build_service(config_path)
    second = build_service(config_path)
    barrier = threading.Barrier(2)

    def rotate(service: AdminDomainService, new_password: str) -> str:
        barrier.wait()
        try:
            service.change_password("Manager#2026", new_password)
            return "changed"
        except (AdminAuthenticationError, AdminConfigConflictError):
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_result = executor.submit(rotate, first, "Manager#A")
        second_result = executor.submit(rotate, second, "Manager#B")

    assert sorted([first_result.result(), second_result.result()]) == ["changed", "conflict"]
    assert build_service(config_path).load_config().version == 2
