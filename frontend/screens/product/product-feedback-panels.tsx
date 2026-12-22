import * as ImagePicker from "expo-image-picker"
import { useRef, useState } from "react"
import { ActivityIndicator, Image, Keyboard, Pressable, ScrollView, Text, TextInput, View, type StyleProp, type ViewStyle } from "react-native"
import { Path, Svg } from "react-native-svg"

import { useThemeStyles } from "@/hooks/use-theme-styles"
import { getTranslationLocale } from "@/i18n/translations"
import type { TranslationFn } from "@/providers/language-provider.types"
import { useTheme } from "@/providers/theme-provider"
import { createProductFeedbackStyle } from "@/screens/product/product-feedback.styles"
import { REVIEW_STAR_PATH } from "@/screens/product/product-screen.constants"
import type { ProductFeedbackPanelKey } from "@/screens/product/product-screen.types"
import type { ProductQuestionRead, ProductReviewAttachmentRead, ProductReviewRead, UploadableReviewAttachment } from "@/types/product"

type ProductFeedbackPanelsProps = {
    activePanel: ProductFeedbackPanelKey
    onChangePanel: (panel: ProductFeedbackPanelKey) => void
    onSubmitQuestion: (text: string) => Promise<void>
    onSubmitReview: (value: number, text: string | null, attachments: UploadableReviewAttachment[], hideSenderName: boolean) => Promise<void>
    questionError: string | null
    questionLoading: boolean
    questionSubmitting: boolean
    questionTotalCount: number
    questions: ProductQuestionRead[]
    reviewEligibilityLoading: boolean
    reviews: ProductReviewRead[]
    reviewsCanSubmit: boolean
    reviewsError: string | null
    reviewsLoading: boolean
    reviewsSubmitting: boolean
    reviewRatingAverage: number
    reviewTotalCount: number
    t: TranslationFn
}

type Detail = { kind: "review" | "question" | "ratings" } | { kind: "photo"; uri: string }
const ratings = [1, 2, 3, 4, 5] as const
const photoLimit = 4
const iconPaths = {
    back: "m15 5-7 7 7 7",
    next: "m9 5 7 7-7 7",
    send: "m3 11 18-8-8 18-2-8-8-2ZM11 13l10-10",
    close: "m6 6 12 12M18 6 6 18",
    privacy: "M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6S2 12 2 12Z M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z",
    private: "m3 3 18 18M10.6 6.1 12 6c6.5 0 10 6 10 6a17 17 0 0 1-3 3.4M7 7.4A17 17 0 0 0 2 12s3.5 6 10 6a12 12 0 0 0 4.3-.8M9.9 9.9a3 3 0 0 0 4.2 4.2",
}

function Icon({ name, color, size = 18 }: { name: keyof typeof iconPaths; color: string; size?: number }) {
    return (
        <Svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" accessible={false}>
            <Path d={iconPaths[name]} />
        </Svg>
    )
}

export function ProductFeedbackPanels({
    activePanel, onChangePanel, onSubmitQuestion, onSubmitReview, questionError, questionLoading, questionSubmitting,
    questionTotalCount, questions, reviewEligibilityLoading, reviews, reviewsCanSubmit, reviewsError,
    reviewsLoading, reviewsSubmitting, reviewRatingAverage, reviewTotalCount, t,
}: ProductFeedbackPanelsProps) {
    const styles = useThemeStyles(createProductFeedbackStyle)
    const { accentPalette, isDark, palette } = useTheme()
    const accent = isDark ? accentPalette.primary : accentPalette.primaryPressed
    const starColor = isDark ? "#FBBF24" : "#B45309"
    const locale = getTranslationLocale()
    const countFormat = new Intl.NumberFormat(locale)
    const scoreFormat = new Intl.NumberFormat(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })
    const dateFormat = new Intl.DateTimeFormat(locale, { day: "numeric", month: "short" })
    const [detail, setDetail] = useState<Detail | null>(null)
    const [draftReviewValue, setDraftReviewValue] = useState(5)
    const [draftReviewText, setDraftReviewText] = useState("")
    const [draftReviewAttachments, setDraftReviewAttachments] = useState<UploadableReviewAttachment[]>([])
    const [hideSenderName, setHideSenderName] = useState(false)
    const [reviewSubmitError, setReviewSubmitError] = useState<string | null>(null)
    const [reviewSubmitSuccess, setReviewSubmitSuccess] = useState(false)
    const [draftQuestionText, setDraftQuestionText] = useState("")
    const [questionSubmitError, setQuestionSubmitError] = useState<string | null>(null)
    const [questionSubmitSuccess, setQuestionSubmitSuccess] = useState(false)
    const [pickingPhoto, setPickingPhoto] = useState(false)
    const reviewTask = useRef<"picking" | "sending" | null>(null)
    const questionTask = useRef(false)
    const isQuestionForm = activePanel === "questions" && detail?.kind === "question"
    const questionReady = draftQuestionText.trim().length >= 3
    const reviewReady = !reviewEligibilityLoading && reviewsCanSubmit

    function showList() {
        Keyboard.dismiss()
        setDetail(null)
    }

    async function selectPhotos() {
        if (!reviewReady || reviewsSubmitting || reviewTask.current || draftReviewAttachments.length >= photoLimit) return
        reviewTask.current = "picking"
        setPickingPhoto(true)
        try {
            const result = await ImagePicker.launchImageLibraryAsync({
                allowsMultipleSelection: true,
                mediaTypes: ["images"],
                quality: 0.9,
                selectionLimit: photoLimit - draftReviewAttachments.length,
            })
            if (result.canceled) return
            setReviewSubmitError(null)
            const selected = result.assets.map((asset, index) => ({
                uri: asset.uri,
                fileName: asset.fileName ?? `review-image-${Date.now()}-${index + 1}.jpg`,
                mimeType: asset.mimeType ?? "image/jpeg",
                ...(asset.file ? { file: asset.file } : {}),
            }))
            setDraftReviewAttachments(current => [...current, ...selected].slice(0, photoLimit))
        } catch (error) {
            setReviewSubmitError(error instanceof Error ? error.message : t("product.reviewSubmitFailed"))
        } finally {
            reviewTask.current = null
            setPickingPhoto(false)
        }
    }

    async function submitReview() {
        if (!reviewReady || reviewsSubmitting || reviewTask.current) return
        reviewTask.current = "sending"
        setReviewSubmitError(null)
        setReviewSubmitSuccess(false)
        try {
            await onSubmitReview(draftReviewValue, draftReviewText.trim() || null, draftReviewAttachments, hideSenderName)
            setDraftReviewText("")
            setDraftReviewValue(5)
            setDraftReviewAttachments([])
            setHideSenderName(false)
            setReviewSubmitSuccess(true)
            setDetail(current => current?.kind === "review" ? null : current)
        } catch (error) {
            setReviewSubmitError(error instanceof Error ? error.message : t("product.reviewSubmitFailed"))
        } finally {
            reviewTask.current = null
        }
    }

    async function submitQuestion() {
        if (!questionReady || questionSubmitting || questionTask.current) return
        questionTask.current = true
        setQuestionSubmitError(null)
        setQuestionSubmitSuccess(false)
        try {
            await onSubmitQuestion(draftQuestionText.trim())
            setDraftQuestionText("")
            setQuestionSubmitSuccess(true)
            setDetail(current => current?.kind === "question" ? null : current)
        } catch (error) {
            setQuestionSubmitError(error instanceof Error ? error.message : t("product.questionSubmitFailed"))
        } finally {
            questionTask.current = false
        }
    }

    const backButton = (style?: StyleProp<ViewStyle>) => (
        <Pressable accessibilityRole="button" accessibilityLabel={t("nav.back")} onPress={showList}
            style={({ pressed }) => [styles.iconButton, style, pressed && styles.pressed]}>
            <Icon name="back" color={accent} />
        </Pressable>
    )

    const textAction = (label: string, onPress: () => void, disabled = false, accessibilityLabel = label) => (
        <Pressable accessibilityRole="button" accessibilityLabel={accessibilityLabel} accessibilityState={{ disabled }} disabled={disabled} onPress={onPress}
            style={({ pressed }) => [styles.action, disabled && styles.disabled, pressed && styles.pressed]}>
            <Text style={[styles.actionText, { color: accent }]}>{label}</Text>
        </Pressable>
    )

    const sendButton = (style: StyleProp<ViewStyle>, label: string, onPress: () => Promise<void>, disabled: boolean, busy: boolean) => (
        <Pressable accessibilityRole="button" accessibilityLabel={label} accessibilityState={{ disabled, busy }} disabled={disabled} onPress={() => void onPress()}
            style={({ pressed }) => [styles.iconButton, style, disabled && styles.disabled, pressed && styles.pressed]}>
            {busy ? <ActivityIndicator size="small" color={accent} /> : <Icon name="send" color={accent} />}
        </Pressable>
    )

    const editorError = (message: string | null) => message ? (
        <ScrollView style={styles.errorScroll} nestedScrollEnabled keyboardShouldPersistTaps="handled">
            <Text accessibilityRole="alert" style={styles.errorText}>{message}</Text>
        </ScrollView>
    ) : null

    const answer = (value: string | null) => value ? (
        <View style={styles.answer}>
            <Text style={styles.answerLabel}>{t("product.storeAnswer")}</Text>
            <Text style={styles.itemText}>{value}</Text>
        </View>
    ) : null

    const displayDate = (value: string) => {
        const date = new Date(value)
        return Number.isFinite(date.getTime()) ? dateFormat.format(date) : ""
    }

    const photoThumbnail = (photo: ProductReviewAttachmentRead) => (
        <Pressable key={photo.id} accessibilityRole="button" accessibilityLabel={t("product.reviewViewPhoto")}
            onPress={() => setDetail({ kind: "photo", uri: photo.image_url })} style={({ pressed }) => [styles.photoThumb, styles.publishedThumb, pressed && styles.pressed]}>
            <Image source={{ uri: photo.image_url }} style={styles.thumbImage} resizeMode="cover" />
        </Pressable>
    )

    const renderReview = (review: ProductReviewRead) => (
        <View key={review.id} style={styles.item}>
            <View style={styles.itemHeader}>
                <Text style={styles.itemTitle}>{review.is_anonymous ? t("product.reviewAnonymousAuthor") : review.author_username}</Text>
                <Text style={styles.itemMeta}>{displayDate(review.created_at)}</Text>
            </View>
            <View style={styles.reviewWithPhoto}>
                <View style={styles.reviewCopy}>
                    <View accessible accessibilityLabel={scoreFormat.format(review.value)} style={styles.stars}>
                        {ratings.map(rating => (
                            <View key={rating} style={[styles.starSlot, { width: 14, height: 14 }]}>
                                <Svg width={14} height={14} viewBox="0 0 24 24" accessible={false}><Path d={REVIEW_STAR_PATH} fill={palette.border} /></Svg>
                                <View style={[styles.starFill, { width: Math.max(0, Math.min(1, review.value - rating + 1)) * 14 }]}>
                                    <Svg width={14} height={14} viewBox="0 0 24 24" accessible={false}><Path d={REVIEW_STAR_PATH} fill={starColor} /></Svg>
                                </View>
                            </View>
                        ))}
                    </View>
                    <Text style={styles.itemText}>{review.text?.trim() || t("product.detailsNotProvided")}</Text>
                </View>
                {review.attachments.length === 1 ? photoThumbnail(review.attachments[0]) : null}
            </View>
            {review.attachments.length > 1 ? <View style={styles.photoRow}>{review.attachments.map(photoThumbnail)}</View> : null}
            {answer(review.answer)}
        </View>
    )

    const renderQuestion = (question: ProductQuestionRead) => (
        <View key={question.id} style={styles.item}>
            <Text style={styles.itemTitle}>{question.text}</Text>
            <Text style={styles.itemMeta}>{[question.author_username, displayDate(question.created_at)].filter(Boolean).join(" · ")}</Text>
            {answer(question.answer)}
        </View>
    )

    function renderList() {
        const showReviews = activePanel === "reviews"
        const loading = showReviews ? reviewsLoading : questionLoading
        const error = showReviews ? reviewsError : questionError
        const success = showReviews ? reviewSubmitSuccess : questionSubmitSuccess
        return (
            <>
                <View style={[styles.actions, !showReviews && styles.actionsCentered]}>
                    {showReviews && reviewTotalCount > 0 ? (
                        <Pressable accessibilityRole="button" accessibilityLabel={`${t("product.reviewRatingsTitle")}, ${scoreFormat.format(reviewRatingAverage)}`}
                            onPress={() => setDetail({ kind: "ratings" })} style={({ pressed }) => [styles.action, styles.score, pressed && styles.pressed]}>
                            <Svg width={17} height={17} viewBox="0 0 24 24" accessible={false}><Path d={REVIEW_STAR_PATH} fill={starColor} /></Svg>
                            <Text style={styles.scoreText}>{scoreFormat.format(reviewRatingAverage)}</Text>
                            <Icon name="next" color={palette.stateText} size={12} />
                        </Pressable>
                    ) : showReviews ? <View /> : null}
                    {showReviews ? textAction(t("product.writeReview"), () => setDetail({ kind: "review" }))
                        : textAction(t("product.askQuestion"), () => setDetail({ kind: "question" }))}
                </View>
                <ScrollView key={activePanel} style={styles.list} contentContainerStyle={styles.listContent} nestedScrollEnabled keyboardShouldPersistTaps="handled">
                    {success ? <Text accessibilityLiveRegion="polite" style={[styles.message, styles.notice]}>
                        {t(showReviews ? "product.reviewModerationNotice" : "product.questionModerationNotice")}
                    </Text> : null}
                    {loading ? <Text style={styles.message}>{t(showReviews ? "product.reviewsLoading" : "product.questionsLoading")}</Text> : null}
                    {error ? <Text accessibilityRole="alert" style={[styles.message, styles.error]}>{error}</Text> : null}
                    {!loading && !error ? (
                        showReviews
                            ? reviews.length ? reviews.map(renderReview) : <Text style={styles.message}>{t("product.reviewsEmpty")}</Text>
                            : questions.length ? questions.map(renderQuestion) : <Text style={styles.message}>{t("product.questionsEmpty")}</Text>
                    ) : null}
                </ScrollView>
            </>
        )
    }

    function renderReviewForm() {
        if (!reviewReady) {
            return (
                <View style={styles.composer}>
                    {backButton()}
                    <ScrollView nestedScrollEnabled>
                        <Text style={styles.message}>{t(reviewEligibilityLoading ? "product.reviewEligibilityLoading" : "product.reviewRequiresPurchase")}</Text>
                    </ScrollView>
                </View>
            )
        }
        return (
            <View style={styles.composer}>
                <View style={styles.reviewToolbar}>
                    {backButton()}
                    <View style={styles.ratingPicker} accessibilityLabel={t("product.reviewChooseRating")}>
                        {ratings.map(rating => (
                            <Pressable key={rating} accessibilityRole="button" accessibilityLabel={countFormat.format(rating)}
                                accessibilityState={{ selected: draftReviewValue === rating, disabled: reviewsSubmitting }}
                                disabled={reviewsSubmitting} onPress={() => setDraftReviewValue(rating)}
                                style={({ pressed }) => [styles.ratingOption, pressed && styles.pressed]}>
                                <Svg width="85%" height={23} viewBox="0 0 24 24" accessible={false}>
                                    <Path d={REVIEW_STAR_PATH} fill={rating <= draftReviewValue ? starColor : palette.border} />
                                </Svg>
                            </Pressable>
                        ))}
                    </View>
                    {textAction(t("product.reviewPhotoShort"), () => void selectPhotos(),
                        pickingPhoto || reviewsSubmitting || draftReviewAttachments.length >= photoLimit, t("product.reviewAddPhoto"))}
                    {sendButton(styles.sendReview, t(reviewsSubmitting ? "product.reviewSubmitLoading" : "product.reviewSubmit"),
                        submitReview, reviewsSubmitting || pickingPhoto, reviewsSubmitting)}
                </View>
                <View style={styles.editor}>
                    <TextInput accessibilityLabel={t("product.reviewTextPlaceholder")} editable={!reviewsSubmitting} maxLength={1000} multiline
                        onChangeText={setDraftReviewText} placeholder={t("product.reviewTextPlaceholder")}
                        placeholderTextColor={palette.mutedText} style={styles.input} value={draftReviewText} />
                    <Pressable accessibilityRole="switch" aria-checked={hideSenderName} accessibilityLabel={t("product.reviewHideName")} accessibilityHint={t("product.reviewHideNameHint")}
                        accessibilityState={{ checked: hideSenderName, disabled: reviewsSubmitting }} disabled={reviewsSubmitting}
                        onPress={() => setHideSenderName(current => !current)}
                        style={({ pressed }) => [styles.iconButton, styles.privacy, pressed && styles.pressed]}>
                        <Icon name={hideSenderName ? "private" : "privacy"} color={hideSenderName ? accent : palette.stateText} />
                    </Pressable>
                </View>
                {draftReviewAttachments.length ? (
                    <View style={styles.photoRow}>
                        {draftReviewAttachments.map((attachment, index) => (
                            <Pressable key={`${attachment.uri}-${index}`} accessibilityRole="button" accessibilityLabel={`${t("product.reviewRemovePhoto")} ${countFormat.format(index + 1)}`}
                                disabled={reviewsSubmitting} onPress={() => setDraftReviewAttachments(current => current.filter((_, item) => item !== index))}
                                style={styles.photoThumb}>
                                <Image source={{ uri: attachment.uri }} style={styles.thumbImage} resizeMode="cover" />
                                <View style={styles.removePhoto}><Icon name="close" color={palette.text} size={11} /></View>
                            </Pressable>
                        ))}
                    </View>
                ) : null}
                {editorError(reviewSubmitError)}
            </View>
        )
    }

    function renderQuestionForm() {
        return (
            <View style={styles.composer}>
                <View style={styles.editor}>
                    <TextInput accessibilityLabel={t("product.questionTextPlaceholder")} editable={!questionSubmitting} maxLength={2000} multiline
                        onChangeText={setDraftQuestionText} placeholder={t("product.questionTextPlaceholder")}
                        placeholderTextColor={palette.mutedText} style={styles.input} value={draftQuestionText} />
                    {sendButton(styles.sendQuestion, t(questionSubmitting ? "product.questionSubmitLoading" : "product.questionSubmit"),
                        submitQuestion, questionSubmitting || !questionReady, questionSubmitting)}
                </View>
                {editorError(questionSubmitError)}
            </View>
        )
    }

    function renderRatings() {
        return (
            <>
                <View style={styles.detailHeader}>
                    {backButton()}
                    <Text numberOfLines={1} style={styles.detailTitle}>{t("product.reviewRatingsTitle")}</Text>
                </View>
                <ScrollView nestedScrollEnabled contentContainerStyle={styles.distribution}>
                    {reviewsLoading ? <Text style={styles.message}>{t("product.reviewsLoading")}</Text> : null}
                    {reviewsError ? <Text accessibilityRole="alert" style={[styles.message, styles.error]}>{reviewsError}</Text> : null}
                    {!reviewsLoading && !reviewsError && reviews.length > 0 ? (
                        <>
                            {reviews.length < reviewTotalCount ? <Text style={styles.itemMeta}>{t("product.reviewShownRatings")}</Text> : null}
                            {[...ratings].reverse().map(rating => {
                                const count = reviews.filter(review => review.value === rating).length
                                return (
                                    <View key={rating} style={styles.distributionRow}>
                                        <Text style={styles.distributionLabel}>{countFormat.format(rating)} ★</Text>
                                        <View style={styles.distributionTrack}><View style={[styles.distributionFill, { width: `${count / reviews.length * 100}%` }]} /></View>
                                        <Text style={styles.distributionCount}>{countFormat.format(count)}</Text>
                                    </View>
                                )
                            })}
                        </>
                    ) : null}
                    {!reviewsLoading && !reviewsError && !reviews.length ? <Text style={styles.message}>{t("product.reviewsEmpty")}</Text> : null}
                </ScrollView>
            </>
        )
    }

    const body = activePanel === "questions"
        ? isQuestionForm ? renderQuestionForm() : renderList()
        : detail?.kind === "review" ? renderReviewForm()
            : detail?.kind === "ratings" ? renderRatings()
                : detail?.kind === "photo" ? (
                    <View style={styles.composer}>
                        {backButton()}
                        <Image accessibilityLabel={t("product.reviewViewPhoto")} source={{ uri: detail.uri }} resizeMode="contain" style={styles.photoPreview} />
                    </View>
                ) : renderList()

    return (
        <View testID="product-feedback-card" style={styles.card}>
            <View style={styles.navigation}>
                <View accessibilityRole="tablist" testID="product-feedback-tabs" style={styles.tabs}>
                    {(["reviews", "questions"] as const).map(panel => {
                        const selected = activePanel === panel
                        const title = t(panel === "reviews" ? "product.reviewsTitle" : "product.feedbackQuestionsTab")
                        const count = countFormat.format(panel === "reviews" ? reviewTotalCount : questionTotalCount)
                        return (
                            <Pressable key={panel} testID={`product-feedback-tab-${panel}`} accessibilityRole="tab" accessibilityLabel={`${title}, ${count}`}
                                accessibilityState={{ selected }} aria-selected={selected} onPress={() => {
                                    if (selected) return
                                    showList()
                                    onChangePanel(panel)
                                }}
                                style={({ pressed }) => [styles.tab, selected && styles.tabActive, pressed && styles.pressed]}>
                                <Text numberOfLines={1} adjustsFontSizeToFit minimumFontScale={0.75}
                                    style={[styles.tabText, panel === "questions" && styles.questionTabText, selected && styles.tabTextActive]}>
                                    {title} <Text style={styles.tabCount}>{count}</Text>
                                </Text>
                            </Pressable>
                        )
                    })}
                </View>
                {isQuestionForm ? backButton(styles.questionBack) : null}
            </View>
            <View testID="product-feedback-body" style={styles.body}>{body}</View>
        </View>
    )
}
