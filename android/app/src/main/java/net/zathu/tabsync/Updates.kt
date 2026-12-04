package net.zathu.tabsync

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.util.Log
import android.webkit.JavascriptInterface
import com.chaquo.python.Python
import java.io.File

/** What the page's Updates modal calls (app/android_update.py does the work). Only the app's own pages load in its WebView. */
class UpdateBridge {
    @JavascriptInterface
    fun invoke(command: String, arguments: String): String =
        Python.getInstance().getModule("android_update").callAttr("invoke", command, arguments).toString()
}

/** Hand a downloaded APK to Android's installer, which asks the user and checks that it is signed like this one. */
fun installPackage(context: Context, path: String) {
    val installer = context.packageManager.packageInstaller
    // Drop what an earlier try left unanswered.
    installer.mySessions.forEach { runCatching { installer.abandonSession(it.sessionId) } }
    val file = File(path)
    val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
    params.setAppPackageName(context.packageName)
    params.setSize(file.length())
    val id = installer.createSession(params)
    installer.openSession(id).use { session ->
        session.openWrite("update.apk", 0, file.length()).use { out ->
            file.inputStream().use { it.copyTo(out) }
            session.fsync(out)
        }
        // Mutable: the installer adds its answer to the intent.
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or
            (if (android.os.Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
        val answer = PendingIntent.getBroadcast(context, id, Intent(context, InstallReceiver::class.java), flags)
        session.commit(answer.intentSender)
    }
}

/** Android's answers about an install. A successful one ends this process, so none arrives for it. */
class InstallReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        val why = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "Android refused it"
        val outcome = when (status) {
            PackageInstaller.STATUS_SUCCESS -> return
            PackageInstaller.STATUS_PENDING_USER_ACTION -> try {
                @Suppress("DEPRECATION")
                val ask = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT)!!
                context.startActivity(ask.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                "confirm"
            } catch (e: RuntimeException) {
                Log.e(TAG, "cannot ask about the install", e)
                "failed"
            }
            PackageInstaller.STATUS_FAILURE_ABORTED -> "cancelled"
            else -> "failed"
        }
        Log.i(TAG, "install: $outcome ($status $why)")
        // The system may start a new process just to deliver this; there is nothing to tell then.
        if (Python.isStarted()) Python.getInstance().getModule("android_update").callAttr("result", outcome, why)
    }
}
