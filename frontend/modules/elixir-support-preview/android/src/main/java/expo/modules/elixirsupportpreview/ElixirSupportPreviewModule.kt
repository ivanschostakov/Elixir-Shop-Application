package expo.modules.elixirsupportpreview

import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.pdf.PdfRenderer
import android.net.Uri
import android.os.ParcelFileDescriptor
import android.util.Base64
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition
import java.io.ByteArrayOutputStream
import java.io.File
import kotlin.math.roundToInt

class ElixirSupportPreviewModule : Module() {
  override fun definition() = ModuleDefinition {
    Name("ElixirSupportPreview")

    AsyncFunction("renderPdfPage") { uri: String, index: Int ->
      val cache = requireNotNull(appContext.reactContext).cacheDir
      val root = File(cache, "support-preview").canonicalFile
      val url = Uri.parse(uri)
      require(url.scheme == "file" && url.authority.isNullOrEmpty())
      val file = File(requireNotNull(url.path)).canonicalFile
      require(file.path.startsWith(root.path + File.separator) && file.extension == "pdf")

      val descriptor = ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY)
      val renderer = try {
        PdfRenderer(descriptor)
      } catch (error: Exception) {
        descriptor.close()
        throw error
      }
      renderer.use { document ->
        require(index in 0 until document.pageCount)
        document.openPage(index).use { page ->
          require(page.width > 0 && page.height > 0)
          val scale = 1440f / maxOf(page.width, page.height)
          val w = (page.width * scale).roundToInt().coerceAtLeast(1)
          val h = (page.height * scale).roundToInt().coerceAtLeast(1)
          val bitmap = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
          try {
            bitmap.eraseColor(Color.WHITE)
            val matrix = Matrix().apply { setScale(scale, scale) }
            page.render(bitmap, null, matrix, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY)
            val jpeg = ByteArrayOutputStream()
            check(bitmap.compress(Bitmap.CompressFormat.JPEG, 90, jpeg))
            mapOf("base64" to Base64.encodeToString(jpeg.toByteArray(), Base64.NO_WRAP),
                  "pageCount" to document.pageCount)
          } finally {
            bitmap.recycle()
          }
        }
      }
    }
  }
}
