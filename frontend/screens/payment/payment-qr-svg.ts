import createQrCode from "qrcode-generator"

// Input is the currently payable bank link from paymentQr, never a URL to fetch.
export function bankLinkQrSvg(link: string | null): string | null {
    if (!link || link.length > 1024 || !/^[\x21-\x7e]+$/.test(link)) return null
    try {
        const code = createQrCode(0, "M")
        code.addData(link, "Byte")
        code.make()
        return code.createSvgTag({ cellSize: 1, margin: 4, scalable: true })
    } catch {
        return null
    }
}
