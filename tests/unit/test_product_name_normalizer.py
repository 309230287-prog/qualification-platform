from app.services.product_name_normalizer import normalize_product_name


def test_normalize_product_name_extracts_code_and_preserves_business_text() -> None:
    normalized = normalize_product_name("842白芷（2）.PDF")

    assert normalized.display_name == "842白芷（2）"
    assert normalized.product_code == "842"
    assert normalized.normalized_name == "842白芷(2)"


def test_normalize_product_name_keeps_brand_and_specification_words() -> None:
    normalized = normalize_product_name("广供 黑胡椒汁 1kg 最新版.pdf")

    assert normalized.display_name == "广供 黑胡椒汁 1kg 最新版"
    assert normalized.normalized_name == "广供 黑胡椒汁 1kg 最新版"
