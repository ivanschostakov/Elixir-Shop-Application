export type ProductRead = {
    id: number
    system_id: string
    sku: string
    name: string
    description: string | null
    usage: string | null
    expiration: string | null
    priority: number
    in_stock: boolean
    archived: boolean
    is_new_manual: boolean
    is_new: boolean
    discount_percent: string
    catalog_discount_percent: string
    rating_avg: number
    rating_count: number
    image_url: string
    created_at: string
    updated_at: string
}

export type ProductVariantRead = {
    id: number
    system_id: string
    image_url: string
    sku: string | null
    name: string
    stock: number
    archived: boolean
    price: string
    original_price: string | null
    discounted_price: string | null
    discount_percent: string
    catalog_discount_percent: string
    personal_discount_percent: string
    created_at: string
    updated_at: string
}

export type ProductWithVariantsRead = ProductRead & {
    variants: ProductVariantRead[]
    certificates: ProductCertificateRead[]
}

export type ProductCertificateRead = {
    id: number
    title: string
    original_name: string | null
    content_type: string | null
    size_bytes: number
    url: string
}

export type ProductReviewRead = {
    id: number
    author_username: string
    is_anonymous: boolean
    product_id: number
    value: number
    text: string | null
    answer: string | null
    attachments: ProductReviewAttachmentRead[]
    likes: number
    dislikes: number
    moderated: boolean
    created_at: string
    updated_at: string
}

export type ProductReviewAttachmentRead = {
    id: number
    image_url: string
    created_at: string
    updated_at: string
}

export type UploadableReviewAttachment = {
    uri: string
    fileName?: string | null
    mimeType?: string | null
    file?: File
}

export type ProductReviewCreate = {
    value: number
    text?: string | null
    attachments?: UploadableReviewAttachment[]
    hide_sender_name?: boolean
}

export type ProductReviewEligibilityRead = {
    can_review: boolean
}

export type ProductQuestionRead = {
    id: number
    author_username: string
    product_id: number
    text: string
    answer: string | null
    created_at: string
    updated_at: string
}

export type ProductQuestionListRead = {
    items: ProductQuestionRead[]
    total: number
}

export type ProductQuestionCreate = {
    text: string
}

export type ProductCreate = {
    system_id?: string | null
    sku: string
    name: string
    description?: string | null
    usage?: string | null
    expiration?: string | null
    archived?: boolean
    priority?: number
}

export type ProductUpdate = {
    system_id?: string | null
    sku?: string | null
    name?: string | null
    description?: string | null
    usage?: string | null
    expiration?: string | null
    archived?: boolean | null
    priority?: number | null
}
