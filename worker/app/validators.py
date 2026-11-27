from datetime import date
from typing import Optional
from pydantic import BaseModel
from app.db import get_conn


class GuardrailValidationRequest(BaseModel):
    product_code: str
    planned_date: date
    calendar_id: Optional[int] = None


class GuardrailValidationResult(BaseModel):
    passed: bool
    status: str  # 'PASSED' or 'BLOCKED'
    product_code: str
    errors: list[str]
    guardrail: Optional[dict] = None


def evaluate_guardrail_record(record: Optional[dict], planned_date: date) -> list[str]:
    """Validate price, promo terms, active status, validity window, and DE/EN/FR disclaimers."""
    if not record:
        return ["Product/offer record not found in brand_guardrails."]

    errors: list[str] = []
    if not record.get("is_active"):
        errors.append("Offer is marked inactive (is_active = FALSE).")

    price = record.get("price_chf")
    if price is None or float(price) <= 0:
        errors.append("Missing or invalid price_chf.")

    if not (record.get("promo_terms") or "").strip():
        errors.append("Missing promotional terms (promo_terms).")

    valid_from = record.get("valid_from")
    valid_until = record.get("valid_until")
    if not valid_from or not valid_until:
        errors.append("Missing validity date range (valid_from / valid_until).")
    elif planned_date < valid_from or planned_date > valid_until:
        errors.append(
            f"Offer invalid for planned_date {planned_date} (valid {valid_from} to {valid_until})."
        )

    for lang_col, label in (
        ("disclaimer_en", "English"),
        ("disclaimer_fr", "French"),
        ("disclaimer_de", "German"),
    ):
        if not (record.get(lang_col) or "").strip():
            errors.append(f"Missing required {label} disclaimer ({lang_col}).")

    return errors


def validate_guardrail(req: GuardrailValidationRequest) -> GuardrailValidationResult:
    """Check a product/offer in PostgreSQL and block calendar production if any rule fails."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM brand_guardrails WHERE product_code = %s",
                (req.product_code,),
            )
            record = cur.fetchone()
            errors = evaluate_guardrail_record(record, req.planned_date)
            status = "PASSED" if not errors else "BLOCKED"

            if req.calendar_id is not None:
                import json

                cur.execute(
                    """
                    UPDATE content_calendar
                    SET validation_status = %s,
                        validation_errors = %s::jsonb
                    WHERE id = %s
                    """,
                    (status, json.dumps(errors), req.calendar_id),
                )

    safe_record = None
    if record:
        safe_record = {
            **record,
            "price_chf": float(record["price_chf"]) if record["price_chf"] is not None else None,
            "valid_from": str(record["valid_from"]) if record["valid_from"] else None,
            "valid_until": str(record["valid_until"]) if record["valid_until"] else None,
            "updated_at": record["updated_at"].isoformat() if record.get("updated_at") else None,
        }

    return GuardrailValidationResult(
        passed=(status == "PASSED"),
        status=status,
        product_code=req.product_code,
        errors=errors,
        guardrail=safe_record,
    )
