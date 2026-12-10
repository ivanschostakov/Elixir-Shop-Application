package expo.modules.elixirpromoprompt

import android.app.AlertDialog
import android.text.InputFilter
import android.text.InputType
import android.view.WindowManager
import android.widget.EditText
import android.widget.FrameLayout
import expo.modules.kotlin.Promise
import expo.modules.kotlin.functions.Queues
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition

class ElixirPromoPromptModule : Module() {
  private var activeDialog: AlertDialog? = null

  override fun definition() = ModuleDefinition {
    Name("ElixirPromoPrompt")

    AsyncFunction("prompt") { title: String, message: String, cancel: String, confirm: String,
                             initial: String, placeholder: String, promise: Promise ->
      val activity = appContext.currentActivity
      if (activity == null || activity.isFinishing || activity.isDestroyed || activeDialog != null) {
        promise.resolve(null)
        return@AsyncFunction
      }

      val builder = AlertDialog.Builder(activity)
      val input = EditText(builder.context).apply {
        isSingleLine = true
        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        hint = placeholder
        filters = arrayOf(InputFilter.LengthFilter(32))
        setText(initial)
        setSelection(length())
      }
      val padding = (24 * activity.resources.displayMetrics.density).toInt()
      val container = FrameLayout(builder.context).apply {
        setPadding(padding, 0, padding, 0)
        addView(input, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT))
      }
      var value: String? = null
      val dialog = builder.setTitle(title).setMessage(message).setView(container)
        .setNegativeButton(cancel, null)
        .setPositiveButton(confirm) { _, _ -> value = input.text.toString() }
        .create()
      dialog.setOnDismissListener {
        activeDialog = null
        promise.resolve(value)
      }
      input.requestFocus()
      dialog.window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE)
      dialog.show()
      activeDialog = dialog
    }.runOnQueue(Queues.MAIN)

    OnActivityDestroys { activeDialog?.dismiss() }
  }
}
