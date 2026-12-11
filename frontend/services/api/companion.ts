import { ApiError, apiDelete, apiGet, apiPost } from "@/services/api/client"
import { aiChatEndpoint } from "@/services/api/ai-chat.constants"
import type { AIAttachmentRead } from "@/services/api/ai-chat.types"

export type Numeric = number | string
export type CourseAnswer = "yes" | "no" | "skip"
export type CourseTopic = "wellbeing" | "sleep" | "habits"
export type CourseRhythm = "morning" | "evening" | "none"
export type CourseAnswers = { goal: string; obstacle: string; pregnancy: CourseAnswer; breastfeeding: CourseAnswer; restrictions: CourseAnswer; rhythm: CourseRhythm; topics: CourseTopic[] }
export type CourseReviewFocus = "goal" | "wellbeing" | "doctor"
export type CourseCatalogPlan = { topics: CourseTopic[]; products: { product_id: number; topic: CourseTopic }[] }
export type CourseTrackingPlan = { first_checkin: "record_baseline" | "set_week_goal"; weekly_review: "compare_checkins" | "review_obstacles" | "review_routine" }
export type CoursePresentation = { description: string; purposes: { product_id: number; purpose: string | null }[] }
export type CourseIntakeProposal = {
    plan?: PlanData | null
    source_title?: string | null
    source_url?: string | null
    references?: { product_name?: string | null; excerpt?: string | null; source_title?: string | null; source_url?: string | null; suggested_times?: boolean }[]
    missing_products?: string[]
}
export type CourseIntakeDecision = { outcome: "approved" | "amended" | "rejected"; note: string }
export type CourseProgram = { answers: CourseAnswers; title: string; started_on: string | null; week_start: string | null; reminder_time: string | null; simple: boolean; review_focus?: CourseReviewFocus | null; catalog_plan?: CourseCatalogPlan | null; tracking_plan?: CourseTrackingPlan | null; presentation?: CoursePresentation | null; intake_proposal?: CourseIntakeProposal | null; intake_decision?: CourseIntakeDecision | null }
export type CourseCatalogProduct = { id: number; name: string; image_url: string; can_open?: boolean; rationale?: string | null; rationale_headline?: string | null; usefulness_score?: number | null; price_from?: Numeric | null; source_url?: string | null }
type CourseSelection = { focus: Exclude<CourseReviewFocus, "doctor">; catalog_plan: CourseCatalogPlan }
export type CourseReview = CourseSelection & { products: CourseCatalogProduct[]; selection_token: string; suggested_product_id?: number | null }
type CourseDraftContent = CourseSelection & { tracking_plan: CourseTrackingPlan; presentation?: CoursePresentation | null }
export type CourseDraftChoice = { product_id: number; explanation: string }
export type CourseDraft = CourseDraftContent & { preview_token: string; choice_explanations?: CourseDraftChoice[]; intake_proposal?: CourseIntakeProposal | null }
export type Nutrition = { kcal: Numeric; protein: Numeric; fat: Numeric; carbs: Numeric }
export type ProfileData = {
    goal?: "weight_loss" | "weight_gain" | "custom" | "maintain" | "course"; custom_goal?: string; workout_plan?: WorkoutPlan | null; age?: number | null; sex?: "male" | "female" | null
    height_cm?: Numeric | null; target_weight_kg?: Numeric | null; activity?: "low" | "light" | "moderate" | "high" | null
    preferences?: string; restrictions?: string; nutrition?: Nutrition | null
    lifestyle?: string; training_experience?: string; training_conditions?: string
    onboarding_optional_step?: number; onboarding_nutrition_reason?: string
    nutrition_source?: "manual" | "calculated"; nutrition_rule_version?: string | null
}
export type MobileReminders = {
    topics: string[]; water_time: string; workout_time: string; wellbeing_time: string; bedtime: string; stress_time: string
    effort_delay: number; short_sleep_hours: number; water_portion: number
}
export type CompanionSettings = {
    notifications_paused?: boolean
    mobile?: MobileReminders
    meal_reminders?: Exclude<MealType, "extra">[]; water_goal_ml?: number | null
    timezone: string; nutrition_auto_eligible: boolean; course_reminders: boolean; daily_time: string | null; weight_time: string | null
    weekly_time: string | null; weekly_day: number; supply_reminders: boolean; supply_days: number
    checkin_time?: string | null; checkin_topics?: ("course" | "nutrition" | "weight" | "wellbeing")[]; inactivity_days?: number | null; inactivity_time?: string
}
export type MealType = "breakfast" | "lunch" | "dinner" | "extra"
export type MealHabits = Record<Exclude<MealType, "extra">, { time: string | null; days: number }>
export type Unit = "mg" | "mcg" | "g" | "ml" | "capsule" | "tablet" | "IU"
export type AdministrationRoute = "subcutaneous" | "oral" | "intramuscular" | "intranasal" | "topical"
export type Stage = { start_date: string; end_date: string; amount: Numeric; unit: Unit | "event"; interval_days: number; weekdays: number[]; times: string[]; route?: AdministrationRoute | null }
export type CourseItem = {
    name: string; purpose?: string | null; variant_id?: number | null; stages: Stage[]; package_amount?: Numeric | null
    package_unit?: Unit | null; home_amount: Numeric | null; package_source_name?: string | null
}
export type PlanData = { name: string; timezone: string; items: CourseItem[]; source?: "user_supplied_plan" | "ai_recommended_plan" }
export type WorkoutTargets = { target_reps: number | null; target_reps_max?: number | null; target_weight_kg: Numeric | null; rest_seconds?: number | null }
export type WorkoutPlan = { moves?: { day_key: string; original: string; destination: string }[]; name: string; start_date: string; end_date: string | null; days: { key: string; name: string; weekdays: number[]; duration_minutes?: number | null; exercises: (WorkoutTargets & { key: string; name: string; sets: number })[] }[] }
export type Workout = { reported_duration_seconds?: number | null; effort?: "easy" | "right" | "hard" | null; name: string; plan_day_key: string | null; scheduled_date: string | null; status: "in_progress" | "completed"; duration_seconds: number; current_exercise_index: number; timer_started_at?: string | null; rest_ends_at?: string | null; paused_at?: string | null; exercises: (Partial<WorkoutTargets> & { target_sets?: number | null; key: string; name: string; sets: { weight_kg: Numeric | null; reps: number | null; completed: boolean }[] })[] }
export type Measurement = { waist_cm?: Numeric | null; chest_cm?: Numeric | null; hips_cm?: Numeric | null; arm_cm?: Numeric | null; thigh_cm?: Numeric | null; body_fat_percent?: Numeric | null }
export type EntryData = {
    kind: "meal" | "water" | "weight" | "wellbeing" | "workout" | "measurement" | "progress_photo"; occurred_at: string; name?: string | null; portion_g?: Numeric | null
    nutrition?: Nutrition | null; weight_kg?: Numeric | null; wellbeing?: number | null; appetite?: number | null
    energy?: number | null; sleep_hours?: Numeric | null; mood?: number | null; stress?: number | null; sleep_quality?: number | null
    note?: string; estimated?: boolean; assumptions?: string
    course_checkin?: { habit_done?: boolean | null } | null
    workout?: Workout | null; measurement?: Measurement | null; favorite?: boolean
    meal_type?: MealType | null; meal_key?: string | null; water_ml?: number | null; food_photo_attachment_ids?: number[]
    photo_attachment_ids?: number[]
}
export type Proposal = { kind: "profile" | "plan" | "entry" | "nutrition"; summary: string; profile?: ProfileData | null; plan?: PlanData | null; entry?: EntryData | null; nutrition?: Nutrition | null }
export type CompanionCard = { id: string; kind: Proposal["kind"]; summary: string; proposal: Proposal; state: "pending" | "confirmed" | "cancelled"; action_token: string | null; profile_version: number }
export type CompanionEntry = { updated_at?: string; id: number; version: number; kind: EntryData["kind"]; occurred_at: string; data: EntryData; photo_attachments?: AIAttachmentRead[]; unavailable_photo_attachment_ids?: number[] }
export type CompanionEvent = { id: number; plan_id?: number; version: number; scheduled_at: string; status: "pending" | "done" | "skipped"; data: { name: string; amount: Numeric; unit: Unit | "event"; route?: AdministrationRoute | null } }
export type ProgressTotals = { workouts: { sessions: number; completed: number; in_progress: number; completed_sets: number; reps: number; volume_kg: Numeric; duration_seconds: number }; measurements: { count: number; latest: Measurement; change: Measurement }; wellbeing: { entries: number; average_score: Numeric | null; average_energy?: Numeric | null; energy_measurements?: number } }
export type Summary = { water_ml?: number; nutrition: Nutrition; meals_logged: number; days_with_meals: number; weight_measurements: number; weight_change_kg: string | null; events: { done: number; skipped: number; pending: number }; coverage_note: string } & Partial<ProgressTotals>
export type CompanionState = {
    as_of?: string; received_at?: number
    open_workouts?: CompanionEntry[]
    mentor?: MentorDashboard | null
    dialogue_protocol?: 1 | 2
    health_notes_available?: boolean
    available: boolean; consent_version: string; consent_required?: boolean
    profile?: { id: number; enabled: boolean; version: number; data: ProfileData; settings: CompanionSettings; course_program?: CourseProgram | null } | null
    plan?: { id: number; version: number; status: string; data: PlanData } | null
    events?: CompanionEvent[]; entries?: CompanionEntry[]; today?: Summary
}
export type MentorTask = { id: string; kind: "course" | "workout"; label: string; status: "pending" | "done" | "skipped" | "in_progress"; resource_id: number | null; version: number | null; scheduled_at: string | null; plan_day_key: string | null }
export type MentorDashboard = {
    latest_weight: CompanionEntry | null
    workout_plan: WorkoutPlan | null
    today: { date: string; water?: { consumed_ml: number; target_ml: number }; course: { scheduled: number; done: number; skipped: number; pending: number }; workouts: { scheduled: number; completed: number; in_progress: number }; tasks: MentorTask[]; nutrition: { consumed: Nutrition; target: Nutrition | null; remaining: Nutrition | null; missing_meal_due_at?: string | null } }
    week: { from_date: string; to_date: string; summary: Summary & ProgressTotals }
}
export type CourseProfileDetails = Pick<ProfileData, "age" | "sex" | "height_cm" | "activity"> & { weight_kg?: Numeric }
export type CourseHealthNotes = { doctor_restrictions: string; allergies: string; medicines: string; conditions: string }
export type HealthNotes = CourseHealthNotes & { lab_results: string; medical_history: string }
export type CompanionAction = {
    meal_estimate_request?: string
    record_now?: boolean
    request_key?: string; kind: "enable" | "disable" | "onboard" | "onboarding_details" | "profile" | "settings" | "plan" | "plan_status" | "entry" | "delete_entry" | "event" | "confirm" | "cancel" | "nutrition" | "dialogue_confirm" | "dialogue_cancel" | "dialogue_edit" | "dialogue_undo" | "workout_plan" | "course_program" | "course_intake_review" | "health_notes"
    onboarding?: { goal: "weight_loss" | "weight_gain" | "maintain" | "custom"; custom_goal: string; age: number; sex: "male" | "female"; height_cm: Numeric; current_weight_kg: Numeric; target_weight_kg: Numeric; activity: "low" | "light" | "moderate" | "high" }
    onboarding_details?: { next_step: number; lifestyle?: string; preferences?: string; restrictions?: string; training_experience?: string; training_conditions?: string }
    workout_plan?: WorkoutPlan | null
    course_program?: CourseProgram; course_profile?: CourseProfileDetails; plan_reminders?: boolean
    intake_decision?: CourseIntakeDecision
    health_notes?: Partial<HealthNotes> | null; health_notes_consent?: "health-notes-v1"
    expected_version?: number; resource_id?: number; profile?: ProfileData; settings?: CompanionSettings; plan?: PlanData
    entry?: EntryData; nutrition?: Nutrition; nutrition_rule_version?: string; status?: string; message_id?: number; action_id?: string; action_token?: string
    consent_version?: string; adult_confirmed?: boolean
}
export type SupplyItem = { name: string; variant_id?: number | null; available: boolean; reason?: string; required?: string; home_remaining?: string; unit?: Unit; packages?: number; price?: string | null; stock?: number | null; estimated_cost?: string | null; projected_shortage_at?: string | null }
export type Supply = { available: boolean; reason?: string; days?: number; items?: SupplyItem[]; note?: string }

const endpoint = `${aiChatEndpoint}/companion`
const proof = { appIntegrityAction: "ai-companion" }
export const requestKey = () => `comp-${Date.now()}-${Math.random().toString(36).slice(2, 14)}`
export type DialogueCard = {
    children?: DialogueCard[]
    changes?: { parameter: string; before: unknown; after: unknown }[]
    id: string; kind: string; summary: string; action_token: string; can_undo: boolean; error?: string
    state: "pending" | "saved" | "cancelled" | "superseded" | "undone" | "needs_correction"
    operation: {
        operations?: DialogueCard["operation"][]
        kind: string; plan?: PlanData | null; entry?: EntryData | null; profile?: ProfileData | null; nutrition?: Nutrition | null
        settings?: CompanionSettings & { checkin_time?: string | null } | null; status?: string | null
        remind_course?: boolean | null
        intake?: { name: string; local_date: string; occurred_at?: string | null; period: string; amount?: Numeric | null; unit?: Unit | null; note?: string } | null
    }
}
export const companionDialogue = (kind: "intro" | "course" | "nutrition" | "progress", days: 7 | 30 = 7, key = requestKey()) => apiPost(`${endpoint}/dialogue`, { request_key: key, kind, days }, proof)
export async function getCompanionAvailability(): Promise<CompanionState> {
    try { return await apiGet<CompanionState>(`${endpoint}/availability`) }
    catch (error) {
        // A temporary unavailable backend must not be confused with an authentication failure.
        if (error instanceof ApiError && error.status === 404) return { available: false, consent_version: "" }
        throw error
    }
}
export const getCompanion = () => apiGet<CompanionState>(endpoint, undefined, proof)
export const getCompanionHealthNotes = (source: "course" | "profile") =>
    apiGet<{ notes: Partial<HealthNotes>; version: number; profile_id: number }>(`${endpoint}/health-notes`, { source }, proof)
export const getMentorAiConsent = () => apiGet<{ version: string; granted: boolean }>(`${endpoint}/mentor-consent`, undefined, proof)
export const grantMentorAiConsent = (version: string) => apiPost<{ state: CompanionState; granted: boolean }, { version: string; adult_confirmed: boolean }>(
    `${endpoint}/mentor-consent`, { version, adult_confirmed: true }, proof,
)
export type CourseQuestionnaire = {
    profile_id: number; sex: ProfileData["sex"]; answers: CourseAnswers; medical: CourseHealthNotes; language: "ru" | "en" | "kz";
    details: CourseProfileDetails
}
export const reviewCourseQuestionnaire = (payload: CourseQuestionnaire & { feedback?: string; previous_product_ids?: number[]; include_rationale?: boolean; include_ranking?: boolean }) =>
    apiPost<CourseReview, typeof payload>(`${endpoint}/course-review`, payload, proof)
export const draftMentorCourse = async (payload: {
    questionnaire: CourseQuestionnaire; selection_token: string; product_ids: number[]; feedback?: string;
    previous?: CourseDraftContent; include_presentation?: boolean; include_intake_proposal?: boolean; auto_select?: boolean;
    candidate_context?: { product_id: number; rationale: string }[];
}) => {
    try {
        return await apiPost<CourseDraft, typeof payload>(`${endpoint}/course-draft`, payload, proof)
    } catch (error) {
        if (error instanceof ApiError && error.status === 422) {
            const detail = (error.body as { detail?: unknown } | null)?.detail
            if (typeof detail === "string" && detail.trim()) throw new Error(detail)
        }
        throw error
    }
}
export const summarizeCourseGoal = (goal: string, language: "ru" | "en" | "kz") =>
    apiPost<{ title: string }, { goal: string; language: typeof language }>(`${endpoint}/course-goal`, { goal, language }, proof)
export const getCourseCatalog = (forProgram = false) => apiGet<{ products: CourseCatalogProduct[]; variant_products?: Record<string, number> }>(
    `${endpoint}/course-catalog`, forProgram ? { for_program: true, include_saved_details: true } : undefined, proof,
)
export const syncCompanionTimezone = () => apiPost<{ ok: boolean }, Record<string, never>>(`${endpoint}/timezone`, {}, proof)
export const actCompanion = (payload: CompanionAction) => apiPost<{ state: CompanionState }, CompanionAction>(`${endpoint}/actions`, { ...payload, request_key: payload.request_key ?? requestKey() }, proof)
export const eraseCompanion = () => apiDelete(`${endpoint}?confirm=true`, proof)
export const getCompanionSummary = (from: string, to: string) => apiGet<Summary>(`${endpoint}/summary`, { from_date: from, to_date: to }, proof)
export const getCompanionEntries = (from: string, to: string, kind?: EntryData["kind"], courseCheckins = false) =>
    apiGet<{ entries: CompanionEntry[] }>(`${endpoint}/entries`, { from_date: from, to_date: to, ...(kind ? { kind } : {}), ...(courseCheckins ? { course_checkins: true } : {}) }, proof)
export const getCompanionProgressPhotos = (from: string, to: string) => apiGet<{ entries: CompanionEntry[]; limit: number; may_have_more: boolean }>(`${endpoint}/progress-photos`, { from_date: from, to_date: to }, proof)
export const getCompanionFavoriteMeals = () => apiGet<{ entries: CompanionEntry[]; limit: number; may_have_more: boolean }>(`${endpoint}/favorite-meals`, undefined, proof)
export const getCompanionEvents = (from: string, to: string, offset?: number) =>
    apiGet<{ events: CompanionEvent[]; next_offset?: number | null }>(
        `${endpoint}/events`, { from_date: from, to_date: to, ...(offset !== undefined && { offset }) }, proof,
    )
export const getCompanionSupply = (days = 30) => apiGet<Supply>(`${endpoint}/supply`, { days }, proof)
export const getNutritionSuggestion = () => apiGet<{ available: boolean; reason?: string; nutrition?: Nutrition; rule_version?: string; note?: string; maintenance_kcal?: string; deficit_kcal?: string; surplus_kcal?: string }>(`${endpoint}/nutrition`, undefined, proof)

export const getMealLibrary = () => apiGet<{ entries: CompanionEntry[]; habits: MealHabits }>(`${endpoint}/meals`, undefined, proof)

export type NoticeResult = { screen?: string; kind?: string; title?: string; body?: string; actions?: string[]; message?: string;
    wellbeing_id?: number; retrospective?: boolean; entry_id?: number; meal?: MealType; meal_key?: string; request?: string; estimate?: EntryData; original?: CompanionEntry | null;
    dish?: CompanionEntry | null; gaps?: Partial<Nutrition>; water_gap?: number; block?: WorkoutPlan["days"][number]; date?: string }
export type NoticeOptions = { ml?: number; minutes?: number; score?: number; start_workout?: boolean; duration_minutes?: number }
export const openMentorNotice = (profile: number, key: string, action?: string, options?: NoticeOptions) =>
    apiPost<NoticeResult, { profile: number; key: string; action?: string } & NoticeOptions>(endpoint + "/mobile-notice", { profile, key, action, ...options }, proof)
