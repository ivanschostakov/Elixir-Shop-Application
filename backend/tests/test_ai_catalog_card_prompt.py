from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from src.integrations.ai.client import APP_CATALOG_CARD_CONTRACT, ProfessorClient
from src.integrations.ai.enums import BotModel


class AppCatalogCardPromptTests(IsolatedAsyncioTestCase):
    async def test_card_policy_only_runs_in_app_chat_with_catalog_access(self):
        catalog_tool = {"type": "function", "name": "search_catalog_products"}
        for scope, tools, expected in (
            (None, [catalog_tool], True),
            ({"channel": "app"}, [catalog_tool], True),
            (None, [], False),
            ({"channel": "app", "workout_form": True}, [], False),
            ({"channel": "telegram"}, [catalog_tool], False),
        ):
            with self.subTest(scope=scope, tools=tools):
                create = AsyncMock()
                client = SimpleNamespace(
                    responses=SimpleNamespace(create=create),
                    _resolve_model_name=ProfessorClient._resolve_model_name,
                    _load_instructions=ProfessorClient._load_instructions,
                    _build_reasoning_payload=ProfessorClient._build_reasoning_payload,
                )
                await ProfessorClient._create_v2_response(
                    client, model=BotModel.FREE, conversation_id="conv_test",
                    input_payload="What about the one we discussed?", tools=tools, companion_context=scope,
                )
                payload = create.await_args.kwargs
                self.assertEqual(APP_CATALOG_CARD_CONTRACT in payload["instructions"], expected)
                self.assertEqual(payload["tools"], tools)
