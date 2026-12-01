from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.app.modules.payments.diagnostics import PaymentRoute


def test_declined_payment_is_searchable_without_logging_request_secrets(caplog):
    app = FastAPI()
    routes = APIRouter(route_class=PaymentRoute)

    def reject():
        raise HTTPException(409, {"code": "settlement_pending", "message": "private-provider-data"})

    @routes.post("/create")
    def create(body: dict, _=Depends(reject)):
        raise AssertionError("must not start payment")

    app.include_router(routes)
    response = TestClient(app).post("/create", json={"order_id": 42, "secret": "private-client-data"})
    assert response.status_code == 409
    assert "order_id=42" in caplog.text and "reason=settlement_pending" in caplog.text
    assert "private-" not in caplog.text
