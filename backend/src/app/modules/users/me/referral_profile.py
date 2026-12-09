from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from src.app.modules.auth.dependencies import get_current_user
from src.app.modules.users.me.schemas.referrals import (
    ReferrerCodeAttachPayload,
    ReferrerCodeUnlinkPayload,
    ReferrerCodeCheckPayload,
    ReferrerCodeCheckRead,
    ReferralProfileRead,
    RewardProgramSelectPayload,
)
from src.app.services.referrals import (
    attach_referrer_code,
    check_referrer_code,
    detach_referrer_code,
    get_referral_profile_summary,
    select_reward_program,
)
from src.database import get_db
from src.database.models import User
from src.app.modules.users.me.schemas.settlement import SettlementRead
from src.app.services.benefits.settlement import get_account_settlement
from pydantic import BaseModel, Field
from src.app.services.referrals.milestones import check_milestones, claim_personal_code
from src.app.services.referrals.bind import bind_referrer
from src.app.services.rate_limit import enforce_rate_limit

my_referral_profile_router = APIRouter(prefix="/referral-profile", tags=["my_referral_profile"])


class LoyaltyMilestones(BaseModel):
    offer_partner: bool
    own_code_eligible: bool
    own_promo_code: str | None
    company_promo_code: str | None


class PersonalPromoPayload(BaseModel):
    code: str = Field(min_length=1, max_length=64)


@my_referral_profile_router.post("/personal-code", response_model=LoyaltyMilestones)
async def claim_my_personal_code(payload: PersonalPromoPayload, request: Request, db: AsyncSession = Depends(get_db),
                                 current_user: User = Depends(get_current_user)):
    await enforce_rate_limit(request, scope="personal_promo_claim", limit=6, window_seconds=60, key=str(current_user.id))
    return await claim_personal_code(db, user=current_user, code=payload.code)


@my_referral_profile_router.post("/milestones/check", response_model=LoyaltyMilestones)
async def my_loyalty_milestones(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    return await check_milestones(db, user=current_user)


@my_referral_profile_router.post("/milestones/accept", response_model=LoyaltyMilestones)
async def accept_company_program(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    return await check_milestones(db, user=current_user, accept=True)


@my_referral_profile_router.get("/settlement", response_model=SettlementRead)
async def get_my_settlement(response: Response, current_user: User = Depends(get_current_user)) -> SettlementRead:
    response.headers["Cache-Control"] = "private, no-store"
    return await get_account_settlement(current_user.moysklad_counterparty_id)


@my_referral_profile_router.get("", response_model=ReferralProfileRead, status_code=status.HTTP_200_OK)
async def get_my_referral_profile(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)) -> ReferralProfileRead:
    summary = await get_referral_profile_summary(db, user=current_user)
    await db.commit()
    return ReferralProfileRead.model_validate(summary)


@my_referral_profile_router.post(
    "/program",
    response_model=ReferralProfileRead,
    status_code=status.HTTP_200_OK,
)
async def select_my_reward_program(
    payload: RewardProgramSelectPayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ReferralProfileRead:
    await select_reward_program(db, user=current_user, program=payload.program)
    summary = await get_referral_profile_summary(db, user=current_user)
    await db.commit()
    return ReferralProfileRead.model_validate(summary)


@my_referral_profile_router.post("/referrer-code/check", response_model=ReferrerCodeCheckRead, status_code=status.HTTP_200_OK)
async def check_my_referrer_code(payload: ReferrerCodeCheckPayload, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)) -> ReferrerCodeCheckRead:
    result = await check_referrer_code(db, user=current_user, code=payload.code)
    return ReferrerCodeCheckRead.model_validate(result)


@my_referral_profile_router.post("/referrer-code/bind")
async def bind_my_referrer(payload: ReferrerCodeCheckPayload, db: AsyncSession = Depends(get_db),
                           current_user: User = Depends(get_current_user)) -> dict[str, str]:
    code = await bind_referrer(db, user=current_user, code=payload.code)
    return {"referrer_promo_code": code}


@my_referral_profile_router.post("/referrer-code", response_model=ReferralProfileRead, status_code=status.HTTP_200_OK)
async def attach_my_referrer_code(payload: ReferrerCodeAttachPayload, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)) -> ReferralProfileRead:
    await attach_referrer_code(db, user=current_user, code=payload.code, confirmed=payload.confirmed)
    summary = await get_referral_profile_summary(db, user=current_user)
    await db.commit()
    return ReferralProfileRead.model_validate(summary)


@my_referral_profile_router.delete("/referrer-code", response_model=ReferralProfileRead, status_code=status.HTTP_200_OK)
async def detach_my_referrer_code(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)) -> ReferralProfileRead:
    await detach_referrer_code(db, user=current_user)
    summary = await get_referral_profile_summary(db, user=current_user)
    await db.commit()
    return ReferralProfileRead.model_validate(summary)


@my_referral_profile_router.post("/referrer-code/unlink", status_code=204, response_class=Response)
async def unlink_my_accounting_code(payload: ReferrerCodeUnlinkPayload, db: AsyncSession = Depends(get_db),
                                    current_user: User = Depends(get_current_user)) -> Response:
    from src.app.services.referrals.unlink import unlink_accounting_code
    await unlink_accounting_code(db, user=current_user, expected_code=payload.code, operation_id=payload.operation_id)
    return Response(status_code=204)
