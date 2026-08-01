from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_FULLWIDTH_PARENS = str.maketrans({"（": "(", "）": ")"})
_LEADING_CODE_PATTERN = re.compile(r"^(\d+)")


@dataclass(frozen=True)
class NormalizedProductName:
    display_name: str
    normalized_name: str
    product_code: str | None


def normalize_product_name(file_name: str | Path) -> NormalizedProductName:
    raw_name = Path(str(file_name)).stem.strip()
    normalized_name = " ".join(raw_name.translate(_FULLWIDTH_PARENS).split())
    product_code_match = _LEADING_CODE_PATTERN.match(normalized_name)
    product_code = product_code_match.group(1) if product_code_match else None
    return NormalizedProductName(
        display_name=raw_name,
        normalized_name=normalized_name,
        product_code=product_code,
    )
