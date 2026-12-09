import { ENDPOINTS } from "@/services/api/constants"
import { apiDelete, apiFetch, apiGet, apiPost, apiPostMultipart } from "@/services/api/client"
import type {
    AvatarResponse,
    LoyaltyMilestones,
    CustomerIntelligenceSyncPayload,
    CustomerIntelligenceSyncResponse,
    DeleteMyPushTokenPayload,
    DeleteMyPushTokenResponse,
    MyPushTokenResponse,
    PresenceHeartbeatResponse,
    ProfilePromotionResponse,
    ReferralProfileResponse,
    RewardProgramSelectPayload,
    ReferrerCodeAttachPayload,
    ReferrerCodeCheckPayload,
    ReferrerCodeCheckResponse,
    UploadableAvatarImage,
    UpsertMyPushTokenPayload,
} from "@/services/api/users.types"

function usersPath(path: string) {
    return `${ENDPOINTS.USERS}${path}`
}

export function getMyAvatar() {
    return apiGet<AvatarResponse>(usersPath("/me/avatar"))
}

export function deleteMyAvatar() {
    return apiDelete(usersPath("/me/avatar"))
}

export function uploadMyAvatar(image: UploadableAvatarImage) {
    const formData = new FormData()

    formData.append("image", {
        uri: image.uri,
        name: image.fileName ?? "avatar.jpg",
        type: image.mimeType ?? "image/jpeg",
    } as unknown as Blob)

    return apiPostMultipart<AvatarResponse>(usersPath("/me/avatar"), formData)
}

export function registerMyPushToken(payload: UpsertMyPushTokenPayload) {
    return apiPost<MyPushTokenResponse, UpsertMyPushTokenPayload>(usersPath("/me/push-tokens"), payload)
}

export function deleteMyPushToken(payload: DeleteMyPushTokenPayload) {
    return apiFetch<DeleteMyPushTokenResponse>(
        usersPath("/me/push-tokens"),
        {
            method: "DELETE",
            body: JSON.stringify(payload),
        },
    )
}

export function heartbeatMyPresence() {
    return apiPost<PresenceHeartbeatResponse, Record<string, never>>(
        usersPath("/me/presence/heartbeat"),
        {},
    )
}

export function syncMyCustomerIntelligence(payload: CustomerIntelligenceSyncPayload) {
    return apiPost<CustomerIntelligenceSyncResponse, CustomerIntelligenceSyncPayload>(
        usersPath("/me/customer-intelligence/sync"),
        payload,
        { appIntegrityAction: "customer-intelligence:write" },
    )
}

export function getMyReferralProfile() {
    return apiGet<ReferralProfileResponse>(usersPath("/me/referral-profile"))
}

export function checkMyMilestones() {
    return apiPost<LoyaltyMilestones, null>(usersPath("/me/referral-profile/milestones/check"), null)
}

export function acceptMyPartnerOffer() {
    return apiPost<LoyaltyMilestones, null>(usersPath("/me/referral-profile/milestones/accept"), null)
}

export function claimMyPersonalPromoCode(code: string) {
    return apiPost<LoyaltyMilestones, { code: string }>(usersPath("/me/referral-profile/personal-code"), { code })
}

export function selectMyRewardProgram(payload: RewardProgramSelectPayload) {
    return apiPost<ReferralProfileResponse, RewardProgramSelectPayload>(
        usersPath("/me/referral-profile/program"),
        payload,
    )
}

export function getMyPromotions() {
    return apiGet<ProfilePromotionResponse[]>(usersPath("/me/promotions"))
}

export function checkMyReferrerCode(payload: ReferrerCodeCheckPayload) {
    return apiPost<ReferrerCodeCheckResponse, ReferrerCodeCheckPayload>(
        usersPath("/me/referral-profile/referrer-code/check"),
        payload,
    )
}

export function attachMyReferrerCode(payload: ReferrerCodeAttachPayload) {
    return apiPost<ReferralProfileResponse, ReferrerCodeAttachPayload>(
        usersPath("/me/referral-profile/referrer-code"),
        payload,
    )
}

export function bindMyReferrerCode(code: string) {
    return apiPost<{ referrer_promo_code: string }, { code: string }>(
        usersPath("/me/referral-profile/referrer-code/bind"), { code },
    )
}

export function detachMyReferrerCode(code: string, operationId: string) {
    const body = { code, operation_id: operationId, confirm_loss: true }
    return apiPost<void, typeof body>(usersPath("/me/referral-profile/referrer-code/unlink"), body)
}
