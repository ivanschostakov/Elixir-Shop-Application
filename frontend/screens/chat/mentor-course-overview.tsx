import { useState, type ReactNode } from "react"
import { Image, Pressable, StyleSheet, View } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import type { CourseCatalogProduct, CourseProgram, PlanData } from "@/services/api/companion"
import { courseDayLabel, courseRangeLabel } from "./mentor-course-data"
import { CourseIconButton, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorQuestionIcon } from "./mentor-question-icon"

export const courseIntakeRowHeight = 70
const programRowHeight = 89
const pageControlHeight = 44

export function CoursePages<T>({ items, rowHeight, render }: {
    items: T[]; rowHeight: number; render: (item: T) => ReactNode
}) {
    const [height, setHeight] = useState(0)
    const [page, setPage] = useState(0)
    const fullHeight = items.length * rowHeight
    const perPage = fullHeight <= height ? Math.max(1, items.length) : Math.max(1, Math.floor((height - pageControlHeight) / rowHeight))
    const pages = Math.ceil(items.length / perPage)
    const current = Math.min(page, Math.max(0, pages - 1))
    return <View style={styles.pages} onLayout={event => setHeight(Math.floor(event.nativeEvent.layout.height))}>
        {!!height && items.slice(current * perPage, (current + 1) * perPage).map(render)}
        {!!height && pages > 1 && <View style={[courseLayout.split, styles.pager]}>
            <CourseIconButton icon="back" label={mt("Предыдущая страница")} disabled={current === 0} onPress={() => setPage(current - 1)} />
            <CourseText type="muted">{mt("{0} из {1}", [current + 1, pages])}</CourseText>
            <CourseIconButton icon="chevronRight" label={mt("Следующая страница")} disabled={current === pages - 1} onPress={() => setPage(current + 1)} />
        </View>}
    </View>
}

function dateRange(stages: PlanData["items"][number]["stages"]) {
    if (!stages.length) return null
    const starts = stages.map(stage => stage.start_date).sort()
    const ends = stages.map(stage => stage.end_date).sort()
    const end = ends[ends.length - 1]
    return starts[0] === end ? courseDayLabel(end) : courseRangeLabel(starts[0], end)
}

function programItems(program: CourseProgram, plan: PlanData | undefined, products: CourseCatalogProduct[], variantProducts: Record<string, number>) {
    const byId = new Map(products.map(product => [product.id, product]))
    const purposes = new Map(program.presentation?.purposes.map(item => [item.product_id, item.purpose]))
    const linked = new Set<number>()
    const scheduled = (plan?.items ?? []).filter(item => item.stages.some(stage => stage.unit !== "event")).map((item, index) => {
        const productId = item.variant_id == null ? undefined : variantProducts[item.variant_id]
        const product = productId === undefined ? undefined : byId.get(productId)
        if (productId !== undefined) linked.add(productId)
        return {
            key: "plan-" + index, name: product?.name ?? item.name, product,
            period: dateRange(item.stages), purpose: item.purpose?.trim() || (productId !== undefined ? purposes.get(productId) : null),
        }
    })
    return [...scheduled, ...(program.catalog_plan?.products ?? []).filter(item => !linked.has(item.product_id)).map(item => {
        const product = byId.get(item.product_id)
        return {
            key: "product-" + item.product_id, name: product?.name ?? mt("Товар №{0}", [item.product_id]), product,
            period: null, purpose: purposes.get(item.product_id),
        }
    })]
}

export function CourseOverview({ program, plan, products, variantProducts, onProduct, onDescription, full = false }: {
    program: CourseProgram; plan?: PlanData; products: CourseCatalogProduct[]; variantProducts: Record<string, number>;
    onProduct: (product: CourseCatalogProduct) => void; onDescription?: () => void; full?: boolean
}) {
    const c = useCourseColors()
    const period = dateRange(plan?.items.flatMap(item => item.stages) ?? [])
        ?? (program.started_on ? courseDayLabel(program.started_on) : null)
    const description = program.presentation?.description?.trim() || program.answers.goal.trim()
    const items = programItems(program, plan, products, variantProducts)
    const render = (item: ReturnType<typeof programItems>[number]) => {
        const product = item.product
        const canOpen = !!product && product.can_open !== false
        const row = <>
            {!!product?.image_url && <Image source={{ uri: product.image_url }} style={styles.thumbnail} />}
            <View style={courseLayout.flex}>
                <CourseText type="heading" numberOfLines={full ? undefined : 1}>{item.name}</CourseText>
                <CourseText type="muted" numberOfLines={full ? undefined : 2}>{item.purpose || mt("Цель применения не указана")}</CourseText>
                {!!item.period && <CourseText type="muted" numberOfLines={1}>{item.period}</CourseText>}
            </View>
            {canOpen && <MentorQuestionIcon name="chevronRight" color={c.accent} size={18} />}
        </>
        const style = [styles.programRow, full && styles.fullRow, { borderColor: c.border }]
        return canOpen ? <Pressable key={item.key} accessibilityRole="button" onPress={() => onProduct(product)} style={style}>{row}</Pressable>
            : <View key={item.key} style={style}>{row}</View>
    }
    return <>
        <CourseText type="title" numberOfLines={full ? undefined : 2}>{plan?.name || program.title}</CourseText>
        {!!period && <CourseText type="muted">{period}</CourseText>}
        {!!description && (full ? <>
            <CourseText type="heading">{mt("Описание")}</CourseText><CourseText>{description}</CourseText>
        </> : <Pressable accessibilityRole="button" onPress={onDescription} style={styles.description}>
            <View style={courseLayout.split}>
                <CourseText type="heading">{mt("Описание")}</CourseText>
                <MentorQuestionIcon name="chevronRight" color={c.accent} size={18} />
            </View>
            <CourseText type="muted" numberOfLines={2}>{description}</CourseText>
        </Pressable>)}
        <CourseText type="heading">{mt("Состав и цели")}</CourseText>
        {!items.length ? <CourseText type="muted">{mt("В программу пока не добавлены позиции.")}</CourseText>
            : full ? items.map(render) : <CoursePages items={items} rowHeight={programRowHeight} render={render} />}
    </>
}

const styles = StyleSheet.create({
    pages: { flex: 1, minHeight: 0 },
    pager: { height: pageControlHeight },
    description: { gap: 3 },
    programRow: { height: programRowHeight, flexDirection: "row", alignItems: "center", borderBottomWidth: StyleSheet.hairlineWidth, gap: 10 },
    fullRow: { height: "auto", minHeight: programRowHeight, paddingVertical: 7 },
    thumbnail: { height: 58, width: 48, borderRadius: 8, resizeMode: "contain" },
})
