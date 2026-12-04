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
import android.view.WindowInsets
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/** The server's own pages, in a WebView. */
class MainActivity : Activity() {
    private lateinit var web: WebView

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        web = WebView(this)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.addJavascriptInterface(UpdateBridge(), "TabSyncUpdates")
        web.webChromeClient = WebChromeClient()   // so that the page's confirm() dialogs show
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
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else moveTaskToBack(true)
    }
}
