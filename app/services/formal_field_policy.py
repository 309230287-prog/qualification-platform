from __future__ import annotations

_COMMON_FIELDS = frozenset({"company_name", "key_date", "expiry_date"})

_BUSINESS_LICENSE_FIELDS = _COMMON_FIELDS | frozenset({"license_number"})

_FOOD_AND_QUALIFICATION_FIELDS = _COMMON_FIELDS | frozenset(
    {
        "license_number",
        "food_category",
        "production_category",
        "licensed_scope",
    }
)

_INSPECTION_REPORT_FIELDS = _COMMON_FIELDS | frozenset(
    {
        "inspection_date",
        "report_date",
        "report_number",
        "product_name",
    }
)

_QUALIFICATION_CERTIFICATE_TYPES = frozenset(
    {
        "food_production_license",
        "food_business_license",
        "small_workshop_registration",
        "animal_epidemic_prevention_certificate",
        "halal_food_certificate",
        "halal_food_production_operation_license",
        "salt_designated_production_certificate",
    }
)


def formal_field_allowed_for_certificate(
    certificate_type: str,
    field_type: str,
) -> bool:
    """Return whether a formal field belongs to this certificate type."""

    if certificate_type == "business_license":
        return field_type in _BUSINESS_LICENSE_FIELDS
    if certificate_type == "inspection_report":
        return field_type in _INSPECTION_REPORT_FIELDS
    if certificate_type in _QUALIFICATION_CERTIFICATE_TYPES:
        return field_type in _FOOD_AND_QUALIFICATION_FIELDS
    return field_type in _COMMON_FIELDS
