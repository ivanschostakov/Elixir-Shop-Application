import { Directory, File, Paths } from "expo-file-system"
import type { Directory as NativeDirectory, File as NativeFile } from "expo-file-system/build/ExpoFileSystem.types"
import { Platform } from "react-native"
import { downloadSupportAttachment } from "@/services/api/support"
import type { SupportAttachment } from "@/services/api/support.types"
import { createUuid } from "@/utils/uuid"

export function asSupportDataUrl(blob: Blob): Promise<string> {
    return new Promise((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => typeof reader.result === "string" ? resolve(reader.result) : reject(new Error("Empty attachment"))
        reader.onerror = () => reject(reader.error)
        reader.readAsDataURL(blob)
    })
}

function base64(dataUrl: string) {
    return dataUrl.slice(dataUrl.indexOf(",") + 1)
}

export function prepareTemporarySupportPdf(blob: Blob) {
    return asSupportDataUrl(blob).then(data => {
        const target = new Directory(Paths.cache, "support-preview", createUuid())
        const folder = target as unknown as NativeDirectory
        folder.create({ intermediates: true })
        const dispose = () => {
            try { if (folder.exists) folder.delete() } catch { /* The OS can purge its cache. */ }
        }
        try {
            const file = new File(target, "attachment.pdf") as unknown as NativeFile
            file.create()
            file.write(base64(data), { encoding: "base64" })
            return { uri: file.uri, dispose }
        } catch (error) {
            dispose()
            throw error
        }
    })
}

export async function saveSupportAttachment(attachment: SupportAttachment) {
    const name = Array.from(attachment.original_filename, c => c.charCodeAt(0) < 32 || "/\\:".includes(c) ? "_" : c)
        .join("").replace(/^\.+$/, "") || "attachment"
    const file = await downloadSupportAttachment(attachment.id)
    if (Platform.OS === "web") {
        const url = URL.createObjectURL(file)
        const link = document.createElement("a")
        link.href = url
        link.download = name
        link.click()
        setTimeout(() => URL.revokeObjectURL(url), 30000)
        return
    }
    const data = await asSupportDataUrl(file)
    // Shared TypeScript config resolves both native and web FileSystem declarations.
    const picker = Directory as typeof Directory & Pick<typeof NativeDirectory, "pickDirectoryAsync">
    const directory = await picker.pickDirectoryAsync()
    const output = directory.createFile(name, attachment.mime_type)
    output.write(base64(data), { encoding: "base64" })
}
