import asyncio
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import BigInteger, Column, MetaData, Table, create_engine

import src.app.services.notifications.core as notifications_service
from src.database.models import CommunityAuthor, CommunityAuthorBlock, CommunityNotificationMute, UserPushToken


@dataclass
class _FakeScalarResult:
    rows: list | None = None
    scalar_value: object | None = None

    def all(self):
        return self.rows or []

    def scalars(self):
        return self

    def scalar_one(self):
        return self.scalar_value

    def scalar_one_or_none(self):
        return self.scalar_value

    def one_or_none(self):
        return self.scalar_value


class _FakeSession:
    def __init__(self, responses: list[_FakeScalarResult]):
        self._responses = responses
        self.added: list[object] = []
        self.commits = 0
        self.rollbacks = 0
        self.flushes = 0

    async def execute(self, _stmt):
        assert self._responses, "No fake DB response queued"
        return self._responses.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def test_restock_processor_sends_once_and_deactivates(monkeypatch: pytest.MonkeyPatch):
    subscription = SimpleNamespace(user_id=11, variant_id=33, is_active=True, last_seen_stock=0, notified_at=None)
    variant = SimpleNamespace(id=33, product_id=7, name="Test Variant", stock=5)
    captured_payload: dict[str, object] = {}

    session = _FakeSession(
        [
            _FakeScalarResult(rows=[(subscription, variant)]),
            _FakeScalarResult(rows=[]),
        ]
    )

    async def fake_send_push_to_user(*args, **kwargs):
        captured_payload.update(kwargs)
        return True

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    sent_count = asyncio.run(notifications_service.process_restock_notifications(session, now=notifications_service.ufa_now()))

    assert sent_count == 1
    assert subscription.is_active is False
    assert subscription.last_seen_stock == 5
    assert subscription.notified_at is not None
    assert session.commits == 1
    assert len(session.added) == 1
    assert session.added[0].type == notifications_service.DISPATCH_TYPE_RESTOCK
    assert captured_payload["title"] == "Товар снова в наличии"
    assert captured_payload["body"] == "Вариант Test Variant снова в наличии."
    assert captured_payload["data"] == {
        "type": "restock",
        "variant_id": 33,
        "variant_name": "Test Variant",
        "product_id": 7,
    }


def test_restock_processor_waits_for_stock_increase(monkeypatch: pytest.MonkeyPatch):
    subscription = SimpleNamespace(user_id=11, variant_id=33, is_active=True, last_seen_stock=5, notified_at=None)
    variant = SimpleNamespace(id=33, product_id=7, name="Test Variant", stock=5)

    session = _FakeSession(
        [
            _FakeScalarResult(rows=[]),
            _FakeScalarResult(rows=[]),
        ]
    )

    async def fake_send_push_to_user(*args, **kwargs):
        pytest.fail("Restock notification should wait until stock increases")

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    sent_count = asyncio.run(notifications_service.process_restock_notifications(session, now=notifications_service.ufa_now()))

    assert sent_count == 0
    assert subscription.is_active is True
    assert subscription.last_seen_stock == 5
    assert session.commits == 1
    assert session.added == []


def test_restock_processor_tracks_low_stock_decreases(monkeypatch: pytest.MonkeyPatch):
    subscription = SimpleNamespace(user_id=11, variant_id=33, is_active=True, last_seen_stock=5, notified_at=None)
    variant = SimpleNamespace(id=33, product_id=7, name="Test Variant", stock=2)

    session = _FakeSession(
        [
            _FakeScalarResult(rows=[]),
            _FakeScalarResult(rows=[(subscription, variant)]),
        ]
    )

    async def fake_send_push_to_user(*args, **kwargs):
        pytest.fail("Lower stock should update the baseline without sending")

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    sent_count = asyncio.run(notifications_service.process_restock_notifications(session, now=notifications_service.ufa_now()))

    assert sent_count == 0
    assert subscription.is_active is True
    assert subscription.last_seen_stock == 2
    assert session.commits == 1
    assert session.added == []


def test_inactive_customer_processor_respects_cooldown(monkeypatch: pytest.MonkeyPatch):
    now = notifications_service.ufa_now()

    first_session = _FakeSession(
        [
            _FakeScalarResult(rows=[(77, now - timedelta(days=60))]),
            _FakeScalarResult(scalar_value=None),
        ]
    )
    second_session = _FakeSession(
        [
            _FakeScalarResult(rows=[(77, now - timedelta(days=60))]),
            _FakeScalarResult(scalar_value=now),
        ]
    )

    async def fake_send_push_to_user(*args, **kwargs):
        return True

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    first_sent = asyncio.run(notifications_service.process_inactive_customer_notifications(first_session, now=now))
    second_sent = asyncio.run(notifications_service.process_inactive_customer_notifications(second_session, now=now))

    assert first_sent == 1
    assert second_sent == 0
    assert len(first_session.added) == 1
    assert first_session.added[0].type == notifications_service.DISPATCH_TYPE_INACTIVE_CUSTOMER


def test_abandoned_cart_processor_respects_cooldown(monkeypatch: pytest.MonkeyPatch):
    now = notifications_service.ufa_now()
    basket_updated_at = now - timedelta(hours=30)

    first_session = _FakeSession(
        [
            _FakeScalarResult(rows=[(88, basket_updated_at)]),
            _FakeScalarResult(scalar_value=None),
            _FakeScalarResult(scalar_value=None),
        ]
    )
    second_session = _FakeSession(
        [
            _FakeScalarResult(rows=[(88, basket_updated_at)]),
            _FakeScalarResult(scalar_value=None),
            _FakeScalarResult(scalar_value=now),
        ]
    )

    async def fake_send_push_to_user(*args, **kwargs):
        return True

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    first_sent = asyncio.run(notifications_service.process_abandoned_cart_notifications(first_session, now=now))
    second_sent = asyncio.run(notifications_service.process_abandoned_cart_notifications(second_session, now=now))

    assert first_sent == 1
    assert second_sent == 0
    assert len(first_session.added) == 1
    assert first_session.added[0].type == notifications_service.DISPATCH_TYPE_ABANDONED_CART


def test_review_reminder_processor_sends_once_per_order(monkeypatch: pytest.MonkeyPatch):
    now = notifications_service.ufa_now()

    send_session = _FakeSession(
        [
            _FakeScalarResult(rows=[(701, 91, now - timedelta(days=3))]),
            _FakeScalarResult(scalar_value=501),
            _FakeScalarResult(scalar_value=None),
        ]
    )
    skip_session = _FakeSession(
        [
            _FakeScalarResult(rows=[(701, 91, now - timedelta(days=3))]),
            _FakeScalarResult(scalar_value=None),
        ]
    )

    async def fake_send_push_to_user(*args, **kwargs):
        return True

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    sent = asyncio.run(notifications_service.process_review_reminders(send_session, now=now))
    skipped = asyncio.run(notifications_service.process_review_reminders(skip_session, now=now))

    assert sent == 1
    assert skipped == 0
    assert len(send_session.added) == 1
    assert send_session.added[0].type == notifications_service.DISPATCH_TYPE_REVIEW_REMINDER
    assert send_session.added[0].dedupe_key == "order:701"


def test_bonus_expiry_processor_warns_once_fourteen_days_before(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(notifications_service, "LOYALTY_USE_SETTLEMENT_BALANCE", False)
    now = notifications_service.ufa_now()
    credit = SimpleNamespace(
        id=501,
        user_id=91,
        points=500,
        spent_points=125,
        expires_at=now + timedelta(days=14),
    )
    session = _FakeSession(
        [
            _FakeScalarResult(rows=[credit]),
            _FakeScalarResult(scalar_value=None),
        ]
    )
    captured: dict[str, object] = {}

    async def fake_send_push_to_user(*args, **kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(notifications_service, "send_push_to_user", fake_send_push_to_user)

    sent = asyncio.run(
        notifications_service.process_bonus_expiry_notifications(session, now=now)
    )

    assert sent == 1
    assert "375 бонусов" in str(captured["body"])
    assert captured["data"]["expires_at"] == credit.expires_at.isoformat()
    assert len(session.added) == 1
    assert session.added[0].type == notifications_service.DISPATCH_TYPE_BONUS_EXPIRY


@pytest.mark.parametrize("blocked_by, muted_by, recipients", [([], [], [12, 13]), ([12], [], [13]), ([], [12], [13]), ([12], [13], [])])
def test_community_message_processor_only_notifies_eligible_opted_in_accounts(monkeypatch: pytest.MonkeyPatch, blocked_by, muted_by, recipients):
    now = notifications_service.ufa_now()
    message = SimpleNamespace(
        id=501,
        app_user_id=11,
        topic_id=23,
        deleted_at=None,
        text="  New   community message  ",
        attachments=[],
        author=SimpleNamespace(id=21, app_user_id=11, full_name="Татьяна"),
        topic=SimpleNamespace(name="Приложение", telegram_chat_id=-10099),
    )
    event = SimpleNamespace(
        message=message,
        created_at=now,
        attempts=0,
        next_attempt_at=None,
        sent_at=None,
        last_error=None,
    )
    session = _FakeSession([])
    captured: dict[str, object] = {}

    async def fake_send_push_to_users(*args, **kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(notifications_service, "send_push_to_users", fake_send_push_to_users)

    metadata = MetaData()
    Table("users", metadata, Column("id", BigInteger, primary_key=True))
    Table("community_topics", metadata, Column("id", BigInteger, primary_key=True))
    tokens, preferences, authors, blocks = [model.__table__.to_metadata(metadata) for model in (
        UserPushToken, CommunityNotificationMute, CommunityAuthor, CommunityAuthorBlock,
    )]
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        metadata.create_all(connection)
        connection.execute(tokens.insert(), [
            {"id": i, "user_id": user_id, "expo_push_token": f"token-{i}"}
            for i, user_id in enumerate([11, 12, 12, 13, 14, 15, 16], start=1)
        ])
        choices = [
            (11, -10099, None, False), (12, -10099, None, False), (13, -10099, None, False),
            (15, -20099, None, False), (16, -10099, None, True), (13, -10099, 24, True),
        ]
        choices.extend((user_id, -10099, 23, True) for user_id in muted_by)
        connection.execute(preferences.insert(), [
            {"id": i, "user_id": user_id, "telegram_chat_id": chat_id, "topic_id": topic_id, "muted": muted}
            for i, (user_id, chat_id, topic_id, muted) in enumerate(choices, start=1)
        ])
        connection.execute(authors.insert(), {"id": 22, "kind": "telegram", "telegram_peer_id": 22, "app_user_id": 11, "full_name": "Татьяна"})
        if blocked_by:
            connection.execute(blocks.insert(), [
                {"id": i, "user_id": user_id, "author_id": 22}
                for i, user_id in enumerate(blocked_by, start=1)
            ])

        async def execute(statement):
            if statement.column_descriptions[0]["entity"] is notifications_service.CommunityNotificationEvent:
                return _FakeScalarResult(rows=[event])
            if statement.column_descriptions[0]["entity"] is notifications_service.AdminMarketingAutomation:
                return _FakeScalarResult(scalar_value=SimpleNamespace(is_enabled=True, updated_at=now))
            return connection.execute(statement)

        session.execute = execute
        processed = asyncio.run(notifications_service.process_community_message_notifications(session, now=now))
    engine.dispose()

    assert processed == 1
    if not recipients:
        assert captured == {}
        assert event.sent_at == now and event.last_error is None
        return
    assert captured["user_ids"] == recipients
    assert captured["title"] == "Приложение"
    assert captured["body"] == "Татьяна: New community message"
    assert captured["data"] == {"type": "community_message", "topic_id": 23, "message_id": 501}
    assert captured["channel_id"] == "community_messages"
    assert event.sent_at == now
    assert event.last_error is None
    assert session.commits == 1


def test_community_message_processor_retries_failed_delivery(monkeypatch: pytest.MonkeyPatch):
    now = notifications_service.ufa_now()
    message = SimpleNamespace(
        id=502,
        app_user_id=None,
        topic_id=24,
        deleted_at=None,
        text="",
        attachments=[SimpleNamespace(id=1)],
        author=SimpleNamespace(id=22, app_user_id=None, full_name="Участник"),
        topic=SimpleNamespace(name="Новости", telegram_chat_id=-10099),
    )
    event = SimpleNamespace(
        message=message,
        created_at=now,
        attempts=0,
        next_attempt_at=None,
        sent_at=None,
        last_error=None,
    )
    session = _FakeSession([
        _FakeScalarResult(rows=[event]),
        _FakeScalarResult(scalar_value=SimpleNamespace(is_enabled=True, updated_at=now)),
        _FakeScalarResult(rows=[12]),
    ])

    async def fake_send_push_to_users(*args, **kwargs):
        raise RuntimeError("temporary push outage")

    monkeypatch.setattr(notifications_service, "send_push_to_users", fake_send_push_to_users)

    processed = asyncio.run(notifications_service.process_community_message_notifications(session, now=now))

    assert processed == 0
    assert event.sent_at is None
    assert event.attempts == 1
    assert event.last_error == "temporary push outage"
    assert event.next_attempt_at == now + timedelta(seconds=5)
    assert session.commits == 1


@pytest.mark.parametrize("enabled", [None, False, True])
def test_community_switch_discards_muted_messages_without_replaying_them(monkeypatch, enabled):
    now = notifications_service.ufa_now()
    policy = None if enabled is None else SimpleNamespace(is_enabled=enabled, updated_at=now)
    event = SimpleNamespace(
        message=SimpleNamespace(deleted_at=None),
        created_at=now - timedelta(seconds=1),
        sent_at=None,
        last_error="Earlier retry",
        next_attempt_at=now,
    )
    session = _FakeSession([
        _FakeScalarResult(rows=[event]),
        _FakeScalarResult(scalar_value=policy),
    ])

    async def no_push(*args, **kwargs):
        pytest.fail("Muted or old events must not be sent")

    monkeypatch.setattr(notifications_service, "send_push_to_users", no_push)
    assert asyncio.run(notifications_service.process_community_message_notifications(session, now=now)) == 1
    assert event.sent_at == now
    assert event.next_attempt_at is None
    assert event.last_error is None


def test_community_automation_has_no_editable_push_template():
    assert notifications_service.normalize_marketing_automation_settings("community_push", None) == {}
