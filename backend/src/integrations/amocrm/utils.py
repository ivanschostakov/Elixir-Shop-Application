from typing import Any

from src.normalize import normalize_phone


def _contact_phone_digits(phone: str, *, email_matches: bool) -> str | None:
    digits = phone.removeprefix("+")
    if not digits.isascii() or not digits.isdigit() or not 7 <= len(digits) <= 15:
        return None
    # A matching email corroborates the Russian mobile number when a legacy
    # contact uses the national format or the domestic trunk prefix.
    if email_matches and not phone.startswith("+"):
        if len(digits) == 10 and digits.startswith("9"):
            return f"7{digits}"
        if len(digits) == 11 and digits.startswith("89"):
            return f"7{digits[1:]}"
    return digits


def contact_phones_match(expected: str | None, actual: str | None, *, email_matches: bool) -> bool:
    if not expected or not actual:
        return False
    if expected == actual:
        return True
    expected_digits = _contact_phone_digits(expected, email_matches=False)
    actual_digits = _contact_phone_digits(actual, email_matches=False)
    if expected_digits is None or actual_digits is None:
        return False
    if expected_digits == actual_digits:
        return True
    return email_matches and _contact_phone_digits(expected, email_matches=True) == _contact_phone_digits(
        actual, email_matches=True,
    )


def extract_email_from_contact_obj(contact: dict[str, Any]) -> str | None:
    cfs = contact.get("custom_fields_values") or []
    if not isinstance(cfs, list): return None

    for cf in cfs:
        if not isinstance(cf, dict): continue

        code = str(cf.get("field_code") or "").upper()
        name = str(cf.get("field_name") or "").lower()

        if code == "EMAIL" or "email" in name or "почта" in name:
            for value in cf.get("values") or []:
                candidate = (value or {}).get("value")
                if isinstance(candidate, str) and "@" in candidate: return candidate.strip().lower()

    return None


def extract_phone_from_contact_obj(contact: dict[str, Any]) -> str | None:
    cfs = contact.get("custom_fields_values") or []
    if not isinstance(cfs, list): return None

    standard_fields = []
    legacy_fields = []
    for cf in cfs:
        if not isinstance(cf, dict):
            continue
        code = str(cf.get("field_code") or "").upper()
        name = str(cf.get("field_name") or "").lower()
        if code == "PHONE":
            standard_fields.append(cf)
        elif "тел" in name or "phone" in name:
            legacy_fields.append(cf)

    for field in standard_fields + legacy_fields:
        for value in field.get("values") or []:
            candidate = value.get("value") if isinstance(value, dict) else None
            if isinstance(candidate, str):
                normalized = normalize_phone(candidate)
                if normalized:
                    return normalized

    return None
