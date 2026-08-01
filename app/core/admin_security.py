from __future__ import annotations

import base64
import json
import os
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from argon2.low_level import Type, hash_secret_raw

ADMIN_CONFIG_SCHEMA = 1
ARGON2ID_ALGORITHM = "argon2id"
ARGON2_LIMITS = {
    "time_cost": (1, 10),
    "memory_cost_kib": (8, 262_144),
    "parallelism": (1, 8),
    "hash_length": (16, 64),
    "salt_length": (8, 64),
}


class AdminSecurityError(ValueError):
    """Base error for shared administrator configuration."""


class AdminConfigNotFoundError(AdminSecurityError):
    pass


class AdminDomainAlreadyInitializedError(AdminSecurityError):
    pass


class AdminConfigConflictError(AdminSecurityError):
    pass


class AdminAuthenticationError(AdminSecurityError):
    pass


class AdminSessionLockedError(AdminSecurityError):
    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = retry_after_seconds
        message = f"管理员解锁已临时锁定，请在 {retry_after_seconds} 秒后重试。"
        super().__init__(message)


@dataclass(frozen=True)
class PasswordHasherConfig:
    time_cost: int = 3
    memory_cost_kib: int = 65536
    parallelism: int = 1
    hash_length: int = 32
    salt_length: int = 16


@dataclass(frozen=True)
class PasswordDigest:
    algorithm: str
    time_cost: int
    memory_cost_kib: int
    parallelism: int
    hash_length: int
    salt_base64: str
    hash_base64: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> PasswordDigest:
        required = {
            "algorithm",
            "time_cost",
            "memory_cost_kib",
            "parallelism",
            "hash_length",
            "salt_base64",
            "hash_base64",
        }
        if any(key not in payload for key in required):
            raise ValueError("管理员密码摘要缺少必要字段。")
        algorithm = str(payload["algorithm"])
        if algorithm != ARGON2ID_ALGORITHM:
            raise ValueError("管理员密码算法无效。")
        digest = cls(
            algorithm=algorithm,
            time_cost=int(payload["time_cost"]),
            memory_cost_kib=int(payload["memory_cost_kib"]),
            parallelism=int(payload["parallelism"]),
            hash_length=int(payload["hash_length"]),
            salt_base64=str(payload["salt_base64"]),
            hash_base64=str(payload["hash_base64"]),
        )
        _validate_digest(digest)
        return digest

    def to_payload(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm,
            "time_cost": self.time_cost,
            "memory_cost_kib": self.memory_cost_kib,
            "parallelism": self.parallelism,
            "hash_length": self.hash_length,
            "salt_base64": self.salt_base64,
            "hash_base64": self.hash_base64,
        }


@dataclass(frozen=True)
class AdminDomainConfig:
    schema_version: int = ADMIN_CONFIG_SCHEMA
    admin_domain_id: str = ""
    version: int = 1
    password: PasswordDigest | None = None
    recovery_key: PasswordDigest | None = None
    created_at: str = ""
    updated_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> AdminDomainConfig:
        schema_version = int(payload.get("schema_version", ADMIN_CONFIG_SCHEMA))
        if schema_version != ADMIN_CONFIG_SCHEMA:
            raise ValueError("管理员配置版本无效。")
        known_keys = {
            "schema_version",
            "admin_domain_id",
            "version",
            "password",
            "recovery_key",
            "created_at",
            "updated_at",
        }
        admin_domain_id = str(payload.get("admin_domain_id") or "")
        version = int(payload.get("version", 1))
        if not admin_domain_id or len(admin_domain_id) > 128:
            raise ValueError("管理员配置域编号无效。")
        if version < 1:
            raise ValueError("管理员配置版本无效。")
        return cls(
            schema_version=schema_version,
            admin_domain_id=admin_domain_id,
            version=version,
            password=PasswordDigest.from_payload(_mapping(payload.get("password"), "管理员密码")),
            recovery_key=PasswordDigest.from_payload(
                _mapping(payload.get("recovery_key"), "管理员恢复密钥")
            ),
            created_at=str(payload.get("created_at") or ""),
            updated_at=str(payload.get("updated_at") or ""),
            extra={key: value for key, value in payload.items() if key not in known_keys},
        )

    def to_payload(self) -> dict[str, Any]:
        if self.password is None or self.recovery_key is None:
            raise ValueError("管理员配置缺少密码摘要。")
        payload = dict(self.extra)
        payload.update(
            {
                "schema_version": self.schema_version,
                "admin_domain_id": self.admin_domain_id,
                "version": self.version,
                "password": self.password.to_payload(),
                "recovery_key": self.recovery_key.to_payload(),
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }
        )
        return payload


@dataclass(frozen=True)
class AdminBootstrapResult:
    config: AdminDomainConfig
    recovery_key: str


@dataclass(frozen=True)
class PasswordRotationResult:
    config: AdminDomainConfig
    recovery_key: str


@dataclass(frozen=True)
class UnlockSession:
    admin_domain_id: str
    unlocked_until: datetime


@dataclass
class _SessionState:
    failed_attempts: int = 0
    unlocked_until: datetime | None = None
    unlocked_config_version: int | None = None
    locked_until: datetime | None = None


class Argon2IdHasher:
    def __init__(self, config: PasswordHasherConfig | None = None) -> None:
        self.config = config or PasswordHasherConfig()
        _validate_hasher_config(self.config)

    def hash_secret(self, secret: str) -> PasswordDigest:
        _ensure_secret(secret, "管理员口令")
        salt = secrets.token_bytes(self.config.salt_length)
        digest = hash_secret_raw(
            secret.encode("utf-8"),
            salt,
            time_cost=self.config.time_cost,
            memory_cost=self.config.memory_cost_kib,
            parallelism=self.config.parallelism,
            hash_len=self.config.hash_length,
            type=Type.ID,
        )
        return PasswordDigest(
            algorithm=ARGON2ID_ALGORITHM,
            time_cost=self.config.time_cost,
            memory_cost_kib=self.config.memory_cost_kib,
            parallelism=self.config.parallelism,
            hash_length=self.config.hash_length,
            salt_base64=base64.b64encode(salt).decode("ascii"),
            hash_base64=base64.b64encode(digest).decode("ascii"),
        )

    def verify_secret(self, secret: str, digest: PasswordDigest) -> bool:
        _ensure_secret(secret, "管理员口令")
        candidate = hash_secret_raw(
            secret.encode("utf-8"),
            _decode_base64(digest.salt_base64, "Argon2id 盐值"),
            time_cost=digest.time_cost,
            memory_cost=digest.memory_cost_kib,
            parallelism=digest.parallelism,
            hash_len=digest.hash_length,
            type=Type.ID,
        )
        expected = _decode_base64(digest.hash_base64, "Argon2id 校验值")
        return secrets.compare_digest(candidate, expected)


class SharedAdminConfigStore:
    def __init__(
        self,
        path: Path,
        *,
        hasher: Argon2IdHasher | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.path = Path(path)
        self.hasher = hasher or Argon2IdHasher()
        self._clock = clock or utc_now

    def load(self) -> AdminDomainConfig:
        if not self.path.exists():
            raise AdminConfigNotFoundError("尚未初始化共享管理员配置。")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("共享管理员配置必须是 JSON 对象。")
        return AdminDomainConfig.from_payload(payload)

    def bootstrap(self, password: str) -> AdminBootstrapResult:
        _ensure_secret(password, "管理员密码")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            raise AdminDomainAlreadyInitializedError("共享管理员配置已存在，不能重复创建管理员。")

        recovery_key = self.generate_recovery_key()
        timestamp = format_timestamp(self._clock())
        config = AdminDomainConfig(
            admin_domain_id=uuid4().hex,
            version=1,
            password=self.hasher.hash_secret(password),
            recovery_key=self.hasher.hash_secret(recovery_key),
            created_at=timestamp,
            updated_at=timestamp,
        )
        payload = json.dumps(config.to_payload(), ensure_ascii=False, indent=2) + "\n"
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as exc:
            raise AdminDomainAlreadyInitializedError(
                "共享管理员配置已存在，不能重复创建管理员。"
            ) from exc
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            self.path.unlink(missing_ok=True)
            raise
        return AdminBootstrapResult(config=config, recovery_key=recovery_key)

    def save(self, config: AdminDomainConfig, *, expected_version: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(config.to_payload(), ensure_ascii=False, indent=2) + "\n"
        with self._update_lock():
            current = self.load()
            if current.admin_domain_id != config.admin_domain_id:
                raise AdminConfigConflictError("管理员配置域已变化，不能覆盖。")
            if current.version != expected_version:
                raise AdminConfigConflictError("管理员配置已被其他终端更新，请重新读取后再试。")
            temporary_path: Path | None = None
            try:
                with NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    suffix=".tmp",
                    delete=False,
                ) as temporary_file:
                    temporary_file.write(payload)
                    temporary_file.flush()
                    os.fsync(temporary_file.fileno())
                    temporary_path = Path(temporary_file.name)
                temporary_path.replace(self.path)
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)

    @contextmanager
    def _update_lock(self) -> Iterator[None]:
        lock_path = self.path.with_name(f"{self.path.name}.lock")
        try:
            descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as exc:
            raise AdminConfigConflictError("管理员配置正在由其他终端更新，请稍后重试。") from exc
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(f"pid={os.getpid()}\n")
                handle.flush()
            yield
        finally:
            lock_path.unlink(missing_ok=True)

    @staticmethod
    def generate_recovery_key() -> str:
        return "QP-RECOVERY-" + secrets.token_urlsafe(24)


class AdminSessionManager:
    def __init__(
        self,
        *,
        session_timeout_seconds: int = 1800,
        max_failed_attempts: int = 5,
        lockout_seconds: int = 300,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session_timeout = timedelta(seconds=session_timeout_seconds)
        self.max_failed_attempts = max_failed_attempts
        self.lockout_window = timedelta(seconds=lockout_seconds)
        self._clock = clock or utc_now
        self._states: dict[str, _SessionState] = {}
        self._lock = threading.RLock()

    def ensure_can_attempt(self, domain_id: str) -> None:
        with self._lock:
            state = self._state(domain_id)
            now = self._clock()
            if state.locked_until and state.locked_until > now:
                retry_after = int((state.locked_until - now).total_seconds())
                raise AdminSessionLockedError(max(retry_after, 1))
            if state.locked_until and state.locked_until <= now:
                state.locked_until = None
                state.failed_attempts = 0

    def record_success(self, domain_id: str, config_version: int) -> UnlockSession:
        with self._lock:
            state = self._state(domain_id)
            now = self._clock()
            state.failed_attempts = 0
            state.locked_until = None
            state.unlocked_until = now + self.session_timeout
            state.unlocked_config_version = config_version
            return UnlockSession(admin_domain_id=domain_id, unlocked_until=state.unlocked_until)

    def record_failure(self, domain_id: str) -> None:
        with self._lock:
            state = self._state(domain_id)
            now = self._clock()
            state.unlocked_until = None
            state.unlocked_config_version = None
            state.failed_attempts += 1
            if state.failed_attempts >= self.max_failed_attempts:
                state.failed_attempts = 0
                state.locked_until = now + self.lockout_window

    def is_unlocked(self, domain_id: str, config_version: int) -> bool:
        with self._lock:
            state = self._state(domain_id)
            now = self._clock()
            if state.unlocked_config_version != config_version:
                state.unlocked_until = None
                state.unlocked_config_version = None
                return False
            if state.unlocked_until and state.unlocked_until > now:
                return True
            if state.unlocked_until and state.unlocked_until <= now:
                state.unlocked_until = None
                state.unlocked_config_version = None
            return False

    def lock(self, domain_id: str) -> None:
        with self._lock:
            self._states.pop(domain_id, None)

    def _state(self, domain_id: str) -> _SessionState:
        return self._states.setdefault(domain_id, _SessionState())


class AdminDomainService:
    def __init__(self, store: SharedAdminConfigStore, sessions: AdminSessionManager) -> None:
        self.store = store
        self.sessions = sessions

    def bootstrap(self, password: str) -> AdminBootstrapResult:
        return self.store.bootstrap(password)

    def load_config(self) -> AdminDomainConfig:
        return self.store.load()

    def unlock(self, password: str) -> UnlockSession:
        config = self.store.load()
        self.sessions.ensure_can_attempt(config.admin_domain_id)
        password_is_valid = config.password is not None and self.store.hasher.verify_secret(
            password,
            config.password,
        )
        if not password_is_valid:
            self.sessions.record_failure(config.admin_domain_id)
            raise AdminAuthenticationError("管理员密码不正确。")
        return self.sessions.record_success(config.admin_domain_id, config.version)

    def is_unlocked(self) -> bool:
        config = self.store.load()
        return self.sessions.is_unlocked(config.admin_domain_id, config.version)

    def lock(self) -> None:
        config = self.store.load()
        self.sessions.lock(config.admin_domain_id)

    def change_password(self, current_password: str, new_password: str) -> PasswordRotationResult:
        config = self.store.load()
        self.sessions.ensure_can_attempt(config.admin_domain_id)
        password_is_valid = config.password is not None and self.store.hasher.verify_secret(
            current_password,
            config.password,
        )
        if not password_is_valid:
            self.sessions.record_failure(config.admin_domain_id)
            raise AdminAuthenticationError("管理员密码不正确。")
        rotated = self._rotated_config(config, new_password)
        self.store.save(rotated.config, expected_version=config.version)
        self.sessions.record_success(config.admin_domain_id, rotated.config.version)
        return rotated

    def reset_password_with_recovery_key(
        self,
        recovery_key: str,
        new_password: str,
    ) -> PasswordRotationResult:
        config = self.store.load()
        recovery_is_valid = config.recovery_key is not None and self.store.hasher.verify_secret(
            recovery_key,
            config.recovery_key,
        )
        if not recovery_is_valid:
            raise AdminAuthenticationError("管理员恢复密钥不正确。")
        rotated = self._rotated_config(config, new_password)
        self.store.save(rotated.config, expected_version=config.version)
        self.sessions.lock(config.admin_domain_id)
        self.sessions.record_success(config.admin_domain_id, rotated.config.version)
        return rotated

    def _rotated_config(
        self,
        config: AdminDomainConfig,
        new_password: str,
    ) -> PasswordRotationResult:
        _ensure_secret(new_password, "管理员密码")
        recovery_key = self.store.generate_recovery_key()
        rotated = replace(
            config,
            version=config.version + 1,
            password=self.store.hasher.hash_secret(new_password),
            recovery_key=self.store.hasher.hash_secret(recovery_key),
            updated_at=format_timestamp(self.store._clock()),
        )
        return PasswordRotationResult(config=rotated, recovery_key=recovery_key)


def format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def utc_now() -> datetime:
    return datetime.now(UTC)


def _ensure_secret(secret: str, label: str) -> None:
    if not isinstance(secret, str) or not secret:
        raise ValueError(f"{label}不能为空。")
    if len(secret) > 4096:
        raise ValueError(f"{label}过长。")


def _validate_hasher_config(config: PasswordHasherConfig) -> None:
    values = {
        "time_cost": config.time_cost,
        "memory_cost_kib": config.memory_cost_kib,
        "parallelism": config.parallelism,
        "hash_length": config.hash_length,
        "salt_length": config.salt_length,
    }
    for name, value in values.items():
        minimum, maximum = ARGON2_LIMITS[name]
        if value < minimum or value > maximum:
            raise ValueError(f"Argon2id 参数 {name} 超出允许范围。")


def _validate_digest(digest: PasswordDigest) -> None:
    config = PasswordHasherConfig(
        time_cost=digest.time_cost,
        memory_cost_kib=digest.memory_cost_kib,
        parallelism=digest.parallelism,
        hash_length=digest.hash_length,
        salt_length=len(_decode_base64(digest.salt_base64, "Argon2id 盐值")),
    )
    _validate_hasher_config(config)
    decoded_hash = _decode_base64(digest.hash_base64, "Argon2id 校验值")
    if len(decoded_hash) != digest.hash_length:
        raise ValueError("Argon2id 校验值长度无效。")


def _decode_base64(value: str, label: str) -> bytes:
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise ValueError(f"{label}格式无效。") from exc


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label}格式无效。")
    return value
