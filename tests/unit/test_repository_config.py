from pathlib import Path

import pytest

from app.core.repository_config import (
    CURRENT_REPOSITORY_CONFIG_SCHEMA,
    RepositoryConfig,
    RepositoryEndpoint,
    SyncPolicy,
)


def test_missing_phase_four_repository_fields_fall_back_to_standalone_defaults() -> None:
    settings = RepositoryConfig.from_payload({"config_version": 7, "legacy_marker": True})

    assert settings.schema_version == CURRENT_REPOSITORY_CONFIG_SCHEMA
    assert settings.config_version == 7
    assert settings.mode == "standalone"
    assert settings.lan.enabled is False
    assert settings.wecom.enabled is False
    assert settings.default_upload_targets == ()
    assert settings.default_read_scope == "local"
    assert settings.sync_policy.mode == "auto"
    assert settings.sync_policy.retry_failed is True
    assert settings.extra == {"legacy_marker": True}


def test_repository_paths_can_round_trip_chinese_and_unc_values() -> None:
    payload = {
        "schema_version": CURRENT_REPOSITORY_CONFIG_SCHEMA,
        "config_version": 12,
        "mode": "connected",
        "lan": {
            "enabled": True,
            "display_name": "局域网资料库",
            "archive_root": r"\\NAS-01\资质共享\正式归档",
        },
        "wecom": {
            "enabled": True,
            "display_name": "企业微信微盘",
            "source_root": r"D:\企业微信微盘\源文件",
            "archive_root": r"D:\企业微信微盘\归档总库",
        },
        "default_upload_targets": ["lan", "wecom"],
        "default_read_scope": "all_remote",
        "sync_policy": {"mode": "auto", "retry_failed": True},
    }

    settings = RepositoryConfig.from_payload(payload)

    assert settings.lan.archive_root == Path(r"\\NAS-01\资质共享\正式归档")
    assert settings.wecom.source_root == Path(r"D:\企业微信微盘\源文件")
    assert settings.wecom.archive_root == Path(r"D:\企业微信微盘\归档总库")
    assert settings.to_payload() == payload


def test_archive_subdirectories_are_derived_from_archive_root() -> None:
    settings = RepositoryConfig.from_payload(
        {
            "lan": {"enabled": True, "archive_root": r"D:\资料库"},
            "wecom": {
                "enabled": True,
                "source_root": r"D:\微盘\源文件",
                "archive_root": r"D:\微盘\归档",
            },
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
        }
    )

    assert settings.lan.merged_root == Path(r"D:\资料库") / "合并完成"
    assert settings.lan.stamped_root == Path(r"D:\资料库") / "已盖章的"
    assert settings.lan.database_root == Path(r"D:\资料库") / "数据库"
    assert settings.lan.stamp_root("广供检测章") == Path(r"D:\资料库") / "已盖章的" / "广供检测章"
    assert settings.wecom.merged_root == Path(r"D:\微盘\归档") / "合并完成"


@pytest.mark.parametrize("scope", ["local", "offline_snapshot"])
def test_connected_mode_rejects_non_remote_default_read_scope(scope: str) -> None:
    with pytest.raises(ValueError, match="默认搜索"):
        RepositoryConfig.from_payload(
            {
                "lan": {"enabled": True, "archive_root": r"D:\资料库"},
                "default_upload_targets": ["lan"],
                "default_read_scope": scope,
            }
        )


@pytest.mark.parametrize("scope", ["lan", "wecom", "all_remote", "offline_snapshot"])
def test_standalone_mode_only_allows_local_default_read_scope(scope: str) -> None:
    with pytest.raises(ValueError, match="默认搜索"):
        RepositoryConfig.from_payload({"default_read_scope": scope})


def test_disabled_repository_cannot_be_selected_as_default_upload_target() -> None:
    with pytest.raises(ValueError, match="默认上传目标"):
        RepositoryConfig.from_payload(
            {
                "lan": {"enabled": False, "archive_root": r"D:\资料库"},
                "default_upload_targets": ["lan"],
            }
        )


def test_disabled_repository_cannot_be_selected_as_default_read_scope() -> None:
    with pytest.raises(ValueError, match="默认搜索"):
        RepositoryConfig.from_payload(
            {
                "wecom": {
                    "enabled": False,
                    "source_root": r"D:\微盘\源文件",
                    "archive_root": r"D:\微盘\归档",
                },
                "default_read_scope": "wecom",
            }
        )


def test_all_remote_scope_is_rejected_without_enabled_remote_repositories() -> None:
    with pytest.raises(ValueError, match="默认搜索"):
        RepositoryConfig.from_payload({"default_read_scope": "all_remote"})


def test_paths_accept_path_objects_from_future_native_picker_calls() -> None:
    settings = RepositoryConfig.from_payload(
        {
            "lan": {"enabled": True, "archive_root": Path(r"D:\共享\归档总库")},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
        }
    )

    assert settings.lan.archive_root == Path(r"D:\共享\归档总库")
    assert settings.to_payload()["lan"]["archive_root"] == r"D:\共享\归档总库"


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"lan": {"enabled": "false", "archive_root": r"D:\资料库"}}, "布尔"),
        (
            {
                "lan": {"enabled": True, "archive_root": r"D:\资料库"},
                "default_upload_targets": ["lan"],
                "default_read_scope": "lan",
                "sync_policy": {"retry_failed": "false"},
            },
            "布尔",
        ),
    ],
)
def test_boolean_fields_require_real_json_booleans(payload: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        RepositoryConfig.from_payload(payload)


@pytest.mark.parametrize("stamp_name", ["..", ".", "a/b", "a\\b", "a:b", "a*", ""])
def test_stamp_root_rejects_unsafe_directory_names(stamp_name: str) -> None:
    settings = RepositoryConfig.from_payload(
        {
            "lan": {"enabled": True, "archive_root": r"D:\资料库"},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
        }
    )

    with pytest.raises(ValueError, match="印章"):
        settings.lan.stamp_root(stamp_name)


def test_direct_repository_endpoint_construction_still_validates_invariants() -> None:
    with pytest.raises(ValueError, match="归档总目录"):
        RepositoryEndpoint(enabled=True)


def test_direct_sync_policy_construction_rejects_non_boolean_retry_flag() -> None:
    with pytest.raises(ValueError, match="布尔"):
        SyncPolicy(retry_failed="false")


def test_direct_repository_config_construction_rejects_self_contradictory_defaults() -> None:
    with pytest.raises(ValueError, match="默认搜索"):
        RepositoryConfig(
            mode="connected",
            lan=RepositoryEndpoint(enabled=True, archive_root=Path(r"D:\资料库")),
            default_upload_targets=("lan",),
            default_read_scope="local",
        )


def test_unknown_future_fields_are_preserved_during_serialization() -> None:
    payload = {
        "schema_version": CURRENT_REPOSITORY_CONFIG_SCHEMA,
        "config_version": 3,
        "future_block": {"switch": "keep"},
    }

    settings = RepositoryConfig.from_payload(payload)

    assert settings.to_payload()["future_block"] == {"switch": "keep"}


def test_higher_schema_version_is_rejected() -> None:
    with pytest.raises(ValueError, match="更高版本"):
        RepositoryConfig.from_payload({"schema_version": CURRENT_REPOSITORY_CONFIG_SCHEMA + 1})
