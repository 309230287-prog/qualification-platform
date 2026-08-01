from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class UnsafeProjectPath(ValueError):
    """Raised when a path escapes the selected project root."""


@dataclass(frozen=True)
class ProjectPaths:
    root: Path

    _STANDARD_DIRECTORIES = (
        Path("原始资质文档"),
        Path("合并完成"),
        Path("已盖章的"),
        Path("归档") / "已完成文件",
        Path("归档") / "已完成文件" / "合并完成",
        Path("归档") / "已完成文件" / "已盖章的",
        Path("归档") / "已完成文件" / "报告清单",
        Path("隔离区"),
        Path("隔离区") / "合并完成",
        Path("隔离区") / "已盖章的",
        Path("报告"),
        Path("交付文件"),
        Path("data"),
        Path("cache") / "monitor-ocr",
        Path("config") / "preview",
        Path("logs") / "preview",
        Path("temp") / "preview",
        Path("runtime") / "ocr",
        Path("系统数据") / "config",
        Path("系统数据") / "logs",
        Path("系统数据") / "temp",
        Path("系统数据") / "work",
        Path("系统数据") / "seals",
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", Path(self.root).expanduser())

    @property
    def original_documents(self) -> Path:
        return self.resolve_relative("原始资质文档")

    @property
    def merged_documents(self) -> Path:
        return self.resolve_relative("合并完成")

    @property
    def stamped_documents(self) -> Path:
        return self.resolve_relative("已盖章的")

    @property
    def completed_archives(self) -> Path:
        return self.resolve_relative(Path("归档") / "已完成文件")

    @property
    def expired_archives(self) -> Path:
        return self.resolve_relative("隔离区")

    @property
    def reports(self) -> Path:
        return self.resolve_relative("报告")

    @property
    def delivery_files(self) -> Path:
        return self.resolve_relative("交付文件")

    @property
    def data(self) -> Path:
        return self.resolve_relative("data")

    @property
    def cache(self) -> Path:
        return self.resolve_relative("cache")

    @property
    def config(self) -> Path:
        return self.resolve_relative("config")

    @property
    def logs(self) -> Path:
        return self.resolve_relative("logs")

    @property
    def temp(self) -> Path:
        return self.resolve_relative("temp")

    @property
    def runtime(self) -> Path:
        return self.resolve_relative("runtime")

    @property
    def system_data(self) -> Path:
        return self.resolve_relative("系统数据")

    def resolve_relative(self, relative_path: str | Path) -> Path:
        relative = Path(relative_path)
        if relative.is_absolute():
            raise UnsafeProjectPath("项目内路径必须为相对路径。")

        root = self.root.resolve()
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise UnsafeProjectPath("路径超出项目根目录。") from exc
        return candidate

    def initialize(self) -> tuple[Path, ...]:
        self.root.mkdir(parents=True, exist_ok=True)
        created_or_verified: list[Path] = []
        for relative_path in self._STANDARD_DIRECTORIES:
            directory = self.resolve_relative(relative_path)
            if directory.exists() and not directory.is_dir():
                raise UnsafeProjectPath(f"标准目录位置被文件占用：{directory.name}")
            directory.mkdir(parents=True, exist_ok=True)
            created_or_verified.append(directory)
        return tuple(created_or_verified)
