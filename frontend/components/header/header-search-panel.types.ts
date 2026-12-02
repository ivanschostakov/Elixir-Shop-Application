import type { ReactNode } from "react"
import type { LayoutRectangle } from "react-native"

import type { AppHeaderStyles } from "@/components/header/app-header.styles"
import type { LanguageContextValue } from "@/providers/language-provider.types"

export type HeaderSearchAnchor = Pick<LayoutRectangle, "x" | "y" | "width">

export type HeaderSearchPanelProps = {
    anchor: HeaderSearchAnchor
    initialQuery?: string
    leftSlot: ReactNode
    onClose: () => void
    pathname: string
    rightSlot: ReactNode
    styles: AppHeaderStyles
    t: LanguageContextValue["t"]
    visible: boolean
}
