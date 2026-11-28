from decimal import Decimal

from fastapi import HTTPException


def verify_checkout_total(cash_due: Decimal, expected_kopecks: int | None) -> None:
    if expected_kopecks is not None and cash_due * 100 != expected_kopecks:
        raise HTTPException(409, detail={
            "code": "checkout_total_changed",
            "message": "Сумма заказа изменилась. Проверьте новый итог перед оформлением.",
            "total_kopecks": int(cash_due * 100),
        })
