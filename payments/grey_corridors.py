"""Grey payout corridors: what each country and method needs from an earner.

A corridor is one destination currency paid by one method, such as NGN to a
bank account or KES to M-Pesa. Grey's `/v1/payout-methods` lists only field
*names*. Its OpenAPI spec has the full rules (labels, allowed values, lengths,
"required when"), so those are kept in `grey_corridors.json`, generated from
the spec. To refresh it, regenerate it from
https://businessapi.grey.co/docs/openapi.json (the PayoutRequest_* schemas).

The earner's payout form is built from this file, and the same file validates
what they save, so the form and the check can't disagree.
"""
import json
import re
from functools import lru_cache
from pathlib import Path

_PATH = Path(__file__).with_name("grey_corridors.json")


@lru_cache(maxsize=1)
def _catalogue():
    with _PATH.open() as fh:
        data = json.load(fh)
    return {c["key"]: c for c in data["corridors"]}


def all_corridors():
    return list(_catalogue().values())


def get(key):
    return _catalogue().get(key or "")


class BeneficiaryError(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))


def _is_required(field, values):
    if field.get("required"):
        return True
    rule = field.get("required_when")
    return bool(rule and values.get(rule["field"]) in rule["values"])


def validate(key, beneficiary):
    """Return the cleaned beneficiary for `key`, or raise BeneficiaryError.

    Unknown keys are dropped, fixed values (like the country code) are filled
    in, and the destination rail is set, so what's saved is exactly what Grey
    will be sent.
    """
    corridor = get(key)
    if not corridor:
        raise BeneficiaryError({"corridor": "Choose a country and payout method."})
    raw = beneficiary if isinstance(beneficiary, dict) else {}
    values = {}
    for field in corridor["fields"]:
        name = field["name"]
        if "fixed" in field:
            values[name] = field["fixed"]
            continue
        value = raw.get(name)
        values[name] = str(value).strip() if value is not None else ""

    errors = {}
    for field in corridor["fields"]:
        name, label = field["name"], field.get("label") or field["name"]
        value = values.get(name, "")
        if not value:
            if _is_required(field, values):
                errors[name] = f"{label} is required."
            continue
        if field.get("enum") and value not in field["enum"]:
            errors[name] = f"Choose a valid {label.lower()}."
        elif field.get("minLength") and len(value) < field["minLength"]:
            errors[name] = f"{label} must be at least {field['minLength']} characters."
        elif field.get("maxLength") and len(value) > field["maxLength"]:
            errors[name] = f"{label} must be at most {field['maxLength']} characters."
        elif field.get("pattern") and not re.fullmatch(field["pattern"], value):
            errors[name] = f"{label} contains characters the bank won't accept."
        elif "Digits only" in (field.get("help") or "") and not value.isdigit():
            errors[name] = f"{label} should be digits only."
    if errors:
        raise BeneficiaryError(errors)

    cleaned = {k: v for k, v in values.items() if v}
    cleaned["destination"] = corridor["destination"]
    return cleaned


def is_complete(key, beneficiary):
    try:
        validate(key, beneficiary)
    except BeneficiaryError:
        return False
    return True


def holder_name(beneficiary):
    b = beneficiary or {}
    name = " ".join(x for x in (b.get("first_name"), b.get("last_name")) if x)
    return (name or b.get("account_name") or "").strip()


def account_identifier(beneficiary):
    """What the earner would recognise the account by: number, IBAN, phone."""
    b = beneficiary or {}
    for key in ("account_number", "iban", "phone_number", "email",
                "wallet_address", "document_number"):
        if b.get(key):
            return str(b[key])
    return ""
