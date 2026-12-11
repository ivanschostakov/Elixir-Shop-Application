import asyncio
import logging
import re
from collections import Counter
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Annotated

from openai import APIError
from pydantic import Field, ValidationError, WithJsonSchema

from .course_trace import log_course_draft, trace_openai_call
from .domain import UNITS, schedule_events
from .schemas import (
    MAX_COURSE_PRODUCTS, AdministrationRoute, CourseIntakeProposal, CourseIntakeReference,
    CourseItem, PlanData, Stage, StrictModel, Unit,
)

logger = logging.getLogger(__name__)
REVIEWED_PROTOCOL_KIND = "clinician_reviewed_course_protocol"
INGREDIENT_CONTEXT = re.compile(r"действующ\w* веществ\w*|активн\w* веществ\w*|семейство|состав|исследован\w*|"
                                r"active ingredient|active substance|composition|study", re.IGNORECASE)
CLOCK_TIME = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
EXCERPT_UNITS = {**UNITS, "таблетка": "tablet", "таблетке": "tablet", "таблетку": "tablet",
                 "капсуле": "capsule", "капсулу": "capsule", "μg": "mcg"}
EXCERPT_AMOUNT = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(" + "|".join(EXCERPT_UNITS) + r")(?!\w)", re.I)
DRAFT_TITLE = {"ru": "Расписание курса", "en": "Course schedule", "kz": "Курс кестесі"}
CATALOG_SOURCE = {"ru": "Карточка товара", "en": "Product listing", "kz": "Тауар карточкасы"}
WEB_SOURCE = {"ru": "Инструкция из открытого источника", "en": "Public prescribing information", "kz": "Ашық дереккөздегі нұсқаулық"}
MAX_INTAKE_AMOUNT = 1_000_000


class CourseIntakeUnavailable(ValueError):
    pass


class CourseIntakeProviderUnavailable(RuntimeError):
    pass


class ProtocolStage(StrictModel):
    start_day: int = Field(ge=0, le=730)
    end_day: int = Field(ge=0, le=730)
    # Pydantic's default Decimal input schema includes a string pattern with
    # lookarounds, which the structured-output API rejects.
    amount: Annotated[Decimal, WithJsonSchema({
        "type": "number", "exclusiveMinimum": 0, "maximum": MAX_INTAKE_AMOUNT,
    }, mode="validation")] = Field(gt=0, le=MAX_INTAKE_AMOUNT)
    unit: Unit
    interval_days: int = Field(ge=1, le=365)
    times: list[time] = Field(min_length=1, max_length=8)
    route: AdministrationRoute


class ProtocolItem(StrictModel):
    product_sku: str = Field(min_length=1, max_length=200)
    variant_sku: str = Field(min_length=1, max_length=200)
    stages: list[ProtocolStage] = Field(min_length=1, max_length=24)


class ReviewedProtocol(StrictModel):
    title: str = Field(min_length=1, max_length=200)
    source_url: str = Field(pattern=r"^https://[^\s]+$", max_length=1000)
    eligibility: str = Field(min_length=1, max_length=2500)
    items: list[ProtocolItem] = Field(min_length=1, max_length=MAX_COURSE_PRODUCTS)


class ExtractedStage(ProtocolStage):
    suggested_times: bool


class ExtractedIntake(StrictModel):
    product_id: int = Field(gt=0)
    variant_id: int = Field(gt=0)
    excerpt: str = Field(min_length=16, max_length=500)
    stages: list[ExtractedStage] = Field(min_length=1, max_length=24)


class LocalIntake(ExtractedIntake):
    source_id: int = Field(gt=0)


class WebIntake(ExtractedIntake):
    source_url: str = Field(pattern=r"^https://[^\s]+$", max_length=1000)


class LocalIntakes(StrictModel):
    items: list[LocalIntake] = Field(max_length=MAX_COURSE_PRODUCTS)


class WebIntakes(StrictModel):
    items: list[WebIntake] = Field(max_length=1)


def log_lookup_error(step, product_ids, error):
    logger.warning("Course intake %s unavailable | products=%s | error=%s | status=%s | code=%s",
                   step, list(product_ids), type(error).__name__, getattr(error, "status_code", None),
                   getattr(error, "code", None))


async def search_product(client, card):
    from src.integrations.ai.client import PREMIUM_VECTOR_STORE_ID

    description = card.get("description") or ""
    positions = [match.start() for match in INGREDIENT_CONTEXT.finditer(description)]
    passages = [description[position:position + 150] for position in dict.fromkeys(positions[:2] + positions[-2:])]
    try:
        result = await trace_openai_call(
            "intake_documents", client.with_options(max_retries=0, timeout=8).vector_stores, "search",
            vector_store_id=PREMIUM_VECTOR_STORE_ID, query=" ".join([card["name"], *passages]), max_num_results=5,
        )
    except (APIError, TimeoutError) as error:
        log_lookup_error("source lookup", [card["id"]], error)
        return None
    return result.data


def calendar_item(card, variant_id, stages, start: date) -> CourseItem:
    return CourseItem(name=card["name"], variant_id=variant_id, stages=[
        Stage(start_date=start + timedelta(days=stage.start_day), end_date=start + timedelta(days=stage.end_day),
              amount=stage.amount, unit=stage.unit, interval_days=stage.interval_days, times=stage.times, route=stage.route)
        for stage in stages
    ])


def reviewed_intakes(card, variants, results, start, timezone):
    matches = []
    for result in results:
        if (result.attributes or {}).get("kind") != REVIEWED_PROTOCOL_KIND:
            continue
        for part in result.content:
            try:
                protocol = ReviewedProtocol.model_validate_json(part.text)
            except (ValueError, TypeError):
                continue
            items = [item for item in protocol.items if item.product_sku == card["sku"]]
            if len(items) != 1:
                continue
            item = items[0]
            available = [variant for variant in variants if variant["sku"] == item.variant_sku]
            if len(available) != 1:
                continue
            try:
                course_item = calendar_item(card, available[0]["id"], item.stages, start)
                schedule_events(PlanData(name=protocol.title, timezone=timezone, items=[course_item]))
            except ValueError:
                continue
            if all(course_item != existing for existing, _ in matches):
                matches.append((course_item, CourseIntakeReference(
                    product_name=card["name"], source_title=protocol.title, source_url=protocol.source_url,
                )))
    return matches


def product_sources(card, results, language):
    sources = []
    for key in ("usage", "description"):
        if catalog_text := card.get(key):
            sources.append({"title": CATALOG_SOURCE[language], "text": catalog_text[:6000]})
    for result in results:
        for part in result.content:
            if part.text and part.text.strip():
                sources.append({"title": (result.filename or "")[:500], "text": part.text[:5000]})
    return {index: source for index, source in enumerate(sources, 1)}


def supports_stages(stages, excerpt):
    amounts = {(Decimal(amount.replace(",", ".")), EXCERPT_UNITS[unit.casefold()])
               for amount, unit in EXCERPT_AMOUNT.findall(excerpt)}
    source_times = {time(int(hour), int(minute)) for hour, minute in CLOCK_TIME.findall(excerpt)}
    fixed_times = {slot for stage in stages if not stage.suggested_times for slot in stage.times}
    return fixed_times == source_times and all((stage.amount, stage.unit) in amounts for stage in stages)


def make_intake(product, row, start, timezone, *, title, source_url=None):
    if row.product_id != product["id"] or not any(v["id"] == row.variant_id for v in product["variants"]):
        return None
    excerpt = " ".join(row.excerpt.split())
    if len(excerpt) < 16 or not supports_stages(row.stages, excerpt):
        return None
    try:
        item = calendar_item(product, row.variant_id, row.stages, start)
        schedule_events(PlanData(name=product["name"], timezone=timezone, items=[item]))
    except ValueError:
        return None
    return item, CourseIntakeReference(
        product_name=product["name"], source_title=title, source_url=source_url, excerpt=excerpt,
        suggested_times=any(stage.suggested_times for stage in row.stages),
    )


async def web_intake(client, product, start, timezone, language):
    try:
        result = WebIntakes.model_validate(await client.extract_course_intakes(
            {"products": [product]}, WebIntakes.model_json_schema(), web=True,
        ))
    except (APIError, TimeoutError, ValidationError) as error:
        log_lookup_error("web lookup", [product["id"]], error)
        return None, True
    if not result.items:
        return None, False
    row = result.items[0]
    return make_intake(product, row, start, timezone, title=WEB_SOURCE[language], source_url=row.source_url), False


async def propose_course_intakes(client, selected_cards, start, timezone, language="ru") -> CourseIntakeProposal:
    retrieved = await asyncio.gather(*(search_product(client, card) for card in selected_cards))
    intakes = {}
    pending = {}
    lookup_failures = set()
    for card, results in zip(selected_cards, retrieved, strict=True):
        product_id = card["id"]
        if results is None:
            lookup_failures.add(product_id)
            results = []
        variants = [{key: variant.get(key) for key in ("id", "sku", "name")}
                    for variant in card["variants"] if variant["available"]]
        reviewed = reviewed_intakes(card, variants, results, start, timezone)
        if len(reviewed) == 1:
            intakes[product_id] = reviewed[0]
            continue
        if variants:
            pending[product_id] = {
                "id": product_id, "name": card["name"], "sku": card["sku"], "variants": variants,
                "description": (card.get("description") or "")[:6000],
                "sources": {} if reviewed else product_sources(card, results, language),
            }

    local_products = {key: product for key, product in pending.items() if product["sources"]}
    extracted = LocalIntakes(items=[])
    if local_products:
        try:
            extracted = LocalIntakes.model_validate(await client.extract_course_intakes(
                {"products": list(local_products.values())}, LocalIntakes.model_json_schema(),
            ))
        except (APIError, TimeoutError, ValidationError) as error:
            log_lookup_error("extraction", local_products, error)
            lookup_failures.update(local_products)

    counts = Counter(row.product_id for row in extracted.items)
    for row in extracted.items:
        product = local_products.get(row.product_id)
        if product is None or counts[row.product_id] != 1:
            continue
        source = product["sources"].get(row.source_id)
        excerpt = " ".join(row.excerpt.split())
        if source is None or excerpt not in " ".join(source["text"].split()):
            continue
        if intake := make_intake(product, row, start, timezone, title=source["title"] or None):
            intakes[row.product_id] = intake

    web_products = {key: {field: value for field, value in product.items() if field != "sources"}
                    for key, product in pending.items() if key not in intakes}
    web_results = await asyncio.gather(*(web_intake(client, product, start, timezone, language)
                                         for product in web_products.values()))
    for key, (result, failed) in zip(web_products, web_results, strict=True):
        if result is not None:
            intakes[key] = result
        if failed:
            lookup_failures.add(key)
    log_course_draft("intake_validation", "result", {
        "selected_product_ids": [card["id"] for card in selected_cards],
        "drafted_product_ids": list(intakes),
        "unavailable_lookup_product_ids": sorted(lookup_failures.difference(intakes)),
    })
    if lookup_failures.difference(intakes):
        raise CourseIntakeProviderUnavailable("Поиск данных для расписания временно недоступен. Попробуйте ещё раз.")
    if missing := [card["name"] for card in selected_cards if card["id"] not in intakes]:
        raise CourseIntakeUnavailable("Не удалось собрать полный черновик. Недостаточно данных по позициям: " + ", ".join(missing))

    ordered = [intakes[card["id"]] for card in selected_cards]
    plan = PlanData(name=DRAFT_TITLE[language], timezone=timezone, source="ai_recommended_plan",
                    items=[item for item, _ in ordered])
    try:
        schedule_events(plan)
    except ValueError as error:
        raise CourseIntakeUnavailable(str(error)) from error
    return CourseIntakeProposal(plan=plan, references=[reference for _, reference in ordered])
