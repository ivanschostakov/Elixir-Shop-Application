import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from sqlalchemy import select

from config import ufa_now
from src.app.services.community import command_cleanup, delivery, incoming, reading
from src.app.services.community.telegram_helpers import REACTION_COMMAND_REPLIES, _reaction_command
from src.database.models import CommunityAuthor, CommunityMessage, CommunityReaction, CommunityTelegramCommandCleanup, CommunityTelegramPart, CommunityTopic
from src.integrations.telegram import TelegramBotAPIError
from test_ai_companion_db import URL, database


CHAT_ID = -100123
AUTHOR_ID = 123456


def update(text, *, edit=False, **fields):
    return {"edited_message" if edit else "message": {
        "chat": {"id": CHAT_ID}, "from": {"id": AUTHOR_ID, "first_name": "Writer"},
        "text": text, "message_id": 93, "message_thread_id": 4, **fields,
    }}


def test_matches_only_the_reaction_commands():
    assert _reaction_command("/silent_reactions") == ("/silent_reactions", "", "")
    assert _reaction_command("/sound_reactions@BridgeBot") == ("/sound_reactions", "bridgebot", "")
    assert _reaction_command("/silent_reactions_archive") is None
    assert _reaction_command("Text /sound_reactions") is None


@pytest.mark.parametrize("payload,calls", [
    (update("/silent_reactions", edit=True), []),
    (update("/silent_reactions", sender_chat={"id": CHAT_ID}), []),
    (update("/silent_reactions", chat={"id": -100999}), []),
    (update("/silent_reactions@OtherBot"), ["getMe"]),
    (update("/silent_reactions another_user"), []),
    (update("/sound_reactions off"), []),
])
def test_does_not_change_anyone_on_invalid_or_other_bot_commands(monkeypatch, payload, calls):
    monkeypatch.setattr(incoming, "TELEGRAM_COMMUNITY_CHAT_ID", CHAT_ID)
    monkeypatch.setattr(incoming, "TELEGRAM_COMMUNITY_ENABLED", True)
    db = AsyncMock()
    client = AsyncMock()
    client.call.return_value = {"username": "BridgeBot"}
    assert "ignored" in asyncio.run(incoming.process_community_telegram_message(db, payload, telegram_client=client))
    assert [call.args[0] for call in client.call.await_args_list] == calls
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.skipif(not URL, reason="Set an isolated COMPANION_TEST_DB_URL")
def test_silent_reactions_keep_app_reactions_but_skip_telegram_replies(monkeypatch):
    for module in (incoming, reading, delivery):
        monkeypatch.setattr(module, "TELEGRAM_COMMUNITY_CHAT_ID", CHAT_ID)
    monkeypatch.setattr(incoming, "TELEGRAM_COMMUNITY_ENABLED", True)
    monkeypatch.setattr(delivery, "TELEGRAM_COMMUNITY_ENABLED", True)
    monkeypatch.setattr(reading, "require_community_access", AsyncMock())
    request = Request({
        "type": "http", "scheme": "https", "path": "/", "headers": [], "server": ("example.test", 443),
    })

    async def run():
        async with database() as (db, viewer):
            topic = CommunityTopic(telegram_chat_id=CHAT_ID, telegram_thread_id=4, name="Topic")
            author = CommunityAuthor(kind="user", telegram_peer_id=AUTHOR_ID, full_name="Writer")
            other = CommunityAuthor(kind="user", telegram_peer_id=654321, full_name="Other writer")
            db.add_all([topic, author, other])
            await db.flush()
            posts = []
            for telegram_id, writer in enumerate((author, other, author), start=10):
                post = CommunityMessage(
                    topic_id=topic.id, author_id=writer.id, source="telegram", text="Post", sent_at=ufa_now(),
                )
                db.add(post)
                await db.flush()
                db.add(CommunityTelegramPart(message_id=post.id, telegram_chat_id=CHAT_ID, telegram_message_id=telegram_id))
                posts.append(post.id)
            db.add_all([
                CommunityReaction(message_id=posts[0], user_id=viewer.id, emoji="👍", delivery_status="queued"),
                CommunityReaction(message_id=posts[2], user_id=viewer.id, emoji="👍", delivery_status="sent"),
            ])
            await db.commit()

            client = AsyncMock()
            client.call.return_value = {"username": "BridgeBot", "message_id": 95}

            async def command(text):
                return await incoming.process_community_telegram_message(db, update(text), telegram_client=client)

            async def react(post_id, emoji):
                return await reading.toggle_community_message_reaction(
                    db, user=viewer, topic_id=topic.id, message_id=post_id, emoji=emoji, telegram_client=client,
                )

            assert (await command("/silent_reactions@BridgeBot"))["silent_app_reactions"] is True
            assert (await command("/silent_reactions"))["silent_app_reactions"] is True
            assert not other.silent_app_reactions
            assert client.call.await_args.kwargs["data"]["text"] == "Реакции на ваши сообщения отключены."
            assert client.call.await_args.kwargs["data"]["message_thread_id"] == 4
            result = await react(posts[0], "❤️")
            assert {reaction.emoji for reaction in result if reaction.reacted_by_me} == {"👍", "❤️"}

            client.reset_mock()
            assert await delivery.relay_next_community_reaction(db, telegram_client=client)
            assert not await delivery.relay_next_community_reaction(db, telegram_client=client)
            client.call.assert_not_awaited()
            assert (await db.scalars(
                select(CommunityReaction.delivery_status).where(CommunityReaction.message_id == posts[0])
            )).all() == ["suppressed", "suppressed"]
            assert await react(posts[2], "👍") == []
            assert not await db.scalar(select(CommunityReaction.id).where(CommunityReaction.message_id == posts[2]))

            await react(posts[1], "👍")
            assert await delivery.relay_next_community_reaction(db, telegram_client=client)
            assert client.call.await_args.kwargs["data"]["reply_parameters"]["message_id"] == 11

            assert (await incoming.process_community_telegram_reaction(db, {"message_reaction": {
                "chat": {"id": CHAT_ID}, "message_id": 10, "user": {"id": 1234},
                "new_reaction": [{"type": "emoji", "emoji": "👍"}],
            }}))["reaction_updated"]
            await db.commit()
            db.expunge_all()
            page = await reading.list_community_messages(
                db, user=viewer, request=request, topic_id=topic.id, before_id=None, after_id=None,
                changed_after=None, changed_after_id=0, limit=10,
            )
            shown = {message.id: message for message in page.messages}
            assert {r.emoji: r.count for r in shown[posts[0]].reactions} == {"👍": 2, "❤️": 1}
            assert {r.emoji: r.count for r in shown[posts[1]].reactions} == {"👍": 1}

            assert (await command("/sound_reactions@BridgeBot"))["silent_app_reactions"] is False
            assert client.call.await_args.kwargs["data"]["text"] == REACTION_COMMAND_REPLIES[False]
            client.reset_mock()
            assert not await delivery.relay_next_community_reaction(db, telegram_client=client)
            client.call.assert_not_awaited()
            await react(posts[0], "❤️")
            client.call.assert_not_awaited()
            await react(posts[0], "❤️")
            assert await delivery.relay_next_community_reaction(db, telegram_client=client)
            assert client.call.await_args.kwargs["data"]["reply_parameters"]["message_id"] == 10

    asyncio.run(run())


@pytest.mark.skipif(not URL, reason="Set an isolated COMPANION_TEST_DB_URL")
def test_reaction_commands_and_replies_are_deleted_after_15_seconds(monkeypatch):
    for module in (incoming, command_cleanup):
        monkeypatch.setattr(module, "TELEGRAM_COMMUNITY_CHAT_ID", CHAT_ID)
        monkeypatch.setattr(module, "TELEGRAM_COMMUNITY_ENABLED", True)
    start = now = ufa_now()
    monkeypatch.setattr(command_cleanup, "ufa_now", lambda: now)

    async def run():
        nonlocal now
        async with database() as (db, _):
            client = AsyncMock()
            client.call.return_value = {"message_id": 95}
            result = await incoming.process_community_telegram_message(
                db, update("/silent_reactions"), telegram_client=client,
            )
            assert result["silent_app_reactions"]
            jobs = (await db.scalars(select(CommunityTelegramCommandCleanup))).all()
            assert {job.telegram_message_id for job in jobs} == {93, 95}
            assert {job.delete_at for job in jobs} == {start + timedelta(seconds=15)}

            client.reset_mock()
            now = start + timedelta(seconds=14)
            assert not await command_cleanup.delete_next_reaction_command(db, telegram_client=client)
            client.call.assert_not_awaited()

            now += timedelta(seconds=1)
            client.call.side_effect = [
                TelegramBotAPIError("rate limited", error_code=429, retry_after=2),
                True,
                TelegramBotAPIError("message to delete not found", error_code=400),
            ]
            assert await command_cleanup.delete_next_reaction_command(db, telegram_client=client)
            assert await command_cleanup.delete_next_reaction_command(db, telegram_client=client)
            assert not await command_cleanup.delete_next_reaction_command(db, telegram_client=client)
            now += timedelta(seconds=2)
            assert await command_cleanup.delete_next_reaction_command(db, telegram_client=client)
            assert not await command_cleanup.delete_next_reaction_command(db, telegram_client=client)
            assert {call.args[0] for call in client.call.await_args_list} == {"deleteMessage"}
            assert {call.kwargs["data"]["message_id"] for call in client.call.await_args_list} == {93, 95}
            assert {call.kwargs["data"]["chat_id"] for call in client.call.await_args_list} == {CHAT_ID}

    asyncio.run(run())
