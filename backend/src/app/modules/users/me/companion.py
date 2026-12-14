from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import ValidationError, Field
from time import time as unix_time
from typing import Annotated, Literal
from sqlalchemy.ext.asyncio import AsyncSession

import config
from src.app.modules.auth.dependencies import get_current_user, trace_current_user_ai
from src.app.modules.users.me.ai_maintenance import maintenance_chat, require_ai_expert_online
from src.app.services.ai.companion import service
from src.app.services.ai.companion.course_catalog import (
    available_course_products, course_category_index, course_product_cards, course_product_links, saved_course_products,
)
from src.app.services.ai.companion.course_intake import (
    CourseIntakeProviderUnavailable, CourseIntakeUnavailable, propose_course_intakes,
)
from src.app.services.ai.companion.course_ranking import rank_course_products
from src.app.services.ai.companion.course_preview import course_digest, course_plan_digest, read_course_preview, sign_course_preview
from src.app.services.ai.companion.course_trace import log_course_draft, trace_course_draft, trace_enabled
from src.app.services.ai.companion.schemas import (
    Action, CourseAutoDraftContent, CourseAutoDraftPresentation, CourseCategorySelection, CourseDraft, CourseDraftChoice, CourseDraftContent,
    CourseDraftPresentation, CourseDraftRequest, CourseGoalSummary, CourseProductRead, CourseProgram, CourseRankedSelection,
    CourseReview, CourseReviewRequest, CourseSelection, CourseSelectionWithRationale, EntryData, Settings, StrictModel,
)
from src.app.services.ai.companion.food_suggestions import FoodSuggestionRead, MealSuggestionContext
from src.app.services.ai.companion.mentor_context import MentorContextRequest, read_mentor_context
from src.app.services.ai.companion.workout_drafts import WorkoutDraftRead, WorkoutDraftRequest
from src.app.services.ai.companion.mentor import FavoriteMealsRead, MentorDashboard, ProgressSummary, dashboard
from src.app.services.ai.companion.photos import ProgressPhotosRead, serialize_entries
from src.app.services.ai.companion.timezones import normalize_timezone, timezone_info
from src.app.services.ai.security import ensure_app_ai_access
from src.app.services.ai.data_consent import require_ai_data_consent
from src.app.services.app_integrity.service import verify_app_integrity_request
from src.database import get_db
from src.database.models import User
from .schemas.ai_chat import AIChatResponse

companion_router = APIRouter(prefix="/ai-chat/companion", tags=["ai_companion"], dependencies=[Depends(trace_current_user_ai)])


def device_timezone(request):
    value = request.headers.get("x-device-timezone")
    if value is None:
        return None  # Backward-compatible with already-installed clients.
    try:
        if len(value) > 100:
            raise ValueError("Invalid device timezone")
        return normalize_timezone(value)
    except ValueError as error:
        raise HTTPException(422, "Не удалось определить часовой пояс устройства") from error


async def native_access(request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    if not config.AI_COMPANION_ENABLED and request.method != "DELETE":
        raise HTTPException(404, "Сопровождение пока недоступно")
    platform = (request.headers.get("x-app-integrity-platform") or "").lower()
    if platform not in {"ios", "android"}:
        raise HTTPException(403, "Сопровождение доступно только в мобильном приложении")
    await verify_app_integrity_request(request, action="ai-companion", db=db, current_user=user)
    await ensure_app_ai_access(db, request=request, user=user)
    if request.method != "DELETE" and (zone := device_timezone(request)) is not None:
        await service.sync_device_timezone(db, user.id, zone)
        await db.commit()
    return user


@companion_router.get("/availability")
async def availability(request: Request, user: User = Depends(get_current_user)):
    return {"available": config.AI_COMPANION_ENABLED, "consent_version": config.AI_COMPANION_CONSENT_VERSION}


@companion_router.post("/context")
async def mentor_context(payload: MentorContextRequest, response: Response, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    await require_ai_data_consent(db, user.id)
    response.headers["Cache-Control"] = "no-store"
    return await read_mentor_context(db, user.id, payload)


@companion_router.get("")
async def state(request: Request, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    await service.ensure_default_profile(db, user.id, device_timezone(request))
    await db.commit()
    return await service.get_state(db, user.id)


@companion_router.post("/timezone")
async def sync_timezone(user: User = Depends(native_access)):
    # native_access updates an existing profile only. Do not enable a feature,
    # create health records or grant consent just because the app was opened.
    return {"ok": True}


@companion_router.get("/health-notes")
async def get_health_notes(response: Response, source: Literal["course", "profile"] = "profile",
                           user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return await service.read_health_notes(db, user.id, source)


class MentorConsentRequest(StrictModel):
    version: str = Field(min_length=1, max_length=80)
    adult_confirmed: bool


@companion_router.get("/mentor-consent")
async def mentor_consent_status(user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    return await service.mentor_ai_consent_status(db, user.id)


@companion_router.post("/mentor-consent")
async def grant_mentor_consent(payload: MentorConsentRequest, request: Request, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    await service.grant_mentor_ai_consent(db, user.id, payload.version, payload.adult_confirmed, device_timezone(request))
    await db.commit()
    return {"version": service.MENTOR_AI_CONSENT_VERSION, "granted": True, "state": await service.get_state(db, user.id)}


@companion_router.post("/actions")
async def action(payload: Action, request: Request, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    if payload.kind.startswith("dialogue_") and not config.AI_COMPANION_DIALOGUE_ENABLED:
        raise HTTPException(404, "Обновление диалога пока недоступно")
    try:
        if payload.settings is not None and (zone := device_timezone(request)) is not None:
            payload.settings.timezone = zone  # A stale open form cannot undo travel.
        result = await service.apply_action(db, user.id, payload, allow_commerce=True)
        await db.commit()
    except (ValidationError, ValueError) as error:
        await db.rollback()
        raise HTTPException(422, str(error)) from error
    except Exception:
        await db.rollback()
        raise
    return {**result, "state": await service.get_state(db, user.id)}


async def bounds(db, user_id, from_date, to_date):
    if not 0 < (to_date - from_date).days <= 90:
        raise HTTPException(422, "Период должен составлять 1–90 дней")
    profile = await service.profile_for(db, user_id)
    if profile is None:
        raise HTTPException(404, "Сопровождение не включено")
    zone = timezone_info(Settings.model_validate(profile.settings).timezone)
    return tuple(datetime.combine(d, time.min, zone).astimezone(timezone.utc) for d in (from_date, to_date))


@companion_router.get("/entries")
async def entries(from_date: date, to_date: date, kind: str | None = None, course_checkins: bool = False, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    if kind is not None and kind not in {"meal", "weight", "wellbeing", "workout", "measurement", "progress_photo", "water"}:
        raise HTTPException(422, "Неизвестный тип записи")
    start, end = await bounds(db, user.id, from_date, to_date)
    if course_checkins:
        await service.require_consent(db, user.id)
    return {"entries": await serialize_entries(db, user.id, await service.entries_for(db, user.id, start, end, kind, course_checkins=course_checkins))}


@companion_router.get("/progress-photos", response_model=ProgressPhotosRead)
async def progress_photos(from_date: date, to_date: date, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    await service.require_consent(db, user.id)
    start, end = await bounds(db, user.id, from_date, to_date)
    rows = await service.entries_for(db, user.id, start, end, "progress_photo", limit=201)
    return {"entries": await serialize_entries(db, user.id, rows[:200]), "limit": 200, "may_have_more": len(rows) > 200}


@companion_router.get("/favorite-meals", response_model=FavoriteMealsRead)
async def favorite_meals(user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    return await service.favorite_meals_for(db, user.id)


@companion_router.get("/summary", response_model=ProgressSummary)
async def summary(from_date: date, to_date: date, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    start, end = await bounds(db, user.id, from_date, to_date)
    return await service.summary_for(db, user.id, start, end)


@companion_router.get("/mentor", response_model=MentorDashboard | None)
async def mentor(user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    return await dashboard(db, user.id)


@companion_router.get("/events")
async def events(from_date: date, to_date: date, user: User = Depends(native_access), db: AsyncSession = Depends(get_db),
                 offset: Annotated[int, Query(ge=0)] = 0):
    from sqlalchemy import select
    from src.database.models.ai.companion import AICompanionEvent
    start, end = await bounds(db, user.id, from_date, to_date)
    limit = 200
    stmt = select(AICompanionEvent).where(
        AICompanionEvent.user_id == user.id, AICompanionEvent.scheduled_at >= start,
        AICompanionEvent.scheduled_at < end, AICompanionEvent.status != "cancelled",
    ).order_by(AICompanionEvent.scheduled_at, AICompanionEvent.id).offset(offset).limit(limit + 1)
    rows = (await db.scalars(stmt)).all()
    return {"events": [service.dump(row) for row in rows[:limit]], "limit": limit,
            "next_offset": offset + limit if len(rows) > limit else None}


@companion_router.get("/nutrition")
async def nutrition(user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    return await service.nutrition_suggestion(db, user.id)


class CourseGoalRequest(StrictModel):
    goal: str = Field(min_length=1, max_length=500)
    language: Literal["ru", "en", "kz"] = "ru"


@companion_router.post("/course-goal", response_model=CourseGoalSummary, dependencies=[Depends(require_ai_expert_online)])
async def course_goal(payload: CourseGoalRequest, request: Request, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    from openai import APIError
    from src.app.services.rate_limit import enforce_rate_limit
    from src.integrations.ai import get_professor_client

    await require_ai_data_consent(db, user.id)
    await service.require_consent(db, user.id)
    profile = await service.profile_for(db, user.id)
    if not profile or not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    goal = payload.goal.strip()
    if not goal:
        raise HTTPException(422, "Расскажите о своей цели")
    await enforce_rate_limit(request, scope="mentor_course_goal", limit=5, window_seconds=60, key=str(user.id))
    await db.commit()
    try:
        result = await get_professor_client().summarize_course_goal(goal, payload.language, CourseGoalSummary.model_json_schema())
        return CourseGoalSummary.model_validate(result)
    except (APIError, TimeoutError, ValidationError, ValueError) as error:
        raise HTTPException(503, "Наставник пока не смог сформулировать цель. Попробуйте ещё раз.") from error


async def course_questionnaire(db, user, payload):
    await service.require_mentor_ai_consent(db, user.id)
    profile = await service.profile_for(db, user.id)
    if not profile or not profile.enabled or profile.id != payload.profile_id:
        raise HTTPException(409, "Откройте анкету заново")
    details = payload.details.model_dump(mode="json", exclude_none=True) if payload.details else {}
    for field in ("sex", "age", "height_cm", "activity"):
        if profile.data.get(field) is not None:
            details[field] = profile.data[field]
    sex = details.get("sex") or payload.sex
    answers = payload.answers.model_dump(mode="json")
    if sex != "female":
        answers["pregnancy"] = answers["breastfeeding"] = "skip"
    elif "skip" in (answers["pregnancy"], answers["breastfeeding"]):
        raise HTTPException(422, "Ответьте на все вопросы о здоровье")
    medical = {key: value for key, value in payload.medical.model_dump().items() if value}
    if answers["restrictions"] != "yes":
        medical.pop("doctor_restrictions", None)
    return profile, {"answers": answers, "medical": medical, "profile": details, "language": payload.language}


@companion_router.post("/course-review", response_model=CourseReview, dependencies=[Depends(require_ai_expert_online)])
async def course_review(payload: CourseReviewRequest, request: Request, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    from openai import APIError
    from src.app.services.rate_limit import enforce_rate_limit
    from src.integrations.ai import get_professor_client

    profile, questionnaire = await course_questionnaire(db, user, payload)
    profile_id, user_id = profile.id, user.id
    await enforce_rate_limit(request, scope="mentor_course_review", limit=5, window_seconds=60, key=str(user.id))
    products = await available_course_products(db, include_details=True)
    categories, members = course_category_index(products)
    catalog = {row.id: row for row in products}
    feedback = payload.feedback.strip()
    previous = [catalog[item] for item in payload.previous_product_ids if item in catalog]
    if payload.include_ranking:
        result_schema = CourseRankedSelection
    else:
        result_schema = CourseSelectionWithRationale if payload.include_rationale else CourseSelection
    await db.commit()
    trace = ({"trace_user_id": user_id} if user_id == config.AI_COURSE_REVIEW_TRACE_USER_ID
             and unix_time() < config.AI_COURSE_REVIEW_TRACE_UNTIL else {})
    client = get_professor_client()
    try:
        matched = set()
        if categories:
            routing = CourseCategorySelection.model_validate(await client.select_course_categories({
                "goal": questionnaire["answers"]["goal"], "feedback": feedback, "categories": categories,
                "previous_products": [{"id": row.id, "name": row.name,
                                       "category_ids": [key for key, ids in members.items() if row.id in ids]} for row in previous],
            }, CourseCategorySelection.model_json_schema()))
            matched = {product_id for key in routing.category_ids for product_id in members.get(key, ())}
        catalog = {product_id: row for product_id, row in catalog.items() if product_id in matched}
        cards = await course_product_cards(db, list(catalog.values()))
        await db.commit()
        data = {**questionnaire, "catalog": list(cards.values()), "feedback": feedback,
                "previous_product_ids": [row.id for row in previous if row.id in catalog]}
        result = result_schema.model_validate(await client.review_course_questionnaire(data, result_schema.model_json_schema(), **trace))
    except (APIError, TimeoutError, ValidationError, ValueError):
        raise HTTPException(503, "ИИ пока не смог обработать анкету") from None
    result.catalog_plan.keep_products(set(catalog))
    ids = result.catalog_plan.product_ids
    rows = {}
    suggested_product_id = None
    automatic_scores = {}
    automatic_rationales = {}
    if isinstance(result, CourseRankedSelection):
        ranked, sources = await rank_course_products(client, result, data, trace=trace)
        scores = {product_id: ranked[product_id].score if product_id in ranked else 0 for product_id in ids}
        ids.sort(key=scores.__getitem__, reverse=True)
        order = {product_id: i for i, product_id in enumerate(ids)}
        result.catalog_plan.products.sort(key=lambda product: order[product.product_id])
        automatic_scores = {str(product_id): scores[product_id] for product_id in ids if scores[product_id] > 0}
        suggested_product_id = next((product_id for product_id in ids if str(product_id) in automatic_scores), None)
        for product_id in ids:
            assessment = ranked.get(product_id)
            source = sources.get(product_id)
            rows[product_id] = {
                "rationale": (assessment.description or assessment.excerpt) if assessment else None,
                "rationale_headline": assessment.headline if assessment else None,
                "usefulness_score": scores[product_id],
                "price_from": cards[product_id]["price_from"],
                "source_url": source.reference if source and assessment and assessment.source == "web" else None,
            }
            if assessment and rows[product_id]["rationale"]:
                automatic_rationales[str(product_id)] = course_digest(rows[product_id]["rationale"].strip())
    elif isinstance(result, CourseSelectionWithRationale):
        for item in result.rationales:
            excerpt = " ".join((item.excerpt or "").split())
            if item.product_id in ids and len(excerpt) >= 16 and excerpt in cards[item.product_id]["description"]:
                rows.setdefault(item.product_id, {"rationale": excerpt})
    selected = [catalog[item] for item in ids]
    return CourseReview(
        focus=result.focus, catalog_plan=result.catalog_plan,
        products=[CourseProductRead(id=row.id, name=row.name, image_url=row.image_url, **rows.get(row.id, {})) for row in selected],
        selection_token=sign_course_preview(
            "selection", user_id, profile_id, questionnaire=course_digest(questionnaire), products=ids,
            **({"automatic_scores": automatic_scores, "automatic_rationales": automatic_rationales} if payload.include_ranking else {}),
        ),
        suggested_product_id=suggested_product_id,
    )


@companion_router.post("/course-draft", response_model=CourseDraft, dependencies=[Depends(require_ai_expert_online)])
async def course_draft(payload: CourseDraftRequest, request: Request, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    if not trace_enabled(user.id):
        return await build_course_draft(payload, request, user, db)

    with trace_course_draft(user.id):
        log_course_draft("http", "request", await request.json())
        try:
            draft = await build_course_draft(payload, request, user, db)
        except HTTPException as error:
            log_course_draft("http", "response", {"detail": error.detail}, status=error.status_code)
            raise
        except Exception as error:
            log_course_draft("http", "response", {"error": type(error).__name__}, status=500)
            raise
        log_course_draft("http", "response", draft.model_dump(mode="json", by_alias=True), status=200)
        return draft


async def build_course_draft(payload: CourseDraftRequest, request: Request, user: User, db: AsyncSession) -> CourseDraft:
    from openai import APIError
    from src.app.services.rate_limit import enforce_rate_limit
    from src.integrations.ai import get_professor_client

    profile, questionnaire = await course_questionnaire(db, user, payload.questionnaire)
    profile_id, version, user_id = profile.id, profile.version, user.id
    selection = read_course_preview(payload.selection_token, "selection", user_id, profile_id)
    if selection["questionnaire"] != course_digest(questionnaire):
        raise HTTPException(409, "Анкета изменилась. Получите новую подборку.")
    if payload.auto_select:
        if "automatic_scores" not in selection:
            raise HTTPException(409, "Подборка устарела. Получите новую подборку для автовыбора.")
        scores = selection["automatic_scores"]
        eligible_ids = [item for item in selection["products"] if scores.get(str(item), 0) > 0]
        if not eligible_ids:
            raise HTTPException(422, "В подборке недостаточно данных для автовыбора. Выберите товары вручную.")
        products = await available_course_products(db, ids=eligible_ids, include_details=True)
        if not products:
            raise HTTPException(409, "Наличие товаров изменилось. Получите новую подборку.")
        signed_rationales = selection.get("automatic_rationales", {})
        verified_rationales = {
            note.product_id: note.rationale for note in payload.candidate_context
            if signed_rationales.get(str(note.product_id)) == course_digest(note.rationale)
        }
        cards = await course_product_cards(db, products)
        candidates = {item["id"]: {
            **item, "goal_relevance": scores[str(item["id"])], "ranked_rationale": verified_rationales.get(item["id"]),
        } for item in cards.values()}
        product_ids = set(candidates)
        selection_input = {"candidate_products": list(candidates.values())}
    else:
        product_ids = set(payload.product_ids)
        if not product_ids.issubset(selection["products"]) or bool(product_ids) != bool(selection["products"]):
            raise HTTPException(422, "Подтвердите товары из подборки.")
        products = await available_course_products(db, ids=payload.product_ids, include_details=True)
        if len(products) != len(product_ids):
            raise HTTPException(409, "Наличие товаров изменилось. Получите новую подборку.")
        cards = await course_product_cards(db, products)
        selection_input = {"selected_products": list(cards.values())}
    if payload.auto_select:
        draft_schema = CourseAutoDraftPresentation if payload.include_presentation else CourseAutoDraftContent
    else:
        draft_schema = CourseDraftPresentation if payload.include_presentation else CourseDraftContent
    purposes = {}
    if payload.include_presentation:
        saved = await service.current_plan(db, user_id)
        items = saved.data.get("items", []) if saved else []
        links = await course_product_links(db, items)
        for item in items:
            product_id = links.get(item.get("variant_id"))
            if product_id in product_ids and item.get("purpose"):
                purposes[product_id] = item["purpose"]
    await enforce_rate_limit(request, scope="mentor_course_draft", limit=5, window_seconds=60, key=str(user_id))
    await db.commit()
    explanation_by_id = {}
    client = get_professor_client()
    try:
        raw = await client.draft_mentor_course(
            {**questionnaire, **selection_input, "feedback": payload.feedback.strip(),
             "previous": payload.previous.model_dump(mode="json") if payload.previous else None,
             **({"recorded_purposes": purposes} if payload.include_presentation else {})},
            draft_schema.model_json_schema(),
        )
        result = draft_schema.model_validate(raw)
        result_ids = set(result.catalog_plan.product_ids)
        if isinstance(result, CourseAutoDraftContent):
            if not 1 <= len(result_ids) <= 3 or not result_ids.issubset(product_ids):
                raise ValueError("Draft must contain one to three products from the shortlist")
            if len(result.choice_explanations) != len(result_ids) or {choice.product_id for choice in result.choice_explanations} != result_ids:
                raise ValueError("Every selected product must have exactly one explanation")
            for choice in result.choice_explanations:
                candidate = candidates[choice.product_id]
                evidence = " ".join(choice.evidence.split())
                if not any(evidence in " ".join((candidate.get(field) or "").split()) for field in ("description", "ranked_rationale")):
                    raise ValueError("Draft explanation is missing supporting product evidence")
                explanation_by_id[choice.product_id] = choice.explanation
        elif result_ids != product_ids:
            raise ValueError("Draft does not match the confirmed products")
        presentation = getattr(result, "presentation", None)
        if presentation is not None:
            reported = [item.product_id for item in presentation.purposes]
            if set(reported) != result_ids or len(reported) != len(result_ids):
                raise ValueError("Presentation does not match the confirmed products")
            for item in presentation.purposes:
                if item.product_id not in purposes:
                    item.purpose = None
    except (APIError, TimeoutError):
        raise HTTPException(503, "ИИ пока не смог подготовить курс. Попробуйте ещё раз.") from None
    except (ValidationError, ValueError):
        if payload.auto_select:
            raise HTTPException(422, "ИИ не смог обосновать выбор. Повторите автовыбор или выберите товары вручную.") from None
        raise HTTPException(503, "ИИ пока не смог подготовить курс. Попробуйте ещё раз.") from None
    intake_proposal = None
    if payload.include_intake_proposal and result_ids:
        local_zone = Settings.model_validate(profile.settings).timezone
        start = datetime.now(timezone_info(local_zone)).date() + timedelta(days=1)
        try:
            intake_proposal = await propose_course_intakes(client, [cards[item] for item in result.catalog_plan.product_ids],
                                                           start, local_zone, language=questionnaire["language"])
        except CourseIntakeProviderUnavailable as error:
            raise HTTPException(503, str(error)) from error
        except CourseIntakeUnavailable as error:
            raise HTTPException(422, str(error)) from error
    digest = course_plan_digest(
        payload.questionnaire.answers.model_copy(update=questionnaire["answers"]),
        result.focus, result.catalog_plan, result.tracking_plan, presentation, intake_proposal,
    )
    return CourseDraft(
        **result.model_dump(exclude={"choice_explanations"}),
        choice_explanations=[CourseDraftChoice(product_id=item, explanation=explanation_by_id[item])
                             for item in result.catalog_plan.product_ids if item in explanation_by_id],
        intake_proposal=intake_proposal,
        preview_token=sign_course_preview("course", user_id, profile_id, version=version, plan=digest),
    )


@companion_router.get("/course-catalog")
async def course_catalog(for_program: bool = False, user: User = Depends(native_access), db: AsyncSession = Depends(get_db),
                         include_saved_details: bool = False):
    if for_program:
        profile = await service.profile_for(db, user.id)
        if not profile or not profile.enabled or not profile.course_program:
            return {"products": []}
        program = CourseProgram.model_validate(profile.course_program)
        product_ids = program.catalog_plan.product_ids if program.catalog_plan else []
        if include_saved_details:
            plan = await service.current_plan(db, user.id)
            links = await course_product_links(db, plan.data.get("items", []) if plan else [])
            return {
                "products": await saved_course_products(db, list(dict.fromkeys([*product_ids, *links.values()]))),
                "variant_products": links,
            }
        products = await available_course_products(db, ids=product_ids)
    else:
        products = (await available_course_products(db))[:2]
    return {"products": [{"id": row.id, "name": row.name, "image_url": row.image_url} for row in products]}


async def _message(request, text, client_request_id, attachments, dialogue_protocol, user, db, *, meal_estimate=False, nutrition_help=None, workout_request=None,
                   course_event_id=None, course_language="ru"):
    if dialogue_protocol != 2:
        raise HTTPException(426, detail={"code": "mentor_client_update_required", "message": "Обновите приложение для работы с наставником."})
    await require_ai_data_consent(db, user.id)
    import asyncio
    from src.app.services.cache import get_cache_service
    from src.app.services.ai.chat import send_user_chat_message
    from src.integrations.ai import get_professor_client
    from .schemas.ai_chat import AIChatResponse, AIChatTurnMetaRead
    from src.app.services.rate_limit import enforce_rate_limit
    from src.app.services.ai.security import record_app_ai_activity
    await enforce_rate_limit(request, scope="ai_companion_message", limit=10, window_seconds=60, key=str(user.id))
    if len(text) > 20000:
        raise HTTPException(422, "Сообщение слишком длинное")
    if not text.strip():
        raise HTTPException(422, "Сообщение пустое")
    profile = await service.ensure_default_profile(db, user.id, device_timezone(request))
    await db.commit()
    if profile is None or not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    await service.require_chat_consent(db, user.id, profile)
    intake = None
    if course_event_id is not None:
        from src.database.models.ai.companion import AICompanionEvent
        event = await db.get(AICompanionEvent, course_event_id)
        if event is None or event.user_id != user.id or event.status == "cancelled":
            raise HTTPException(404, "Приём не найден")
        if attachments:
            raise HTTPException(422, "Отправьте вопрос о приёме без вложений")
        intake = {field: event.data.get(field) for field in ("name", "amount", "unit", "route")}
        if intake["unit"] == "event":
            intake.update(amount=None, unit=None)
        scheduled_at = event.scheduled_at.astimezone(timezone_info(device_timezone(request) or Settings.model_validate(profile.settings).timezone))
        intake.update(scheduled_at=scheduled_at.isoformat(), status=event.status)
    cache = get_cache_service().client
    if cache is None:
        raise HTTPException(503, "Чат временно недоступен; попробуйте отправить сообщение ещё раз")
    lock = cache.lock(f"ai_companion:turn:{user.id}", timeout=600, blocking=False)
    from redis.exceptions import RedisError
    try:
        acquired = await lock.acquire()
    except RedisError as error:
        raise HTTPException(503, "AI временно недоступен; попробуйте отправить сообщение ещё раз") from error
    if not acquired:
        raise HTTPException(409, "Предыдущее сообщение ещё обрабатывается")
    try:
        await record_app_ai_activity(db, request=request, user=user, event_type="message_requested", details={"message_length": len(text), "attachments_count": len(attachments or []), "mode": "companion"})
        async with asyncio.timeout(540):
            result = await send_user_chat_message(db, user=user, text=text.strip(), attachments=attachments, professor_client=get_professor_client(), allow_commerce=False, companion_profile=profile, client_request_id=client_request_id, dialogue_protocol=2, **({"meal_estimate": True, **({"nutrition_help": nutrition_help} if nutrition_help else {})} if meal_estimate else {}), **({"workout_request": workout_request} if workout_request is not None else {}),
                **({"course_help": {"event_id": course_event_id, "language": course_language, "intake": intake}} if intake is not None else {}))
        if workout_request is not None:
            if result.workout_draft is None:
                raise HTTPException(409, "Не удалось восстановить черновик. Повторите запрос.")
            return WorkoutDraftRead.model_validate(result.workout_draft)
        if meal_estimate:
            if result.meal_estimate is None:
                raise HTTPException(409, "Не удалось восстановить расчёт. Попробуйте ещё раз.")
            return MealEstimateRead.model_validate(result.meal_estimate)
        return AIChatResponse(chat=result.chat, last_turn=AIChatTurnMetaRead(**result.turn_meta) if result.turn_meta else None)
    finally:
        try:
            if await lock.owned():
                await lock.release()
        except RedisError:
            pass  # The finite lock lease releases itself; do not mask the response.


class MealEstimateRead(StrictModel):
    entry: EntryData | None = None
    message: str
    suggestions: list[FoodSuggestionRead] = Field(default_factory=list, max_length=3)
    next_meal: MealSuggestionContext | None = None


@companion_router.post("/workout-draft", response_model=WorkoutDraftRead, dependencies=[Depends(require_ai_expert_online)])
async def workout_draft(request: Request, payload: str = Form(..., max_length=200000), client_request_id: str = Form(..., min_length=8, max_length=64), attachments: list[UploadFile] | None = File(None), user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    try:
        draft_request = WorkoutDraftRequest.model_validate_json(payload)
    except ValidationError as error:
        raise HTTPException(422, "Проверьте данные программы и расписание") from error
    if len(attachments or []) > 3 or any(not (photo.content_type or "").lower().startswith("image/") for photo in attachments or []):
        raise HTTPException(422, "Можно добавить до трёх фотографий")
    # The shared pipeline validates image bytes, stores private attachments and registers
    # provider resources for erasure. No plan/entry action runs until the user saves.
    return await _message(request, draft_request.text or "Составить план тренировок", client_request_id, attachments, 2, user, db, workout_request=draft_request)


@companion_router.post("/messages")
async def message(request: Request, text: str = Form(...), client_request_id: str = Form(..., min_length=8, max_length=64), attachments: list[UploadFile] | None = File(None), dialogue_protocol: int | None = Form(None), user: User = Depends(native_access), db: AsyncSession = Depends(get_db),
                  course_event_id: int | None = Form(None, gt=0), course_language: Literal["ru", "en", "kz"] = Form("ru")):
    if notice := maintenance_chat(user.id, "mentor"):
        return notice
    return await _message(request, text, client_request_id, attachments, dialogue_protocol, user, db,
                          course_event_id=course_event_id, course_language=course_language)


@companion_router.get("/messages", response_model=AIChatResponse)
async def read_messages(user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    if notice := maintenance_chat(user.id, "mentor"):
        return notice
    from src.database.crud.ai.chat import get_ai_chat_by_user_id
    profile = await service.profile_for(db, user.id)
    if profile is None or not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    await service.require_chat_consent(db, user.id, profile)
    return AIChatResponse(chat=await get_ai_chat_by_user_id(db, user.id, scope="mentor"), last_turn=None)


@companion_router.post("/meal-estimate", response_model=MealEstimateRead, dependencies=[Depends(require_ai_expert_online)])
async def meal_estimate(request: Request, text: str = Form("", max_length=4000), client_request_id: str = Form(..., min_length=8, max_length=64), attachments: list[UploadFile] | None = File(None), user: User = Depends(native_access), db: AsyncSession = Depends(get_db), photo_attachment_id: int | None = Form(None, gt=0), original_id: int | None = Form(None, gt=0), original_version: int | None = Form(None, gt=0),
                        meal_type: Literal["breakfast", "lunch", "dinner", "extra"] | None = Form(None), meal_key: str | None = Form(None, max_length=64)):
    if isinstance(photo_attachment_id, int):
        from io import BytesIO
        from src.app.services.ai.companion.photos import owned_photos
        from starlette.datastructures import Headers
        photos = await owned_photos(db, user.id, [photo_attachment_id])
        photo = photos.get(photo_attachment_id)
        if photo is None:
            raise HTTPException(422, "Фото больше недоступно. Выберите другое фото.")
        attachments = [*(attachments or []), UploadFile(BytesIO(photo.path.read_bytes()), filename=photo.original_filename or photo.filename, headers=Headers({"content-type": photo.mime_type}))]
    if not text.strip() and not attachments:
        raise HTTPException(422, "Опишите еду или добавьте фото")
    result = await _message(request, text.strip() or "Оцените КБЖУ еды на фото.", client_request_id, attachments, 2, user, db, meal_estimate=True)
    result = MealEstimateRead.model_validate(result)
    if attachments and result.entry and result.entry.food_photo_attachment_ids:
        from src.app.services.ai.companion.mobile_push import photo_ready
        await photo_ready(db, user.id, client_request_id, original_id, original_version, meal_type, meal_key)
        await db.commit()
    return result


@companion_router.get("/meals")
async def meal_library(user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    from src.app.services.ai.companion.meals import library
    return await library(db, user.id)


@companion_router.get("/workouts")
async def workout_library(from_date: date, to_date: date, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    from sqlalchemy import select
    from src.database.models.ai.companion import AICompanionEntry
    await service.require_consent(db, user.id)
    start, end = await bounds(db, user.id, from_date, to_date)
    base = select(AICompanionEntry).where(AICompanionEntry.user_id == user.id, AICompanionEntry.kind == "workout", AICompanionEntry.occurred_at <= service.now_utc())
    ordered = base.order_by(AICompanionEntry.occurred_at.desc(), AICompanionEntry.id.desc())
    recent = list((await db.execute(ordered.limit(201))).scalars())
    running = list((await db.execute(ordered.where(AICompanionEntry.data["workout"]["status"].as_string() == "in_progress").limit(51))).scalars())
    period = await service.entries_for(db, user.id, start, min(end, service.now_utc() + timedelta(microseconds=1)), "workout", limit=1001)
    rows = {row.id: row for row in [*recent[:200], *running[:50], *period[:1000]]}
    return {"entries": [service.dump(row) for row in sorted(rows.values(), key=lambda row: (row.occurred_at, row.id), reverse=True)], "may_have_more": len(recent) > 200 or len(running) > 50 or len(period) > 1000}


@companion_router.post("/nutrition-help", response_model=MealEstimateRead, dependencies=[Depends(require_ai_expert_online)])
async def nutrition_help(request: Request, mode: Literal["suggest", "product"] = Form(...), text: str = Form("", max_length=4000), client_request_id: str = Form(..., min_length=8, max_length=64), attachments: list[UploadFile] | None = File(None), user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    if not text.strip() and not attachments:
        raise HTTPException(422, "Напишите вопрос или добавьте фото")
    return await _message(request, text.strip() or "Расскажите о продукте на фото.", client_request_id, attachments, 2, user, db, meal_estimate=True, nutrition_help=mode)


@companion_router.get("/supply")
async def supply(request: Request, days: int = Query(default=30, ge=1, le=90), user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    return await service.supply_for(db, user.id, days)


class DialogueRequest(StrictModel):
    request_key: str = Field(min_length=8, max_length=64)
    kind: Literal["intro", "course", "nutrition", "progress"]
    days: Literal[7, 30] = 7


@companion_router.post("/dialogue")
async def dialogue_request(payload: DialogueRequest, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    from sqlalchemy import select
    from src.database.models.ai.companion import AICompanionOperation
    from src.app.services.ai.companion import dialogue
    from src.app.services.ai.companion.dialogue_tools import quick_report
    if not config.AI_COMPANION_DIALOGUE_ENABLED:
        raise HTTPException(404, "Обновление диалога пока недоступно")
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    profile = await service.profile_for(db, user.id)
    if profile is None or not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    receipt = (await db.execute(select(AICompanionOperation).where(AICompanionOperation.user_id == user.id, AICompanionOperation.request_key == payload.request_key))).scalar_one_or_none()
    fingerprint = dialogue.digest(payload.model_dump())
    if receipt is not None:
        if receipt.fingerprint != fingerprint:
            raise HTTPException(409, "Ключ запроса уже использован")
        return {"ok": True}
    if payload.kind == "intro":
        await dialogue.introduce(db, user.id)
    else:
        await service.require_consent(db, user.id)
        body = await quick_report(db, user.id, payload.kind, payload.days)
        await dialogue.say(db, user.id, body)
    db.add(AICompanionOperation(user_id=user.id, request_key=payload.request_key, fingerprint=fingerprint, result={"ok": True}))
    await db.commit()
    return {"ok": True}


@companion_router.delete("")
async def erase(confirm: bool = False, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    if not confirm:
        raise HTTPException(422, "Подтвердите удаление записей и сообщений сопровождения")
    await service.erase_companion(db, user.id)
    await db.commit()
    return {"ok": True, "external_cleanup": "queued"}

class NoticeRequest(StrictModel):
    profile: int = Field(gt=0)
    key: str = Field(min_length=1, max_length=200)
    action: str | None = Field(default=None, max_length=40)
    minutes: int = Field(default=30, ge=1, le=720)
    ml: int | None = Field(default=None, gt=0, le=10000)
    score: int | None = Field(default=None, ge=1, le=5)
    start_workout: bool = False
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)


@companion_router.post("/mobile-notice")
async def mobile_notice(payload: NoticeRequest, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    from src.app.services.ai.companion.push_actions import resolve
    result = await resolve(db, user.id, payload.profile, payload.key, payload.action, payload.minutes, payload.ml, payload.score, payload.start_workout, payload.duration_minutes)
    await db.commit()
    return result

@companion_router.post("/meal-estimate/{request_key}/seen")
async def estimate_seen(request_key: str, user: User = Depends(native_access), db: AsyncSession = Depends(get_db)):
    import hashlib
    from sqlalchemy import select
    from src.database.models.ai.companion import AICompanionReminder
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    await service.require_consent(db, user.id)
    key = "photo:" + hashlib.sha256(request_key.encode()).hexdigest()
    row = await db.scalar(select(AICompanionReminder).where(AICompanionReminder.user_id == user.id, AICompanionReminder.dedupe_key == key))
    if row and row.status == "pending":
        row.context = {**(row.context or {}), "photo_seen": True}
        row.status = "cancelled"
    await db.commit()
    return {"ok": True}
