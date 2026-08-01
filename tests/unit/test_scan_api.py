from pathlib import Path

import httpx
import pytest

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_scan_source_api_returns_product_and_file_summary(tmp_path: Path) -> None:
    source = tmp_path / "待合并资料"
    product = source / "产品A"
    product.mkdir(parents=True)
    (product / "检测报告.pdf").write_bytes(b"pdf")
    (product / "说明.txt").write_text("note", encoding="utf-8")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/scan/source", json={"source_path": str(source)})

    assert response.status_code == 200
    assert response.json() == {
        "source_directory": str(source),
        "products": [
            {
                "name": "产品A",
                "status": "ready",
                "supported_file_count": 1,
                "unsupported_file_count": 1,
                "total_supported_bytes": 3,
            }
        ],
        "summary": {
            "product_count": 1,
            "pdf_count": 1,
            "image_count": 0,
            "unsupported_file_count": 1,
            "failed_product_count": 0,
            "total_supported_bytes": 3,
        },
    }


@pytest.mark.anyio
async def test_scan_source_api_hides_invalid_source_path_details(tmp_path: Path) -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/scan/source", json={"source_path": str(tmp_path / "missing")}
        )

    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": "SOURCE_DIRECTORY_ERROR",
        "message": "待合并资料目录不可用，请重新选择。",
    }
