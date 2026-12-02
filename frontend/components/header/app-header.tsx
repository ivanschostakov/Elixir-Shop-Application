import { useCallback, useEffect, useRef, useState } from "react"
import { Alert, Animated, Pressable, Text, View, useWindowDimensions } from "react-native"
import { useLocalSearchParams, useRouter } from "expo-router"
import { Path, Svg } from "react-native-svg"

import { ContentTabBar } from "@/components/content/content-tab-bar"
import { HeaderMenu } from "@/components/header/header-menu"
import { HeaderSearchPanel } from "@/components/header/header-search-panel"
import type { HeaderSearchAnchor } from "@/components/header/header-search-panel.types"
import type { AppHeaderProps } from "@/components/header/app-header.types"
import {
    BACK_ARROW_PATH,
    CLEAR_ICON_PATH,
    CLOSE_ICON_PATH,
    SEARCH_ICON_PATH,
} from "@/components/header/app-header.constants"
import { getHeaderStyles } from "@/components/header/app-header.styles"
import { ROUTES, isPrimaryAppRoute } from "@/constants/routes"
import { useEntranceAnimation } from "@/hooks/animation/use-entrance-animation"
import { useAppSafeAreaInsets } from "@/hooks/use-app-safe-area-insets"
import { useBasket } from "@/hooks/basket/use-basket"
import { useBasketMutations } from "@/hooks/basket/use-basket-mutations"
import { useContentTabs } from "@/hooks/navigation/use-content-tabs"
import { useAuth } from "@/providers/auth-provider"
import { useLanguage } from "@/providers/language-provider"
import { useTheme } from "@/providers/theme-provider"

export default function AppHeader({ template, pathname }: AppHeaderProps) {
    const params = useLocalSearchParams<{ q?: string | string[] }>()
    const router = useRouter()
    const topInset = useAppSafeAreaInsets().top
    const { width: windowWidth, height: windowHeight } = useWindowDimensions()
    const { accentPalette, palette, themeName, toggleTheme } = useTheme()
    const styles = getHeaderStyles(topInset, palette)
    const { isAuthenticated, signOut } = useAuth()
    const { basket } = useBasket()
    const { clear, error: basketError, updating: basketUpdating } = useBasketMutations()
    const { language, setLanguage, t } = useLanguage()
    const { tabs } = useContentTabs(pathname, {
        products: t("common.products"),
    })
    const entranceStyle = useEntranceAnimation({ translateY: -6 })
    const [isMenuOpen, setIsMenuOpen] = useState(false)
    const [isSearchMode, setIsSearchMode] = useState(false)
    const [searchAnchor, setSearchAnchor] = useState<HeaderSearchAnchor | null>(null)
    const headerRowRef = useRef<View>(null)
    const autoOpenedQueryRef = useRef<string | null>(null)
    const headerVariant = template.header
    const title = template.title ?? ""
    const showBackButton = !isPrimaryAppRoute(pathname)
    const canToggleSearch = headerVariant === "search" || (headerVariant === "tabs" && pathname === ROUTES.discover)
    const isBasketPage = pathname === ROUTES.basket
    const hasBasketItems = (basket?.items_count ?? 0) > 0
    const incomingQuery = (Array.isArray(params.q) ? params.q[0] : params.q)?.trim() ?? ""

    const measureSearchAnchor = useCallback((openSearch = false) => {
        headerRowRef.current?.measureInWindow((x, y, width) => {
            if (width <= 0) return

            setSearchAnchor({ x, y, width })
            if (openSearch) setIsSearchMode(true)
        })
    }, [])

    useEffect(() => {
        if (isSearchMode) measureSearchAnchor()
    }, [isSearchMode, measureSearchAnchor, topInset, windowWidth, windowHeight])

    useEffect(() => {
        setIsMenuOpen(false)
        setIsSearchMode(false)
    }, [pathname])

    useEffect(() => {
        if (!canToggleSearch) {
            setIsSearchMode(false)
        }
    }, [canToggleSearch])

    useEffect(() => {
        if (pathname !== ROUTES.discover || !canToggleSearch || !incomingQuery) {
            autoOpenedQueryRef.current = null
            return
        }

        if (autoOpenedQueryRef.current === incomingQuery) {
            return
        }

        autoOpenedQueryRef.current = incomingQuery
        measureSearchAnchor(true)
    }, [canToggleSearch, incomingQuery, measureSearchAnchor, pathname])

    const handleSearchToggle = () => {
        if (!canToggleSearch) {
            return
        }

        setIsMenuOpen(false)
        if (isSearchMode) {
            setIsSearchMode(false)
        } else {
            measureSearchAnchor(true)
        }
    }

    const handleClearBasket = () => {
        Alert.alert(
            t("cart.clearConfirmTitle"),
            t("cart.clearConfirmMessage"),
            [
                {
                    style: "cancel",
                    text: t("common.cancel"),
                },
                {
                    onPress: () => {
                        void clear().catch((error) => {
                            Alert.alert(
                                error instanceof Error ? error.message : basketError ?? t("cart.updateFailed"),
                            )
                        })
                    },
                    style: "destructive",
                    text: t("cart.clearCta"),
                },
            ],
        )
    }

    const renderLeftSlot = () => {
        if (template.slots?.headerLeft) {
            return template.slots.headerLeft
        }

        if (showBackButton) {
            return (
                <Pressable
                    accessibilityLabel={t("nav.back")}
                    accessibilityRole="button"
                    onPress={() => (router.canGoBack() ? router.back() : router.push(ROUTES.discover))}
                    style={({ pressed }) => [styles.sideButton, pressed && styles.sideButtonPressed]}
                    hitSlop={12}
                >
                    <Svg width={24} height={24} viewBox="0 0 24 24" fill="none">
                        <Path d={BACK_ARROW_PATH} fill={accentPalette.primary} />
                    </Svg>
                </Pressable>
            )
        }

        if (canToggleSearch) {
            return (
                <Pressable
                    accessibilityLabel={isSearchMode ? t("nav.closeSearch") : t("nav.search")}
                    accessibilityRole="button"
                    onPress={handleSearchToggle}
                    style={({ pressed }) => [styles.sideButton, pressed && styles.sideButtonPressed]}
                    hitSlop={12}
                >
                    <Svg width={24} height={24} viewBox="0 0 24 24" fill="none">
                        <Path d={isSearchMode ? CLOSE_ICON_PATH : SEARCH_ICON_PATH} fill={accentPalette.primary} />
                    </Svg>
                </Pressable>
            )
        }

        return <View style={styles.sideSlot} />
    }

    const renderDefaultRightSlot = () => {
        if (isBasketPage && hasBasketItems) {
            return (
                <Pressable
                    accessibilityLabel={t("cart.clearCta")}
                    accessibilityRole="button"
                    disabled={basketUpdating}
                    onPress={handleClearBasket}
                    style={({ pressed }) => [
                        styles.headerActionButton,
                        basketUpdating && styles.headerActionButtonDisabled,
                        pressed && styles.menuButtonPressed,
                    ]}
                    hitSlop={12}
                >
                    <Svg width={24} height={24} viewBox="0 0 24 24" fill="none">
                        <Path
                            d={CLEAR_ICON_PATH}
                            stroke={accentPalette.primary}
                            strokeWidth={2}
                            strokeLinecap="round"
                            strokeLinejoin="round"
                        />
                    </Svg>
                </Pressable>
            )
        }

        return (
            <HeaderMenu
                isOpen={isMenuOpen}
                isAuthenticated={isAuthenticated}
                onClose={() => setIsMenuOpen(false)}
                onOpenContacts={() => {
                    setIsMenuOpen(false)
                    router.push(ROUTES.contacts)
                }}
                onOpenPublicOffer={() => {
                    setIsMenuOpen(false)
                    router.push(ROUTES.publicOffer)
                }}
                onOpenPrivacy={() => {
                    setIsMenuOpen(false)
                    router.push(ROUTES.privacy)
                }}
                onOpenRequisites={() => {
                    setIsMenuOpen(false)
                    router.push(ROUTES.requisites)
                }}
                onSignIn={() => {
                    setIsMenuOpen(false)
                    router.push(ROUTES.login)
                }}
                onSignOut={signOut}
                onSetLanguage={setLanguage}
                onToggleTheme={toggleTheme}
                onToggle={() => setIsMenuOpen((currentValue) => !currentValue)}
                styles={styles}
                t={t}
                accentColor={accentPalette.primary}
                language={language}
                themeName={themeName}
            />
        )
    }

    const renderCenterSlot = () => {
        if (template.slots?.headerCenter) {
            return template.slots.headerCenter
        }

        if (headerVariant === "tabs") {
            return (
                <View style={styles.centerSlotContent}>
                    <ContentTabBar tabs={tabs} variant="default" />
                </View>
            )
        }

        return (
            <Text numberOfLines={1} style={styles.title}>
                {title}
            </Text>
        )
    }

    return (
        <Animated.View
            style={[
                styles.wrapper,
                headerVariant === "overlay" && styles.wrapperOverlay,
                entranceStyle,
            ]}
        >
            {isSearchMode && searchAnchor ? (
                <HeaderSearchPanel
                    anchor={searchAnchor}
                    initialQuery={incomingQuery}
                    leftSlot={renderLeftSlot()}
                    onClose={() => setIsSearchMode(false)}
                    pathname={pathname}
                    rightSlot={template.slots?.headerRight ?? renderDefaultRightSlot()}
                    styles={styles}
                    t={t}
                    visible
                />
            ) : null}

            <View ref={headerRowRef} collapsable={false} onLayout={() => measureSearchAnchor()} style={styles.content}>
                <View style={styles.leftSlot}>{renderLeftSlot()}</View>

                <View style={styles.centerSlot}>{renderCenterSlot()}</View>

                <View style={styles.rightSlot}>{isSearchMode ? null : template.slots?.headerRight ?? renderDefaultRightSlot()}</View>
            </View>
        </Animated.View>
    )
}
