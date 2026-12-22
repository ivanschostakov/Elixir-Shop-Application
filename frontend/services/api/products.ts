import { ENDPOINTS } from "@/services/api/constants"
import { apiDelete, apiGet, apiPatch, apiPost, apiPostMultipart } from "@/services/api/client"
import type {
    ProductCreate,
    ProductQuestionCreate,
    ProductQuestionListRead,
    ProductQuestionRead,
    ProductReviewCreate,
    ProductReviewEligibilityRead,
    ProductReviewRead,
    ProductUpdate,
    ProductWithVariantsRead,
} from "@/types/product"

export type ProductApiSort =
    | "newest"
    | "name_asc"
    | "name_desc"
    | "price_asc"
    | "price_desc"

export type GetProductsOptions = {
    categoryId?: number
    q?: string
    minPriority?: number
    newOnly?: boolean
    limit?: number
    offset?: number
    sort?: ProductApiSort
}

export type GetSimilarProductsOptions = {
    limit?: number
    offset?: number
}

export type GetProductReviewsOptions = {
    limit?: number
    offset?: number
}

export type GetProductQuestionsOptions = {
    limit?: number
    offset?: number
}

export function getProducts({
    categoryId,
    q,
    minPriority,
    newOnly,
    limit,
    offset,
    sort,
}: GetProductsOptions = {}): Promise<ProductWithVariantsRead[]> {
    return apiGet<ProductWithVariantsRead[]>(ENDPOINTS.PRODUCTS, {
        category_id: categoryId,
        q,
        min_priority: minPriority,
        new_only: newOnly,
        limit,
        offset,
        sort,
    })
}

export function getProduct(productId: number): Promise<ProductWithVariantsRead> {
    return apiGet<ProductWithVariantsRead>(`${ENDPOINTS.PRODUCTS}/${productId}`)
}

export function getSimilarProducts(
    productId: number,
    { limit, offset }: GetSimilarProductsOptions = {},
): Promise<ProductWithVariantsRead[]> {
    return apiGet<ProductWithVariantsRead[]>(`${ENDPOINTS.PRODUCTS}/${productId}/similar`, {
        limit,
        offset,
    })
}

export function getProductReviews(
    productId: number,
    { limit, offset }: GetProductReviewsOptions = {},
): Promise<ProductReviewRead[]> {
    return apiGet<ProductReviewRead[]>(`${ENDPOINTS.PRODUCTS}/${productId}/reviews`, {
        limit,
        offset,
    })
}

export function createProductReview(
    productId: number,
    data: ProductReviewCreate,
): Promise<ProductReviewRead> {
    const formData = new FormData()
    formData.append("value", String(data.value))
    if (typeof data.text === "string") {
        formData.append("text", data.text)
    }
    formData.append("hide_sender_name", String(Boolean(data.hide_sender_name)))

    for (const attachment of data.attachments ?? []) {
        const name = attachment.fileName ?? "review-image.jpg"
        if (attachment.file) {
            formData.append("attachments", attachment.file, name)
            continue
        }
        formData.append(
            "attachments",
            {
                uri: attachment.uri,
                name,
                type: attachment.mimeType ?? "image/jpeg",
            } as unknown as Blob,
        )
    }

    return apiPostMultipart<ProductReviewRead>(`${ENDPOINTS.PRODUCTS}/${productId}/reviews`, formData)
}

export function getProductQuestions(
    productId: number,
    { limit, offset }: GetProductQuestionsOptions = {},
): Promise<ProductQuestionListRead> {
    return apiGet<ProductQuestionListRead>(`${ENDPOINTS.PRODUCTS}/${productId}/questions`, {
        limit,
        offset,
    })
}

export function createProductQuestion(
    productId: number,
    data: ProductQuestionCreate,
): Promise<ProductQuestionRead> {
    return apiPost<ProductQuestionRead, ProductQuestionCreate>(
        `${ENDPOINTS.PRODUCTS}/${productId}/questions`,
        data,
    )
}

export function getProductReviewEligibility(productId: number): Promise<ProductReviewEligibilityRead> {
    return apiGet<ProductReviewEligibilityRead>(`${ENDPOINTS.PRODUCTS}/${productId}/reviews/eligibility`)
}

export function createProduct(data: ProductCreate): Promise<ProductWithVariantsRead> {
    return apiPost<ProductWithVariantsRead, ProductCreate>(ENDPOINTS.PRODUCTS, data)
}

export function updateProduct(productId: number, data: ProductUpdate): Promise<ProductWithVariantsRead> {
    return apiPatch<ProductWithVariantsRead, ProductUpdate>(`${ENDPOINTS.PRODUCTS}/${productId}`, data)
}

export function deleteProduct(productId: number): Promise<void> {
    return apiDelete(`${ENDPOINTS.PRODUCTS}/${productId}`)
}
