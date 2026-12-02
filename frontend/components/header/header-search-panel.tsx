import { useEffect } from "react"
import {
    ActivityIndicator,
    Image,
    KeyboardAvoidingView,
    Modal,
    Platform,
    Pressable,
    ScrollView,
    Text,
    TextInput,
    View,
} from "react-native"
import { useRouter } from "expo-router"
import { SEARCH_BACKDROP_BLUR_INTENSITY } from "@/components/header/app-header.constants"
import { AppBlurSurface } from "@/components/platform/app-blur-surface"

import { getProductContentSubtitle } from "@/components/content/product-content"
import type { HeaderSearchPanelProps } from "@/components/header/header-search-panel.types"
import { getProductRoute, ROUTES } from "@/constants/routes"
import { useProductSearch } from "@/hooks/products/use-product-search"
import { useTheme } from "@/providers/theme-provider"

export function HeaderSearchPanel({
    anchor,
    initialQuery,
    leftSlot,
    onClose,
    pathname,
    rightSlot,
    styles,
    t,
    visible,
}: HeaderSearchPanelProps) {
    const { isDark, palette } = useTheme()
    const router = useRouter()
    const { clearSearch, error, loading, products, query, setQuery } = useProductSearch(visible)
    const hasSearchQuery = query.trim().length > 0

    useEffect(() => {
        if (!visible) {
            clearSearch()
        }
    }, [clearSearch, visible])

    useEffect(() => {
        if (!visible) {
            return
        }

        const nextQuery = (initialQuery ?? "").trim()
        if (!nextQuery) {
            return
        }

        setQuery(nextQuery)
    }, [initialQuery, setQuery, visible])

    if (!visible) {
        return null
    }

    const searchContent = (
        <>
            <View style={[styles.searchInputContainer, styles.searchInputContainerConnected]}>
                <TextInput
                    accessibilityLabel={t("nav.search")}
                    autoCapitalize="none"
                    autoCorrect={false}
                    autoFocus
                    onChangeText={setQuery}
                    placeholder={
                        pathname === ROUTES.discover
                            ? t("discover.searchPlaceholder")
                            : t("home.searchInputPlaceholder")
                    }
                    placeholderTextColor={palette.mutedText}
                    returnKeyType="search"
                    style={styles.searchInput}
                    value={query}
                />
                {loading ? <ActivityIndicator color={palette.primary} size="small" /> : null}
            </View>

            <View style={[styles.searchResultsCard, styles.searchResultsCardConnected]}>
                {!hasSearchQuery ? (
                    <View style={styles.searchStateRow}>
                        <Text style={styles.searchStateText}>{t("home.searchEmptyQueryMessage")}</Text>
                    </View>
                ) : loading ? (
                    <View style={styles.searchStateRow}>
                        <Text style={styles.searchStateText}>{t("home.searchLoadingMessage")}</Text>
                    </View>
                ) : error ? (
                    <View style={styles.searchStateRow}>
                        <Text style={[styles.searchStateText, styles.searchErrorText]}>{error}</Text>
                    </View>
                ) : products.length ? (
                    <ScrollView
                        keyboardShouldPersistTaps="handled"
                        nestedScrollEnabled
                        showsVerticalScrollIndicator={false}
                        style={styles.searchResultsScroll}
                    >
                        {products.map((product, index) => (
                            <View key={product.id}>
                                <Pressable
                                    accessibilityLabel={product.name}
                                    accessibilityRole="button"
                                    onPress={() => {
                                        onClose()
                                        clearSearch()
                                        router.push(getProductRoute(product.id))
                                    }}
                                    style={({ pressed }) => [
                                        styles.searchResultItem,
                                        pressed && styles.searchResultItemPressed,
                                    ]}
                                >
                                    {product.image_url ? (
                                        <Image
                                            source={{ uri: product.image_url }}
                                            style={styles.searchResultThumb}
                                            resizeMode="cover"
                                        />
                                    ) : (
                                        <View
                                            style={[
                                                styles.searchResultThumb,
                                                styles.searchResultThumbPlaceholder,
                                            ]}
                                        />
                                    )}

                                    <View style={styles.searchResultText}>
                                        <Text numberOfLines={1} style={styles.searchResultTitle}>
                                            {product.name}
                                        </Text>
                                        <Text numberOfLines={1} style={styles.searchResultSubtitle}>
                                            {getProductContentSubtitle(product)}
                                        </Text>
                                    </View>
                                </Pressable>

                                {index < products.length - 1 ? (
                                    <View style={styles.searchResultDivider} />
                                ) : null}
                            </View>
                        ))}
                    </ScrollView>
                ) : (
                    <View style={styles.searchStateRow}>
                        <Text style={styles.searchStateText}>{t("home.searchNoResultsMessage")}</Text>
                    </View>
                )}
            </View>
        </>
    )

    // Keep the compact header layout, but give the dropdown a full-screen native
    // parent: overflow out of the 34pt header cannot reliably receive touches.
    return (
        <Modal transparent animationType="none" statusBarTranslucent navigationBarTranslucent onRequestClose={onClose}>
            <Pressable
                accessibilityLabel={t("nav.closeSearch")}
                accessibilityRole="button"
                onPress={onClose}
                style={styles.searchBackdrop}
            >
                <AppBlurSurface
                    intensity={SEARCH_BACKDROP_BLUR_INTENSITY}
                    pointerEvents="none"
                    style={styles.searchBackdropBlur}
                    tint={isDark ? "dark" : "light"}
                />
            </Pressable>
            <KeyboardAvoidingView
                behavior={Platform.OS === "ios" ? "padding" : undefined}
                pointerEvents="box-none"
                style={styles.searchOverlay}
            >
                <View pointerEvents="box-none" style={styles.searchOverlay}>
                    <View
                        onAccessibilityEscape={onClose}
                        pointerEvents="box-none"
                        style={[styles.searchAnchor, { left: anchor.x, top: anchor.y, width: anchor.width }]}
                    >
                        <View style={styles.leftSlot}>{leftSlot}</View>
                        <View style={styles.searchColumn}>{searchContent}</View>
                        <View style={styles.rightSlot}>{rightSlot}</View>
                    </View>
                </View>
            </KeyboardAvoidingView>
        </Modal>
    )
}
