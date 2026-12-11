import asyncio
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.app.modules.users.me import companion
from src.app.modules.users.me.companion import course_draft, course_review, service
from src.app.services import rate_limit
from src.app.services.ai.companion import course_catalog, course_trace
from src.app.services.ai.companion.course_intake import (
    REVIEWED_PROTOCOL_KIND, CourseIntakeProviderUnavailable, CourseIntakeUnavailable,
    LocalIntakes, ProtocolStage, WebIntakes, propose_course_intakes,
)
from src.app.services.ai.companion.schemas import Action, CourseDraftRequest, CourseReviewRequest
from src.app.services.stock_visibility import StockVisibilityPolicy
from src.integrations import ai


@pytest.fixture(autouse=True)
def catalog_stock_policy(monkeypatch):
    monkeypatch.setattr(course_catalog, "get_stock_visibility_policy", AsyncMock(return_value=StockVisibilityPolicy()))


def catalog_product(product_id, name, description=None, *, categories=(), variants=(), usage=None, expiration=None):
    return SimpleNamespace(
        id=product_id, name=name, sku=f"CAT-{product_id}", image_url="", description=description,
        usage=usage, expiration=expiration, certificates=[], variants=list(variants),
        products_by_category=[SimpleNamespace(category=category) for category in categories],
    )


def catalog_variant(variant_id, price):
    return SimpleNamespace(id=variant_id, name="Paperback", archived=False, price=price, stock=2, sku=None, image_url="")


def questionnaire(**changes):
    values = {"profile_id": 9, "sex": "male", "answers": {
        "goal": "Set a goal", "restrictions": "yes", "pregnancy": "yes", "topics": ["wellbeing"],
    }, "medical": {"doctor_restrictions": "Discuss with doctor"}}
    return CourseReviewRequest.model_validate({**values, **changes})


def test_intake_extraction_schemas_emit_a_json_number_for_the_decimal_amount():
    for model in (LocalIntakes, WebIntakes):
        amount_schema = model.model_json_schema()["$defs"]["ExtractedStage"]["properties"]["amount"]
        assert amount_schema == {"title": "Amount", "type": "number", "exclusiveMinimum": 0, "maximum": 1_000_000}
    protocol = {"start_day": 0, "end_day": 1, "amount": "0.125", "unit": "tablet", "interval_days": 1,
                "times": ["12:00"], "route": "oral"}
    assert ProtocolStage.model_validate(protocol).amount == Decimal("0.125")
    with pytest.raises(ValidationError):
        ProtocolStage.model_validate({**protocol, "amount": 0})


@pytest.mark.parametrize("kind, sku, expected", [(REVIEWED_PROTOCOL_KIND, "VAR-1", True), ("article", "VAR-1", False),
                                                  (REVIEWED_PROTOCOL_KIND, "OTHER", False)])
def test_intake_draft_distinguishes_reviewed_protocols_from_reference_material(kind, sku, expected):
    protocol = {"title": "Fixture protocol", "source_url": "https://example.test/protocol", "eligibility": "Fixture only",
                "items": [{"product_sku": "PRODUCT-1", "variant_sku": sku, "stages": [{
                    "start_day": 0, "end_day": 2, "amount": 1, "unit": "tablet", "interval_days": 2,
                    "times": ["12:00"], "route": "oral",
                }]}]}
    excerpt = "The report documents the studied population."
    search = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(file_id="fixture-file", filename="Fixture.docx",
        attributes={"kind": kind}, content=[SimpleNamespace(text=json.dumps(protocol)), SimpleNamespace(text=excerpt)])]))
    extract = AsyncMock(return_value={"items": []})
    client = SimpleNamespace(with_options=lambda **_: SimpleNamespace(vector_stores=SimpleNamespace(search=search)),
                             extract_course_intakes=extract)
    cards = [{"id": 1, "name": "Fixture", "sku": "PRODUCT-1", "variants": [{"id": 2, "sku": "VAR-1", "available": True}]}]
    if expected:
        result = asyncio.run(propose_course_intakes(client, cards, date(2030, 1, 3), "UTC"))
    else:
        with pytest.raises(CourseIntakeUnavailable, match="Недостаточно данных по позициям: Fixture"):
            asyncio.run(propose_course_intakes(client, cards, date(2030, 1, 3), "UTC"))
    assert search.call_args.kwargs["query"] == "Fixture"
    assert "filters" not in search.call_args.kwargs
    if expected:
        assert result.plan.source == "ai_recommended_plan"
        assert result.plan.items[0].variant_id == 2
        assert result.plan.items[0].stages[0].end_date == date(2030, 1, 5)
        assert result.references[0].source_url == protocol["source_url"]
        extract.assert_not_awaited()
    else:
        assert extract.await_count == 2
        assert extract.await_args.kwargs == {"web": True}


@pytest.mark.parametrize("invalid", [None, "amount", "quote", "variant", "time", "source", "web_unavailable"])
def test_course_draft_extracts_independent_schedules_from_catalog_and_documents(invalid):
    usage = "Fixture A: take 1 tablet orally every two days for five days."
    leaflet = "Fixture B: take 2 capsules orally at 20:30 daily for three days."
    cards = [
        {"id": 1, "name": "Fixture A", "sku": "A", "usage": usage,
         "variants": [{"id": 11, "name": "Tablets", "sku": None, "available": True}]},
        {"id": 2, "name": "Fixture B", "sku": "B",
         "variants": [{"id": 22, "name": "Capsules", "sku": None, "available": True},
                      {"id": 23, "name": "Unavailable", "sku": None, "available": False}]},
    ]
    async def search_product(*args, query, **kwargs):
        if query == "Fixture A":
            raise TimeoutError()
        return SimpleNamespace(data=[SimpleNamespace(file_id="file-b", filename="Leaflet B.pdf",
            attributes={}, content=[SimpleNamespace(text=leaflet)])])

    search = AsyncMock(side_effect=search_product)
    stage_b = {"start_day": 0, "end_day": 2, "amount": 2, "unit": "capsule", "interval_days": 1,
               "times": ["20:30"], "suggested_times": False, "route": "oral"}
    row = {"product_id": 2, "variant_id": 22, "source_id": 1, "excerpt": leaflet, "stages": [dict(stage_b)]}
    if invalid == "amount": row["stages"][0]["amount"] = 5
    if invalid == "time": row["stages"][0]["times"] = ["12:30"]
    if invalid == "quote": row["excerpt"] = "An excerpt that does not exist."
    if invalid == "variant": row["variant_id"] = 23
    if invalid in {"source", "web_unavailable"}: row["source_id"] = 9
    source_url = "https://dailymed.nlm.nih.gov/fixture-b"

    async def extract_schedule(data, schema, *, web=False):
        if web:
            assert [product["id"] for product in data["products"]] == [2]
            assert "sources" not in data["products"][0]
            if invalid == "web_unavailable":
                raise TimeoutError()
            return {"items": [{"product_id": 2, "variant_id": 22, "excerpt": leaflet,
                               "source_url": source_url, "stages": [stage_b]}]}
        return {"items": [row, {"product_id": 1, "variant_id": 11, "source_id": 1,
            "excerpt": usage, "stages": [{"start_day": 0, "end_day": 4, "amount": 1, "unit": "tablet", "interval_days": 2,
                                         "times": ["08:00"], "suggested_times": True, "route": "oral"}]}]}

    extract = AsyncMock(side_effect=extract_schedule)
    client = SimpleNamespace(with_options=lambda **_: SimpleNamespace(vector_stores=SimpleNamespace(search=search)),
                             extract_course_intakes=extract)
    if invalid == "web_unavailable":
        with pytest.raises(CourseIntakeProviderUnavailable, match="временно недоступен"):
            asyncio.run(propose_course_intakes(client, cards, date(2030, 1, 3), "UTC", language="en"))
        return
    result = asyncio.run(propose_course_intakes(client, cards, date(2030, 1, 3), "UTC", language="en"))
    assert {call.kwargs["query"] for call in search.await_args_list} == {"Fixture A", "Fixture B"}
    assert [variant["id"] for variant in extract.await_args_list[0].args[0]["products"][1]["variants"]] == [22]
    assert result.plan.name == "Course schedule"
    stage = result.plan.items[0].stages[0]
    assert (stage.start_date, stage.end_date, stage.interval_days) == (date(2030, 1, 3), date(2030, 1, 7), 2)
    assert stage.times[0].isoformat() == "08:00:00"
    assert result.references[0].excerpt == usage
    assert result.references[0].suggested_times
    assert [item.variant_id for item in result.plan.items] == [11, 22]
    assert result.plan.items[1].stages[0].times[0].isoformat() == "20:30:00"
    assert result.references[1].excerpt == leaflet
    assert result.references[1].source_url == (source_url if invalid else None)
    assert extract.await_count == (2 if invalid else 1)
    assert result.missing_products == []


def test_web_intake_cites_only_sources_returned_by_the_search_tool():
    from src.integrations.ai.client import ProfessorClient

    returned = "https://dailymed.nlm.nih.gov/fixture"
    missing = "https://dailymed.nlm.nih.gov/invented"
    disallowed = "https://dailymed.nlm.nih.gov.example.test/fixture"
    create = AsyncMock(return_value=SimpleNamespace(
        output_text=json.dumps({"items": [{"source_url": url} for url in (returned, missing, disallowed)]}),
        output=[SimpleNamespace(type="web_search_call", action=SimpleNamespace(
            sources=[SimpleNamespace(url=url) for url in (returned, disallowed)],
        ))],
    ))

    class StubClient(ProfessorClient):
        def __init__(self):
            pass

        def with_options(self, **kwargs):
            return SimpleNamespace(responses=SimpleNamespace(create=create))

    result = asyncio.run(StubClient().extract_course_intakes({"products": [{"id": 1}]}, {}, web=True))
    assert result == {"items": [{"source_url": returned}]}
    sent = create.await_args.kwargs
    assert sent["tool_choice"] == "required"
    assert sent["tools"][0]["type"] == "web_search"
    assert "dailymed.nlm.nih.gov" in sent["tools"][0]["filters"]["allowed_domains"]


def test_course_draft_trace_captures_http_bodies_only_for_the_configured_account(monkeypatch, caplog):
    monkeypatch.setattr(course_trace.config, "AI_COURSE_DRAFT_TRACE_USER_ID", 17)
    monkeypatch.setattr(course_trace.config, "AI_COURSE_DRAFT_TRACE_UNTIL", 200)
    monkeypatch.setattr(course_trace, "time", lambda: 100)
    payload = CourseDraftRequest(questionnaire=questionnaire(), selection_token="signed-selection", product_ids=[42])
    request = SimpleNamespace(json=AsyncMock(return_value=payload.model_dump(mode="json")))
    monkeypatch.setattr(companion, "build_course_draft", AsyncMock(side_effect=HTTPException(422, "Данных недостаточно")))

    async def run():
        for user_id in (17, 18):
            with pytest.raises(HTTPException, match="Данных недостаточно"):
                await course_draft(payload, request, SimpleNamespace(id=user_id), SimpleNamespace())
        with pytest.raises(HTTPException, match="Данных недостаточно"):
            monkeypatch.setattr(course_trace, "time", lambda: 200)
            await course_draft(payload, request, SimpleNamespace(id=17), SimpleNamespace())

    with caplog.at_level("INFO", logger="openai.course_draft.trace"):
        asyncio.run(run())
    request.json.assert_awaited_once()
    sent, received = (record.getMessage() for record in caplog.records)
    assert '"selection_token": "[redacted]"' in sent
    assert "signed-selection" not in caplog.text
    assert '\n    "product_ids": [\n        42' in sent
    assert 'status=422 | body=\n{\n    "detail": "Данных недостаточно"\n}' in received
    assert sent.split(" | ")[1] == received.split(" | ")[1]


def test_course_draft_trace_records_raw_provider_bodies_with_matching_call_ids(caplog):
    request = {"input": '{"products": [{"id": 42}]}', "model": "fixture"}
    provider_body = {"output": [{"type": "message", "content": [{"text": '{"items": []}'}]}]}
    ordinary_call = AsyncMock()
    traced_call = AsyncMock(return_value=SimpleNamespace(
        status_code=200, text=json.dumps(provider_body), parse=lambda: provider_body,
    ))
    resource = SimpleNamespace(create=ordinary_call, with_raw_response=SimpleNamespace(create=traced_call))

    async def run():
        with course_trace.trace_course_draft(17):
            assert await course_trace.trace_openai_call("intake_web", resource, "create", **request) == provider_body
        await course_trace.trace_openai_call("intake_web", resource, "create", **request)

    with caplog.at_level("INFO", logger="openai.course_draft.trace"):
        asyncio.run(run())
    traced_call.assert_awaited_once_with(**request)
    ordinary_call.assert_awaited_once_with(**request)
    sent, received = (record.getMessage() for record in caplog.records)
    assert sent.split(" | ")[1:4] == received.split(" | ")[1:4]
    assert json.loads(sent.split(" | body=\n")[1])["input"] == {"products": [{"id": 42}]}
    assert json.loads(received.split(" | body=\n")[1])["output"][0]["content"][0]["text"] == {"items": []}


@pytest.mark.parametrize("note", ["", "   "])
def test_course_requires_doctor_note_before_review_and_before_save(note):
    with pytest.raises(ValidationError, match="Опишите ограничения врача"):
        questionnaire(medical={"doctor_restrictions": note})

    async def run():
        db = SimpleNamespace(flush=AsyncMock())
        profile = SimpleNamespace(version=1, data={"sex": "male"}, settings={})
        action = Action(kind="course_program", request_key="course-review-test", expected_version=1,
            course_profile={}, course_program={"title": "Course goal", "answers": {"goal": "Goal", "restrictions": "yes", "topics": ["wellbeing"]}})
        with pytest.raises(HTTPException, match="Опишите ограничения врача"):
            await service.apply_payload(db, 1, profile, action)
        db.flush.assert_not_awaited()
    asyncio.run(run())


def test_course_review_needs_recorded_consent_and_sends_only_questionnaire(monkeypatch):
    select_categories = AsyncMock(return_value={"category_ids": [0]})
    model = SimpleNamespace(select_course_categories=select_categories, review_course_questionnaire=AsyncMock(return_value={
        "focus": "wellbeing", "catalog_plan": {"topics": ["wellbeing"], "products": [{"product_id": 23, "topic": "wellbeing"}]},
    }))
    monkeypatch.setattr(ai, "get_professor_client", lambda: model)
    require = AsyncMock(side_effect=HTTPException(403, "Consent required"))
    monkeypatch.setattr(service, "require_mentor_ai_consent", require)
    monkeypatch.setattr(service, "profile_for", AsyncMock(return_value=SimpleNamespace(
        id=9, enabled=True, data={"sex": "male", "preferences": "not part of questionnaire"},
    )))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(companion, "available_course_products", AsyncMock(return_value=[
        catalog_product(23, "Paper journal"),
    ]))

    async def run():
        db = SimpleNamespace(commit=AsyncMock())
        with pytest.raises(HTTPException, match="Consent required"):
            await course_review(questionnaire(), SimpleNamespace(), SimpleNamespace(id=1), db)
        model.review_course_questionnaire.assert_not_awaited()
        select_categories.assert_not_awaited()
        require.side_effect = None
        result = await course_review(questionnaire(), SimpleNamespace(), SimpleNamespace(id=1), db)
        sent = model.review_course_questionnaire.call_args.args[0]
        assert sent["medical"] == {"doctor_restrictions": "Discuss with doctor"}
        assert sent["answers"]["pregnancy"] == "skip"
        assert [card["id"] for card in sent["catalog"]] == [23]
        routing_input = select_categories.call_args.args[0]
        assert set(routing_input) == {"goal", "feedback", "categories", "previous_products"}
        assert [category["id"] for category in routing_input["categories"]] == [0]
        assert "not part of questionnaire" not in str(sent)
        assert result.focus == "wellbeing"
        assert [product.id for product in result.products] == [23]
        assert result.selection_token
    asyncio.run(run())


@pytest.mark.parametrize("include_presentation", [False, True])
def test_course_draft_and_revision_use_only_confirmed_products(monkeypatch, include_presentation):
    products = {item: catalog_product(item, f"Product {item}") for item in (23, 24)}
    tracking = {"first_checkin": "record_baseline", "weekly_review": "review_routine"}
    catalog = {"topics": ["wellbeing"], "products": [{"product_id": 24, "topic": "wellbeing"}]}
    draft_output = {"focus": "wellbeing", "catalog_plan": catalog, "tracking_plan": tracking}
    if include_presentation:
        draft_output["presentation"] = {"description": "Track consistency", "purposes": [{"product_id": 24, "purpose": "Invented purpose"}]}
        monkeypatch.setattr(service, "current_plan", AsyncMock(return_value=None))
    model = SimpleNamespace(
        select_course_categories=AsyncMock(return_value={"category_ids": [0]}),
        review_course_questionnaire=AsyncMock(return_value={
            "focus": "wellbeing", "catalog_plan": {**catalog, "products": [
                *catalog["products"], {"product_id": 23, "topic": "wellbeing"},
            ]},
        }),
        draft_mentor_course=AsyncMock(return_value=draft_output),
    )
    monkeypatch.setattr(ai, "get_professor_client", lambda: model)
    monkeypatch.setattr(service, "require_mentor_ai_consent", AsyncMock())
    monkeypatch.setattr(service, "profile_for", AsyncMock(return_value=SimpleNamespace(id=9, version=1, enabled=True, data={"sex": "male"})))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())

    async def available(_db, *, ids=None, include_details=False):
        return [products[item] for item in (products if ids is None else ids) if item in products]

    monkeypatch.setattr(companion, "available_course_products", available)

    async def run():
        db, user, request = SimpleNamespace(commit=AsyncMock()), SimpleNamespace(id=1), SimpleNamespace()
        survey = questionnaire()
        review = await course_review(survey, request, user, db)
        arguments = {"questionnaire": survey, "selection_token": review.selection_token, "include_presentation": include_presentation}
        with pytest.raises(HTTPException) as error:
            await course_draft(CourseDraftRequest(**arguments, product_ids=[99]), request, user, db)
        assert error.value.status_code == 422
        model.draft_mentor_course.assert_not_awaited()

        draft = await course_draft(CourseDraftRequest(**arguments, product_ids=[24]), request, user, db)
        assert draft.catalog_plan.product_ids == [24]
        if include_presentation:
            assert draft.presentation.description == "Track consistency"
            assert draft.presentation.purposes[0].purpose is None
            assert model.draft_mentor_course.call_args.args[0]["recorded_purposes"] == {}
        else:
            assert draft.presentation is None
            assert "recorded_purposes" not in model.draft_mentor_course.call_args.args[0]
        revised = await course_draft(CourseDraftRequest(
            **arguments, product_ids=[24], feedback="Change the weekly review",
            previous=draft.model_dump(exclude={"preview_token", "choice_explanations"}),
        ), request, user, db)
        assert revised.preview_token
        sent = model.draft_mentor_course.call_args.args[0]
        assert [item["id"] for item in sent["selected_products"]] == [24]
        assert sent["feedback"] == "Change the weekly review"
        assert sent["previous"]["tracking_plan"] == tracking
        del products[24]
        with pytest.raises(HTTPException, match="Наличие товаров изменилось"):
            await course_draft(CourseDraftRequest(**arguments, product_ids=[24]), request, user, db)
        assert model.draft_mentor_course.await_count == 2
    asyncio.run(run())


@pytest.mark.parametrize("error_type, status", [(CourseIntakeUnavailable, 422), (CourseIntakeProviderUnavailable, 503)])
def test_course_draft_endpoint_does_not_sign_a_partial_schedule(monkeypatch, error_type, status):
    from src.app.services.ai.companion.course_preview import course_digest, sign_course_preview

    survey = questionnaire()
    sanitized = {"answers": survey.answers.model_dump(mode="json"), "language": "ru"}
    profile = SimpleNamespace(id=9, version=1, settings={})
    monkeypatch.setattr(companion, "course_questionnaire", AsyncMock(return_value=(profile, sanitized)))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())
    product = catalog_product(24, "Fixture product")
    monkeypatch.setattr(companion, "available_course_products", AsyncMock(return_value=[product]))
    monkeypatch.setattr(ai, "get_professor_client", lambda: SimpleNamespace(draft_mentor_course=AsyncMock(return_value={
        "focus": "wellbeing", "catalog_plan": {"topics": ["wellbeing"], "products": [{"product_id": 24, "topic": "wellbeing"}]},
        "tracking_plan": {"first_checkin": "record_baseline", "weekly_review": "review_routine"},
    })))
    monkeypatch.setattr(companion, "propose_course_intakes", AsyncMock(side_effect=error_type("Нет полной схемы")))
    payload = CourseDraftRequest(questionnaire=survey, product_ids=[24], include_intake_proposal=True,
        selection_token=sign_course_preview("selection", 1, 9, questionnaire=course_digest(sanitized), products=[24]))

    with pytest.raises(HTTPException, match="Нет полной схемы") as err:
        asyncio.run(course_draft(payload, SimpleNamespace(), SimpleNamespace(id=1), SimpleNamespace(commit=AsyncMock())))
    assert err.value.status_code == status


def test_course_review_trace_logs_full_bodies_only_for_debug_request(caplog):
    import json
    import logging

    from src.integrations.ai.client import ProfessorClient

    class StubClient(ProfessorClient):
        def __init__(self):
            output = '{"focus":"goal"}'
            raw = SimpleNamespace(
                status_code=200, text=json.dumps({"output_text": output, "provider_field": "full body"}),
                parse=lambda: output,
            )
            self.normal = AsyncMock(return_value=output)
            self.raw = AsyncMock(return_value=raw)

        def with_options(self, **kwargs):
            return SimpleNamespace(responses=SimpleNamespace(create=self.normal, with_raw_response=SimpleNamespace(create=self.raw)))

        @staticmethod
        def _extract_v2_text(response):
            return response

    async def run():
        client = StubClient()
        data = {"answers": {"goal": "Проверка"}, "catalog": [{"id": 7, "description": "Полное описание"}]}
        with caplog.at_level(logging.INFO, logger="openai.course_review.trace"):
            assert await client.review_course_questionnaire(data, {}) == {"focus": "goal"}
            assert not caplog.records
            assert await client.review_course_questionnaire(data, {}, trace_user_id=17) == {"focus": "goal"}
        request_log, response_log = [record.getMessage() for record in caplog.records]
        assert request_log.split(" | ")[1] == response_log.split(" | ")[1]
        request_body = request_log.split(" | body=\n", 1)[1]
        response_body = response_log.split(" | body=\n", 1)[1]
        sent = json.loads(request_body)
        assert '\n    "input": {\n        "answers": {\n' in request_body
        assert '\n    "provider_field": "full body"\n' in response_body
        assert sent["input"] == data
        assert {**sent, "input": json.dumps(data, ensure_ascii=False)} == client.raw.call_args.kwargs == client.normal.call_args.kwargs
        assert json.loads(response_body)["provider_field"] == "full body"

    asyncio.run(run())


def test_course_rationale_only_displays_an_excerpt_from_the_same_product(monkeypatch):
    grounded = "Помогает вести ежедневные записи о привычках."
    products = [
        catalog_product(23, "Paper journal", f"<style>p {{ color: red; }}</style><p>{grounded}</p>"),
        catalog_product(24, "Bottle", "<p>Бутылка для воды&nbsp;с крышкой.</p>"),
    ]
    model = SimpleNamespace(select_course_categories=AsyncMock(return_value={"category_ids": [0]}), review_course_questionnaire=AsyncMock(return_value={
        "focus": "goal",
        "catalog_plan": {"topics": ["habits"], "products": [
            {"product_id": 23, "topic": "habits"}, {"product_id": 24, "topic": "habits"},
        ]},
        "rationales": [{"product_id": 23, "excerpt": grounded}, {"product_id": 24, "excerpt": grounded}],
    }))
    monkeypatch.setattr(ai, "get_professor_client", lambda: model)
    monkeypatch.setattr(service, "require_mentor_ai_consent", AsyncMock())
    monkeypatch.setattr(service, "profile_for", AsyncMock(return_value=SimpleNamespace(id=9, enabled=True, data={"sex": "male"})))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(companion, "available_course_products", AsyncMock(return_value=products))

    async def run():
        result = await course_review(questionnaire(include_rationale=True), SimpleNamespace(), SimpleNamespace(id=1),
                                     SimpleNamespace(commit=AsyncMock()))
        inputs, schema = model.review_course_questionnaire.call_args.args
        assert [item["description"] for item in inputs["catalog"]] == [grounded, "Бутылка для воды с крышкой."]
        assert "rationales" in schema["required"]
        assert [item.id for item in result.products] == [23, 24]
        assert [item.rationale for item in result.products] == [grounded, None]

    asyncio.run(run())

def test_ranked_course_prefers_catalog_and_sorts_with_grounded_scores(monkeypatch):
    notes, habits, excluded = [SimpleNamespace(id=id_, name=name, description=None, archived=False,
        is_visible_in_app=True, discount_percent=0) for id_, name in ((3, "Notes"), (4, "Habits"), (5, "Outdoors"))]
    full_description = "<p>Product detail.</p>" * 1400 + "<p>Reusable notebook for daily habit notes.</p>"
    products = [
        catalog_product(23, "Journal", full_description, categories=[notes, habits], variants=[catalog_variant(123, 790)],
                        usage="Public use information", expiration="Store indoors"),
        catalog_product(24, "Bottle", "Insulated bottle.", categories=[habits], variants=[catalog_variant(124, 410)]),
        catalog_product(25, "Container", categories=[habits], variants=[catalog_variant(125, 500)]),
        catalog_product(26, "Trekking pole", categories=[excluded]),
    ]
    initial = {
        "focus": "goal", "catalog_plan": {"topics": ["habits"], "products": [
            {"product_id": product.id, "topic": "habits"} for product in products
        ]},
        "rationales": [
            {"product_id": 23, "excerpt": "Reusable notebook for daily habit notes.", "headline": "Habit notes",
             "description": "Supports keeping a daily record.", "score": 82, "source": "catalog"},
            {"product_id": 24, "excerpt": "Unsubstantiated product description.", "headline": "Unsupported",
             "description": "Would be suppressed.", "score": 100, "source": "catalog"},
        ],
    }
    followup = {
        "focus": "goal", "catalog_plan": {"topics": ["habits"], "products": [{"product_id": 25, "topic": "habits"}]},
        "rationales": [
            {"product_id": 25, "excerpt": "Divided layout for advance preparation.", "headline": "Advance preparation",
             "description": "Organize the next day in advance.", "score": 89, "source": "vector"},
        ],
    }
    model = SimpleNamespace(
        select_course_categories=AsyncMock(return_value={"category_ids": [3, 4, 999]}),
        review_course_questionnaire=AsyncMock(side_effect=[initial, followup]),
        lookup_course_product_evidence=AsyncMock(return_value={
            "evidence": [{"product_id": 25, "text": "Divided layout for advance preparation.", "source": "vector", "reference": "file-one"},
                         {"product_id": 25, "text": "Keeps contents separate for packing.", "source": "web", "reference": "https://example.org/source"}],
        }),
    )
    monkeypatch.setattr(ai, "get_professor_client", lambda: model)
    monkeypatch.setattr(service, "require_mentor_ai_consent", AsyncMock())
    monkeypatch.setattr(service, "profile_for", AsyncMock(return_value=SimpleNamespace(id=9, enabled=True, data={"sex": "male"})))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(companion, "available_course_products", AsyncMock(return_value=products))

    async def run():
        result = await course_review(questionnaire(include_ranking=True), SimpleNamespace(), SimpleNamespace(id=1),
                                     SimpleNamespace(commit=AsyncMock()))
        assert result.suggested_product_id == 25
        assert [row.id for row in result.products] == [25, 23, 24]
        assert result.catalog_plan.product_ids == [25, 23, 24]
        assert [row.usefulness_score for row in result.products] == [89, 82, 0]
        assert result.products[0].model_dump(mode="json")["price_from"] == "500.00"
        assert result.products[0].rationale_headline == "Advance preparation"
        assert result.products[2].rationale is None
        routing = model.select_course_categories.call_args.args[0]
        assert [item["id"] for item in routing["categories"]] == [3, 4, 5]
        cards = model.review_course_questionnaire.call_args_list[0].args[0]["catalog"]
        assert [card["id"] for card in cards] == [23, 24, 25]
        assert len(cards[0]["description"]) > 12000
        assert cards[0]["description"].endswith("Reusable notebook for daily habit notes.")
        assert (cards[0]["usage"], cards[0]["expiration"]) == ("Public use information", "Store indoors")
        outbound = model.lookup_course_product_evidence.call_args.args[0]
        assert [item["id"] for item in outbound] == [24, 25]
        assert not {"goal", "medical", "profile"}.intersection(key for item in outbound for key in item)
        assert model.review_course_questionnaire.call_args.args[0]["supplemental_sources"][0]["source"] == "vector"

    asyncio.run(run())


def test_course_ranking_retries_a_paraphrased_catalog_quote_before_external_search():
    from src.app.services.ai.companion.course_ranking import rank_course_products
    from src.app.services.ai.companion.schemas import CourseRankedSelection

    first = {
        "focus": "goal", "catalog_plan": {"topics": ["habits"], "products": [{"product_id": 23, "topic": "habits"}]},
        "rationales": [{"product_id": 23, "excerpt": "Useful for following your habits.", "headline": "Habit log",
                        "description": "For keeping a routine.", "score": 90, "source": "catalog"}],
    }
    corrected_text = "Includes a reusable daily log for habits."
    corrected = {**first, "rationales": [{**first["rationales"][0], "excerpt": corrected_text}]}
    model = SimpleNamespace(review_course_questionnaire=AsyncMock(return_value=corrected),
                            lookup_course_product_evidence=AsyncMock())

    async def run():
        ranked, sources = await rank_course_products(model, CourseRankedSelection.model_validate(first),
                                                     {"catalog": [{"id": 23, "description": corrected_text}]}, trace={})
        assert ranked[23].score == 90
        assert not sources
        assert model.review_course_questionnaire.call_args.args[0]["require_verbatim_evidence"] is True
        model.lookup_course_product_evidence.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(("returned", "error"), [([23, 24], None), ([25], 422), ([], 422), ([23, 24, 25, 26], 422)])
def test_auto_draft_uses_only_scored_products_from_signed_selection(monkeypatch, returned, error):
    from src.app.services.ai.companion.course_preview import course_digest, read_course_preview, sign_course_preview

    survey = questionnaire(medical={}, answers={"goal": "Track habits", "restrictions": "no", "topics": ["habits"]})
    sanitized = {"answers": survey.answers.model_dump(mode="json"), "language": "ru", "medical": {}, "profile": {"sex": "male"}}
    profile = SimpleNamespace(id=9, version=2)
    monkeypatch.setattr(companion, "course_questionnaire", AsyncMock(return_value=(profile, sanitized)))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())
    description = "<p>Track habits.</p>" + "<p>Information about the product.</p>" * 60 + "<p>Record format: weekly checklist.</p>"
    products = [catalog_product(id_, f"Product {id_}", description, variants=[catalog_variant(id_ + 100, 500)])
                for id_ in (23, 24)]
    available = AsyncMock(return_value=products)
    monkeypatch.setattr(companion, "available_course_products", available)
    verified = "Релевантно цели благодаря ежедневному учёту привычки."
    explanation = "Подходит для ежедневного отслеживания привычки в дневнике."
    model = SimpleNamespace(draft_mentor_course=AsyncMock(return_value={
        "focus": "goal", "catalog_plan": {"topics": ["habits"], "products": [
            {"product_id": item, "topic": "habits"} for item in returned
        ]},
        "tracking_plan": {"first_checkin": "record_baseline", "weekly_review": "review_routine"},
        "choice_explanations": [{"product_id": item, "explanation": explanation,
                                 "evidence": verified if item == 23 else "Track habits."} for item in returned],
    }))
    monkeypatch.setattr(ai, "get_professor_client", lambda: model)
    token = sign_course_preview("selection", 1, 9, questionnaire=course_digest(sanitized), products=[23, 24, 25],
                                automatic_scores={"23": 86, "24": 72}, automatic_rationales={"23": course_digest(verified)})
    payload = CourseDraftRequest(questionnaire=survey, selection_token=token, product_ids=[], auto_select=True,
        candidate_context=[{"product_id": 23, "rationale": verified}, {"product_id": 24, "rationale": "Подменённое объяснение"}])

    async def run():
        request, user, db = SimpleNamespace(), SimpleNamespace(id=1), SimpleNamespace(commit=AsyncMock())
        if error:
            with pytest.raises(HTTPException) as exc:
                await course_draft(payload, request, user, db)
            assert exc.value.status_code == error
        else:
            result = await course_draft(payload, request, user, db)
            assert result.catalog_plan.product_ids == returned
            assert [choice.product_id for choice in result.choice_explanations] == returned
            assert all(choice.explanation == explanation for choice in result.choice_explanations)
            claims = read_course_preview(result.preview_token, "course", 1, 9)
            assert claims["version"] == 2 and claims["plan"]
        assert available.call_args.kwargs["ids"] == [23, 24]
        sent = model.draft_mentor_course.call_args.args[0]
        assert "selected_products" not in sent
        assert [item["goal_relevance"] for item in sent["candidate_products"]] == [86, 72]
        assert sent["candidate_products"][0]["description"].endswith("Record format: weekly checklist.")
        assert [variant["id"] for variant in sent["candidate_products"][0]["variants"]] == [123]
        assert [item["ranked_rationale"] for item in sent["candidate_products"]] == [verified, None]

    asyncio.run(run())
