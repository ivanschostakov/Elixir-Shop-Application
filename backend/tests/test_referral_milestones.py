import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from src.app.services.referrals import milestones as m, ms_codes


def setup_client(monkeypatch, spend="30000", program="Бонусная", own="", incoming="", rate=0):
    cid = uuid4()
    values = {m.PROGRAM_ATTRIBUTE_ID: {"name": program}, m.DISCOUNT_ATTRIBUTE_ID: rate,
              m.OWN_PROMO_ATTRIBUTE_ID: own, m.REFERRER_ATTRIBUTE_ID: incoming}
    def card(*_):
        return {"id": str(cid), "salesAmount": int(Decimal(spend)*100),
                "attributes": [{"id": key, "value": val} for key, val in values.items()]}
    async def attribute(key, *, code=None, number=None, text=None):
        return {"id": key, "value": {"name": "Партнерская"} if code == 2 else
                number if number is not None else text}
    async def update(entity, oid, patch):
        assert entity == "counterparty" and oid == cid and set(patch) == {"attributes"}
        values.update({v["id"]: v["value"] for v in patch["attributes"]})
    client = SimpleNamespace(get_counterparty=AsyncMock(side_effect=card), _update_entity=AsyncMock(side_effect=update))
    monkeypatch.setattr(m, "_attribute_builder", AsyncMock(return_value=attribute))
    monkeypatch.setattr(m, "find_ms_code_owners", AsyncMock(return_value={}))
    monkeypatch.setattr(m, "invalidate_account_settlement", AsyncMock())
    monkeypatch.setattr(m, "LOYALTY_COMPANY_PROMO_CODE", "Elixir")
    return cid, client, values


@pytest.mark.parametrize("spend,offer,eligible", [("29999.99",False,False),("30000",True,False),
    ("99999.99",True,False),("100000",True,True)])
def test_thresholds_and_idempotency(monkeypatch, spend, offer, eligible):
    cid, client, vals = setup_client(monkeypatch, spend=spend)
    first = asyncio.run(m._update_locked(client, cid, accept=False))
    again = asyncio.run(m._update_locked(client, cid, accept=False))
    assert first == again and first["offer_partner"] is offer and first["own_code_eligible"] is eligible
    assert first["own_promo_code"] is None
    client._update_entity.assert_not_awaited()
    assert vals[m.PROGRAM_ATTRIBUTE_ID]["name"] == "Бонусная" and not vals[m.REFERRER_ATTRIBUTE_ID]


def test_consent_sets_company_not_owner_and_preserves_existing_personal_code(monkeypatch):
    cid, client, vals = setup_client(monkeypatch, spend="100000", own="MY-OLD")
    result = asyncio.run(m._update_locked(client, cid, accept=True))
    assert result == asyncio.run(m._update_locked(client, cid, accept=True))
    assert not result["offer_partner"] and result["own_promo_code"] == "MY-OLD"
    assert vals[m.REFERRER_ATTRIBUTE_ID] == "Elixir" and vals[m.DISCOUNT_ATTRIBUTE_ID] == 3
    assert vals[m.PROGRAM_ATTRIBUTE_ID]["name"] == "Партнерская"
    client._update_entity.assert_awaited_once()


@pytest.mark.parametrize("setup", [{"spend":"29999.99"},{"incoming":"INVITER"},{"rate":25},
                                  {"program":"Партнерская","incoming":"OLD"}])
def test_does_not_overwrite_other_attribution_or_bypass_threshold(monkeypatch, setup):
    cid, client, _ = setup_client(monkeypatch, **setup)
    with pytest.raises(HTTPException) as err:
        asyncio.run(m._update_locked(client, cid, accept=True))
    assert err.value.status_code == 409
    client._update_entity.assert_not_awaited()


def test_check_uses_settlement_cache_even_after_threshold(monkeypatch):
    cid = uuid4()
    monkeypatch.setattr(m, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    view = SimpleNamespace(status="fresh",total_purchases_rubles=Decimal("30000"),loyalty_program=1,
                           own_promo_code=None,referrer_promo_code=None)
    monkeypatch.setattr(m, "get_account_settlement", AsyncMock(return_value=view))
    monkeypatch.setattr(m, "settlement_lock", lambda *_: pytest.fail("no writes during eligibility read"))
    user = SimpleNamespace(is_verified=True, moysklad_counterparty_id=cid)
    assert asyncio.run(m.check_milestones(None,user=user))["offer_partner"]
    view.total_purchases_rubles = Decimal("100000")
    eligible = asyncio.run(m.check_milestones(None,user=user))
    assert eligible["own_code_eligible"] and eligible["own_promo_code"] is None
    view.status = "stale"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(m.check_milestones(None,user=user))
    assert exc.value.status_code == 503


def test_collision_and_failed_readback_do_not_announce_code(monkeypatch):
    cid, client, _ = setup_client(monkeypatch, spend="100000")
    monkeypatch.setattr(m, "find_ms_code_owners", AsyncMock(return_value={uuid4():object()}))
    reserve = AsyncMock(return_value="My-Choice")
    monkeypatch.setattr(m, "_reserve_personal_code", reserve)
    with pytest.raises(HTTPException) as err:
        asyncio.run(m._claim_personal_code(None, cid, "My-Choice", client))
    assert err.value.status_code == 409
    reserve.assert_not_awaited()
    client._update_entity.assert_not_awaited()
    monkeypatch.setattr(m, "find_ms_code_owners", AsyncMock(return_value={}))
    client._update_entity.side_effect = None
    with pytest.raises(ValueError, match="not confirmed"):
        asyncio.run(m._claim_personal_code(None, cid, "My-Choice", client))


def test_personal_code_claim_writes_only_personal_attribute_and_reads_back(monkeypatch):
    cid, client, values = setup_client(monkeypatch, spend="100000", incoming="OTHER-OWNER", rate=9)
    async def owners(code, _, *, include_archived):
        assert include_archived and code.casefold() == "мой-код_1"
        return {cid: object()} if values[m.OWN_PROMO_ATTRIBUTE_ID] else {}
    monkeypatch.setattr(m, "find_ms_code_owners", owners)
    reserve = AsyncMock(return_value="Мой-Код_1")
    monkeypatch.setattr(m, "_reserve_personal_code", reserve)
    issued = asyncio.run(m._claim_personal_code(None, cid, "Мой-Код_1", client))
    again = asyncio.run(m._claim_personal_code(None, cid, "МОЙ-КОД_1", client))
    assert issued == again and issued["own_promo_code"] == "Мой-Код_1"
    client._update_entity.assert_awaited_once_with("counterparty", cid, {"attributes": [
        {"id": m.OWN_PROMO_ATTRIBUTE_ID, "value": "Мой-Код_1"},
    ]})
    assert values[m.REFERRER_ATTRIBUTE_ID] == "OTHER-OWNER" and values[m.DISCOUNT_ATTRIBUTE_ID] == 9
    reserve.assert_awaited_once()


@pytest.mark.parametrize("params,code", [({"spend":"99999.99"},"FRESH"),
    ({"spend":"100000"},"ElIXir"), ({"spend":"100000","own":"EXISTING"},"OTHER")])
def test_cannot_skip_eligibility_take_company_code_or_replace_own(monkeypatch, params, code):
    cid, client, _ = setup_client(monkeypatch, **params)
    with pytest.raises(HTTPException) as err:
        asyncio.run(m._claim_personal_code(None, cid, code, client))
    assert err.value.status_code == 409
    client._update_entity.assert_not_awaited()


@pytest.mark.parametrize("code", ["  ", "AB", "CODE;filter=foo", "undefined", "НЕ_УКАЗАН", "too long "*16])
def test_personal_code_rejects_invalid_input(code):
    with pytest.raises(HTTPException) as err:
        m._personal_code(code)
    assert err.value.status_code == 422


def test_availability_claim_search_checks_archived_cards():
    cid = uuid4()
    card = {"id": str(cid), "archived": True, "salesAmount": 0, "attributes": [
        {"id": m.OWN_PROMO_ATTRIBUTE_ID, "value": "Own-Code"}
    ]}
    client = SimpleNamespace(base_url="https://example.test", is_configured=lambda: True,
        get_page=AsyncMock(side_effect=[{"meta":{"size":0},"rows":[]}, {"meta":{"size":1},"rows":[card]}]))
    owners = asyncio.run(ms_codes.find_ms_code_owners("OWN-CODE", client, include_archived=True))
    assert set(owners) == {cid}
    assert [call.kwargs["filter"].split(";")[-1] for call in client.get_page.await_args_list] == ["archived=false", "archived=true"]


def test_personal_code_reservation_is_unique_across_sessions_and_survives_retry():
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from config import ASYNC_DB_URL
    from src.database.models import PersonalPromoClaim

    async def exercise():
        code = "TEST-" + uuid4().hex[:12]
        cids = [uuid4(), uuid4()]
        engine = create_async_engine(ASYNC_DB_URL)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async def claim(cid, value):
            async with sessions() as db:
                return await m._reserve_personal_code(db, cid, value)
        try:
            result = await asyncio.gather(claim(cids[0], code), claim(cids[1], code.lower()), return_exceptions=True)
            winner = next(i for i, value in enumerate(result) if isinstance(value, str))
            assert isinstance(result[1-winner], HTTPException) and result[1-winner].status_code == 409
            assert await claim(cids[winner], code.upper()) == result[winner]
            with pytest.raises(HTTPException) as err:
                await claim(cids[winner], code + "-other")
            assert err.value.status_code == 409
        finally:
            async with sessions.begin() as db:
                await db.execute(delete(PersonalPromoClaim).where(PersonalPromoClaim.counterparty_id.in_(cids)))
            await engine.dispose()

    asyncio.run(exercise())


def test_personal_invite_remains_usable_without_converting_owner(monkeypatch):
    cid = uuid4()
    code = ms_codes.milestone_code(cid)
    monkeypatch.setattr(ms_codes,"find_ms_code_owners",AsyncMock(return_value={cid:(code,1,Decimal(0))}))
    assert asyncio.run(ms_codes.resolve_ms_referrer(code,client=object())).id == cid
    with pytest.raises(HTTPException):
        asyncio.run(ms_codes.resolve_ms_referrer(code,buyer_id=cid,client=object()))


def test_company_invitation_cannot_be_claimed_by_private_owner(monkeypatch):
    monkeypatch.setattr(ms_codes, "LOYALTY_COMPANY_PROMO_CODE", "Elixir")
    monkeypatch.setattr(ms_codes, "find_ms_code_owners", AsyncMock(return_value={
        uuid4(): ("ELIXIR", 2, Decimal(100000))
    }))
    with pytest.raises(HTTPException) as err:
        asyncio.run(ms_codes.resolve_ms_referrer("elixir", client=object()))
    assert err.value.status_code == 409


@pytest.mark.parametrize("code,spend,status", [("Friend", None, None), ("elixir", None, 503),
    ("elixir", Decimal("29999.99"), 409), ("ELIXIR", Decimal("30000"), None)])
def test_manual_codes_before_threshold(monkeypatch, code, spend, status):
    monkeypatch.setattr(ms_codes, "LOYALTY_COMPANY_PROMO_CODE", "Elixir")
    params = dict(code=code, program=1, incoming=None, spend=spend)
    if status:
        with pytest.raises(HTTPException) as exc:
            ms_codes.check_company_threshold(**params)
        assert exc.value.status_code == status
    else:
        ms_codes.check_company_threshold(**params)


def test_offer_acceptance_honors_unprocessed_order_attribution(monkeypatch):
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def lock(_):
        yield
    cid = uuid4()
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [7])),
                         execute=AsyncMock(), scalar=AsyncMock(return_value=42))
    monkeypatch.setattr(m, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    monkeypatch.setattr(m, "settlement_lock", lock)
    monkeypatch.setattr(m, "get_moysklad_client", lambda: pytest.fail("must not modify MoySklad"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(m.check_milestones(db, user=SimpleNamespace(id=7, is_verified=True,
                                       moysklad_counterparty_id=cid), accept=True))
    assert exc.value.status_code == 409
    db.execute.assert_awaited_once()
