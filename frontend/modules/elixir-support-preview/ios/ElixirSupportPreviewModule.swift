import ExpoModulesCore
import PDFKit
import UIKit

private enum PreviewError: Error {
  case invalidFile
  case invalidPage
}

public final class ElixirSupportPreviewModule: Module {
  public func definition() -> ModuleDefinition {
    Name("ElixirSupportPreview")

    AsyncFunction("renderPdfPage") { (uri: String, index: Int) -> [String: Any] in
      try autoreleasepool {
        let cache = try FileManager.default.url(
          for: .cachesDirectory, in: .userDomainMask, appropriateFor: nil, create: false
        ).appendingPathComponent("support-preview").resolvingSymlinksInPath()
        guard let url = URL(string: uri), url.isFileURL else { throw PreviewError.invalidFile }
        let file = url.resolvingSymlinksInPath()
        guard file.path.hasPrefix(cache.path + "/"), file.pathExtension == "pdf",
              let document = PDFDocument(url: file), !document.isLocked else {
          throw PreviewError.invalidFile
        }
        guard index >= 0, index < document.pageCount, let page = document.page(at: index) else {
          throw PreviewError.invalidPage
        }
        let bounds = page.bounds(for: .cropBox)
        let side = max(bounds.width, bounds.height)
        guard side.isFinite, side > 0 else { throw PreviewError.invalidPage }
        let size = CGSize(width: max(1, bounds.width * 1440 / side),
                          height: max(1, bounds.height * 1440 / side))
        let thumbnail = page.thumbnail(of: size, for: .cropBox)
        guard let jpeg = thumbnail.jpegData(compressionQuality: 0.9) else { throw PreviewError.invalidPage }
        return ["base64": jpeg.base64EncodedString(), "pageCount": document.pageCount]
      }
    }
  }
}
