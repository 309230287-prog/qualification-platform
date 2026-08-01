from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pypdf import PdfReader, PdfWriter


class PdfMergeError(ValueError):
    """Raised when source PDFs cannot be merged into a verified output."""


class PdfMergeConflictError(PdfMergeError):
    """Raised when a merge would overwrite an existing output PDF."""


@dataclass(frozen=True)
class PdfMergeResult:
    output_path: Path
    source_file_count: int
    page_count: int


def merge_pdf_files(source_paths: list[Path], output_path: Path) -> PdfMergeResult:
    if not source_paths:
        raise PdfMergeError("没有可合并的 PDF 文件。")

    source_paths = [Path(path) for path in source_paths]
    output_path = Path(output_path)
    if output_path.exists():
        raise PdfMergeConflictError("合并结果已存在，不能覆盖。")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
    writer = PdfWriter()

    try:
        for source_path in source_paths:
            try:
                reader = PdfReader(source_path)
                if reader.is_encrypted and not reader.decrypt(""):
                    raise PdfMergeError(f"PDF 无法使用空密码打开：{source_path.name}")
                for page in reader.pages:
                    writer.add_page(page)
            except PdfMergeError:
                raise
            except Exception as exc:
                raise PdfMergeError(f"无法读取 PDF 文件：{source_path.name}") from exc

        with temporary_output.open("wb") as output_file:
            writer.write(output_file)

        try:
            verified_reader = PdfReader(temporary_output)
            page_count = len(verified_reader.pages)
        except Exception as exc:
            raise PdfMergeError("合并结果校验失败。") from exc

        if page_count == 0:
            raise PdfMergeError("合并结果没有页面。")

        temporary_output.replace(output_path)
        return PdfMergeResult(
            output_path=output_path,
            source_file_count=len(source_paths),
            page_count=page_count,
        )
    except Exception:
        temporary_output.unlink(missing_ok=True)
        raise
    finally:
        writer.close()
