package net.zathu.tabsync

import android.Manifest
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.util.Log
import android.webkit.ValueCallback
import android.view.WindowInsets
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

private const val PICK_FILES = 2

/** The server's own pages, in a WebView. */
class MainActivity : Activity() {
    private lateinit var web: WebView
    private var chosen: ValueCallback<Array<Uri>>? = null   // waits for the file picker

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        web = WebView(this)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.addJavascriptInterface(UpdateBridge(), "TabSyncUpdates")
        web.webChromeClient = object : WebChromeClient() {   // also what makes the page's confirm() dialogs show
            override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                chosen?.onReceiveValue(null)
                chosen = callback
                val pick = Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
                    .putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("audio/*", "video/mp4", "video/webm"))
                    .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
                try {
                    startActivityForResult(pick, PICK_FILES)
                } catch (e: ActivityNotFoundException) {
                    chosen = null
                    return false
                }
                return true
            }
        }
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (request.url.host == "127.0.0.1") return false
                outside(request.url)
                return true
            }
        }
        web.setDownloadListener { url, _, disposition, _, _ -> saveDownload(this, url, disposition ?: "") }
        val frame = FrameLayout(this)
        frame.addView(web)
        // Android 15 and newer draw apps under the system bars and the keyboard.
        if (Build.VERSION.SDK_INT >= 30) frame.setOnApplyWindowInsetsListener { view, insets ->
            val bars = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.ime())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsets.CONSUMED
        }
        setContentView(frame)
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)
        startService(Intent(this, ServerService::class.java))
        openWhenUp()
    }

    private fun openWhenUp() {
        val base = "http://127.0.0.1:$PORT"
        val token = token(this)
        thread {
            for (i in 1..300) {
                try {
                    val connection = URL("$base/healthz").openConnection() as HttpURLConnection
                    if (connection.responseCode == 200) {
                        runOnUiThread { web.loadUrl("$base/?token=$token") }
                        return@thread
                    }
                } catch (e: Exception) {   // not listening yet
                }
                Thread.sleep(200)
            }
            Log.e(TAG, "the server did not start")
            runOnUiThread { web.loadData("Tab Sync could not start. Close the app and open it again.", "text/plain", "utf-8") }
        }
    }

    private fun outside(url: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, url))
        } catch (e: ActivityNotFoundException) {
            Log.w(TAG, "nothing opens that link")
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(request: Int, result: Int, data: Intent?) {
        if (request != PICK_FILES) return
        val many = data?.clipData
        val uris = when {
            result != RESULT_OK -> null
            many != null -> Array(many.itemCount) { many.getItemAt(it).uri }
            else -> data?.data?.let { arrayOf(it) }
        }
        chosen?.onReceiveValue(uris)
        chosen = null
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else moveTaskToBack(true)
    }
}
