package net.zathu.tabsync

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.ContentValues
import android.content.Intent
import android.net.Uri
import android.os.Environment
import android.provider.MediaStore
import android.util.Log
import android.webkit.CookieManager
import android.widget.Toast
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLDecoder
import kotlin.concurrent.thread

private const val FOLDER = "Tab Sync"

/** A file the page offers for download goes to Downloads/Tab Sync, from where it can be opened in a tab or player app. */
fun saveDownload(activity: Activity, url: String, disposition: String) {
    val cookie = CookieManager.getInstance().getCookie(url)
    Toast.makeText(activity, "Saving…", Toast.LENGTH_SHORT).show()
    thread {
        val resolver = activity.contentResolver
        var made: Uri? = null
        try {
            val connection = URL(url).openConnection() as HttpURLConnection
            if (cookie != null) connection.setRequestProperty("Cookie", cookie)
            if (connection.responseCode != 200) error("the server answered ${connection.responseCode}")
            val name = fileName(connection.getHeaderField("Content-Disposition") ?: disposition)
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, mimeType(name))
                put(MediaStore.Downloads.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/$FOLDER")
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: error("cannot make the file")
            made = uri
            resolver.openOutputStream(uri)!!.use { out -> connection.inputStream.use { it.copyTo(out) } }
            resolver.update(uri, ContentValues().apply { put(MediaStore.Downloads.IS_PENDING, 0) }, null, null)
            activity.runOnUiThread { offer(activity, uri, name) }
        } catch (e: Exception) {
            Log.e(TAG, "cannot save a download", e)
            made?.let { resolver.delete(it, null, null) }
            activity.runOnUiThread { Toast.makeText(activity, "Could not save the file: ${e.message}", Toast.LENGTH_LONG).show() }
        }
    }
}

private fun offer(activity: Activity, uri: Uri, name: String) {
    if (activity.isFinishing) return
    AlertDialog.Builder(activity).setTitle("Saved to Downloads/$FOLDER").setMessage(name)
        .setNegativeButton("Close", null)
        .setPositiveButton("Open") { _, _ ->
            val view = Intent(Intent.ACTION_VIEW).setDataAndType(uri, mimeType(name))
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            try {
                activity.startActivity(view)
            } catch (e: ActivityNotFoundException) {
                Toast.makeText(activity, "No app here opens this kind of file", Toast.LENGTH_LONG).show()
            }
        }.show()
}

/** The name in a Content-Disposition header (the server sends both forms; the encoded one keeps every character). */
private fun fileName(disposition: String): String {
    val encoded = Regex("filename\\*=UTF-8''([^;]+)").find(disposition)?.groupValues?.get(1)
    val name = if (encoded != null) URLDecoder.decode(encoded.replace("+", "%2B"), "UTF-8")
    else Regex("filename=\"([^\"]*)\"").find(disposition)?.groupValues?.get(1)
    return name?.replace('/', '_')?.takeIf { it.isNotBlank() } ?: "download"
}

private fun mimeType(name: String) = when (name.substringAfterLast('.').lowercase()) {
    "mpak" -> "application/vnd.mpak+zip"
    "gp" -> "application/x-guitar-pro"
    else -> "application/octet-stream"
}
