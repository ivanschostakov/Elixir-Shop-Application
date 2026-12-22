import * as Clipboard from "expo-clipboard"
import { useCallback, useEffect, useMemo, useState } from "react"
import { Alert, Share } from "react-native"

import { getProductRoute } from "@/constants/routes"
import { AUTH_REQUIRED_PROMPTED_ERROR } from "@/hooks/products/use-product-favourite"
import {
    getRememberedProductVariantSelection,
    setRememberedProductVariantSelection,
} from "@/hooks/products/product-variant-selection-store"
import type { TranslationFn } from "@/providers/language-provider.types"
import {
    DEFAULT_PRODUCT_INFO_TAB,
} from "@/screens/product/product-screen.constants"
import type {
    ProductFeedbackPanelKey,
    ProductInfoTabKey,
} from "@/screens/product/product-screen.types"
import { getPreferredVariantId } from "@/screens/product/product-screen.utils"
import type { ProductWithVariantsRead } from "@/types/product"

type UseProductScreenActionsParams = {
    favouriteError: string | null
    isFavourite: boolean
    productId: number
    productName?: string
    t: TranslationFn
    toggleFavourite: () => Promise<boolean>
}

export function useSelectedProductVariant(
    product: ProductWithVariantsRead | null | undefined,
    preferredVariantId?: number,
) {
    const [selectedVariantId, setSelectedVariantId] = useState<number | null>(null)

    useEffect(() => {
        if (!product) {
            setSelectedVariantId(null)
            return
        }

        const preferredVariant =
            Number.isInteger(preferredVariantId)
                ? product.variants.find((variant) => variant.id === preferredVariantId && variant.stock > 0) ?? null
                : null

        const rememberedVariantId = getRememberedProductVariantSelection(product.id)?.variantId
        const nextVariantId = preferredVariant?.id ?? getPreferredVariantId(product.variants, rememberedVariantId)

        setSelectedVariantId(nextVariantId)
    }, [preferredVariantId, product])

    useEffect(() => {
        if (!product) {
            return
        }

        const nextVariant = product.variants.find((variant) => variant.id === selectedVariantId) ?? null

        if (!nextVariant) {
            setRememberedProductVariantSelection(product.id, null)
            return
        }

        setRememberedProductVariantSelection(product.id, {
            stock: nextVariant.stock,
            variantId: nextVariant.id,
        })
    }, [product, selectedVariantId])

    const selectedVariant =
        product?.variants.find((variant) => variant.id === selectedVariantId) ?? product?.variants[0] ?? null

    const handleVariantSelect = useCallback(
        (variantId: number | null) => {
            if (!product || variantId === null) {
                setSelectedVariantId(variantId)
                return
            }

            const nextVariant = product.variants.find((variant) => variant.id === variantId)

            if (!nextVariant || nextVariant.stock === 0) {
                return
            }

            setSelectedVariantId(variantId)
        },
        [product],
    )

    return {
        handleVariantSelect,
        selectedVariant,
        selectedVariantId,
    }
}

export function useProductInfoTabs(productId: number | null) {
    const [activeInfoTab, setActiveInfoTab] = useState<ProductInfoTabKey>(DEFAULT_PRODUCT_INFO_TAB)

    useEffect(() => {
        setActiveInfoTab(DEFAULT_PRODUCT_INFO_TAB)
    }, [productId])

    const handleInfoTabChange = useCallback((tabKey: ProductInfoTabKey) => {
        setActiveInfoTab((currentTabKey) => (currentTabKey === tabKey ? currentTabKey : tabKey))
    }, [])

    return {
        activeInfoTab,
        handleInfoTabChange,
    }
}

export function useProductFeedbackPanels(productId: number | null) {
    const [activeFeedbackPanel, setActiveFeedbackPanel] = useState<ProductFeedbackPanelKey>("questions")

    useEffect(() => {
        setActiveFeedbackPanel("questions")
    }, [productId])

    const handleFeedbackPanelChange = useCallback((panel: ProductFeedbackPanelKey) => {
        setActiveFeedbackPanel((currentPanel) => currentPanel === panel ? currentPanel : panel)
    }, [])

    return {
        activeFeedbackPanel,
        handleFeedbackPanelChange,
    }
}

export function useProductScreenActions({
    favouriteError,
    isFavourite,
    productId,
    productName,
    t,
    toggleFavourite,
}: UseProductScreenActionsParams) {
    const productShareUrl = useMemo(() => productName
        ? "https://elixirpeptide.ru/catalog/search.php?q=" + encodeURIComponent(productName)
        : "https://elixirpeptide.ru/catalog/", [productName])
    const appLink = "elixirpeptide://" + String(getProductRoute(productId))

    const handleBookmarkToggle = useCallback(async () => {
        try {
            const nextIsFavourite = await toggleFavourite()
            Alert.alert(nextIsFavourite ? t("product.favoriteAdded") : t("product.favoriteRemoved"))
        } catch (bookmarkError) {
            if (bookmarkError instanceof Error && bookmarkError.message === AUTH_REQUIRED_PROMPTED_ERROR) {
                return
            }

            Alert.alert(
                bookmarkError instanceof Error
                    ? bookmarkError.message
                    : favouriteError ?? t("product.favoriteUpdateFailed"),
            )
        }
    }, [favouriteError, t, toggleFavourite])

    const handleBookmarkPress = useCallback(async () => {
        if (!isFavourite) {
            await handleBookmarkToggle()
            return
        }

        const { showRemoveFavouriteConfirmation } = await import("@/utils/favorites/show-remove-favourite-confirmation")

        showRemoveFavouriteConfirmation(t, () => {
            void handleBookmarkToggle()
        })
    }, [handleBookmarkToggle, isFavourite, t])

    const handleSharePress = useCallback(async () => {
        try {
            await Share.share({
                message: `${t("product.shareMessage")}\n${productShareUrl}\n${appLink}`,
                title: t("route.product"),
                url: productShareUrl,
            })
        } catch (shareError) {
            Alert.alert(
                t("product.shareFailedTitle"),
                shareError instanceof Error ? shareError.message : t("product.shareFailedMessage"),
            )
        }
    }, [appLink, productShareUrl, t])

    const handleCopyShareLink = useCallback(async () => {
        await Clipboard.setStringAsync(productShareUrl)
        return productShareUrl
    }, [productShareUrl])

    return {
        handleBookmarkPress,
        handleCopyShareLink,
        handleSharePress,
        productShareUrl,
    }
}
