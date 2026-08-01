from __future__ import annotations

from io import BytesIO

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


class DeliveryExcelImportError(ValueError):
    pass


_NAME_HEADERS = {"商品名称", "产品名称", "名称"}
_BRAND_HEADERS = {"品牌"}
_SPECIFICATION_HEADERS = {"规格", "规格型号"}


def parse_delivery_excel(content: bytes, *, max_items: int = 2000) -> list[dict[str, object]]:
    if not content:
        raise DeliveryExcelImportError("所选 Excel 文件为空。")
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (InvalidFileException, OSError, ValueError) as exc:
        raise DeliveryExcelImportError("无法读取所选 Excel，请确认文件格式正确。") from exc

    try:
        for worksheet in workbook.worksheets:
            header = _find_header(worksheet)
            if header is None:
                continue
            header_row, columns = header
            items: list[dict[str, object]] = []
            for row_number, values in enumerate(
                worksheet.iter_rows(min_row=header_row + 1, values_only=True),
                start=header_row + 1,
            ):
                original_name = _cell_text(_value_at(values, columns["name"]))
                if not original_name:
                    continue
                items.append(
                    {
                        "original_name": original_name,
                        "brand": _optional_cell_text(values, columns.get("brand")),
                        "specification": _optional_cell_text(
                            values, columns.get("specification")
                        ),
                        "source_row_number": row_number,
                    }
                )
                if len(items) > max_items:
                    raise DeliveryExcelImportError(
                        f"Excel 商品数量超过 {max_items} 条，请拆分后再导入。"
                    )
            if not items:
                raise DeliveryExcelImportError("Excel 中没有可导入的商品名称。")
            return items
    finally:
        workbook.close()

    raise DeliveryExcelImportError(
        "Excel 中没有找到商品名称列，请使用“商品名称”“产品名称”或“名称”。"
    )


def _find_header(worksheet: object) -> tuple[int, dict[str, int]] | None:
    for row_number, values in enumerate(
        worksheet.iter_rows(min_row=1, max_row=20, values_only=True), start=1
    ):
        columns: dict[str, int] = {}
        for index, value in enumerate(values):
            title = _normalized_header(value)
            if title in _NAME_HEADERS and "name" not in columns:
                columns["name"] = index
            elif title in _BRAND_HEADERS and "brand" not in columns:
                columns["brand"] = index
            elif title in _SPECIFICATION_HEADERS and "specification" not in columns:
                columns["specification"] = index
        if "name" in columns:
            return row_number, columns
    return None


def _normalized_header(value: object) -> str:
    return "".join(_cell_text(value).split())


def _optional_cell_text(values: tuple[object, ...], index: int | None) -> str | None:
    if index is None:
        return None
    return _cell_text(_value_at(values, index)) or None


def _value_at(values: tuple[object, ...], index: int) -> object:
    return values[index] if index < len(values) else None


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value)).strip()
    return str(value).strip()
