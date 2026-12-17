import logging
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from openai import APIError
from pydantic import Field, WithJsonSchema, create_model

from .schemas import AdministrationRoute, CourseIntakeProposal, CourseIntakeReference, CourseItem, PlanData, Stage, StrictModel, Unit


logger = logging.getLogger(__name__)
DRAFT_TITLE = {"ru": "Расписание курса", "en": "Course schedule", "kz": "Курс кестесі"}
DRAFT_SOURCE = {"ru": "Предварительный вариант ИИ", "en": "Preliminary AI proposal", "kz": "ЖИ-дің алдын ала ұсынысы"}
MAX_INTAKE_AMOUNT = 1_000_000


class CourseIntakeProviderUnavailable(RuntimeError):
    pass


class GeneratedStage(StrictModel):
    start_day: int = Field(ge=0, le=730)
    end_day: int = Field(ge=0, le=730)
    # A numeric schema avoids Pydantic's Decimal string pattern with lookarounds.
    amount: Annotated[Decimal, WithJsonSchema({
        "type": "number", "exclusiveMinimum": 0, "maximum": MAX_INTAKE_AMOUNT,
    }, mode="validation")] = Field(gt=0, le=MAX_INTAKE_AMOUNT)
    unit: Unit
    interval_days: int = Field(ge=1, le=365)
    times: list[time] = Field(min_length=1, max_length=8)
    route: AdministrationRoute | None


class GeneratedIntake(StrictModel):
    stages: list[GeneratedStage] = Field(min_length=1, max_length=24)
    note: str = Field(min_length=16, max_length=500)


def calendar_item(card, variant_id, stages, start: date) -> CourseItem:
    return CourseItem(
        name=card["name"], variant_id=variant_id,
        stages=[
            Stage(
                start_date=start + timedelta(days=stage.start_day),
                end_date=start + timedelta(days=stage.end_day),
                amount=stage.amount, unit=stage.unit, interval_days=stage.interval_days,
                times=stage.times, route=stage.route,
            )
            for stage in stages
        ],
    )


async def propose_course_intakes(client, selected_cards, start, timezone, language="ru") -> CourseIntakeProposal:
    products = {}
    response_fields = {}
    for card in selected_cards:
        key = f"product_{card['id']}"
        variants = [
            {field: variant.get(field) for field in ("id", "sku", "name")}
            for variant in card["variants"] if variant["available"]
        ]
        if not variants:
            raise CourseIntakeProviderUnavailable("Наличие товара изменилось. Получите новую подборку.")
        variant_ids = tuple(variant["id"] for variant in variants)
        response_fields[key] = (create_model(
            f"CourseIntakeFor{card['id']}", __base__=GeneratedIntake,
            variant_id=(Literal[variant_ids], ...),
        ), ...)
        products[key] = {
            "id": card["id"], "sku": card["sku"], "name": card["name"], "variants": variants,
            "description": (card.get("description") or "")[:6000],
            "usage": (card.get("usage") or "")[:6000],
        }

    response_model = create_model("GeneratedCourseIntakes", __base__=StrictModel, **response_fields)
    try:
        response = response_model.model_validate(await client.generate_course_intakes(
            {"products": products, "language": language}, response_model.model_json_schema(),
        ))
        rows = [getattr(response, f"product_{card['id']}") for card in selected_cards]
        plan = PlanData(
            name=DRAFT_TITLE[language], timezone=timezone, source="ai_recommended_plan",
            items=[calendar_item(card, row.variant_id, row.stages, start)
                   for card, row in zip(selected_cards, rows, strict=True)],
        )
        references = [
            CourseIntakeReference(
                product_name=card["name"], source_title=DRAFT_SOURCE[language],
                excerpt=row.note, suggested_times=True,
            )
            for card, row in zip(selected_cards, rows, strict=True)
        ]
    except (APIError, TimeoutError, ValueError) as error:
        logger.warning("Course schedule generation failed | products=%s | error=%s | status=%s | code=%s",
                       list(products), type(error).__name__, getattr(error, "status_code", None),
                       getattr(error, "code", None))
        raise CourseIntakeProviderUnavailable("Не удалось подготовить расписание. Попробуйте ещё раз.") from error
    return CourseIntakeProposal(plan=plan, references=references)
