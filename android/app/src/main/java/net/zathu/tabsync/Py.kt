package net.zathu.tabsync

import android.content.Context
import android.os.Build
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File

const val PORT = 47820

/**
 * Python in this process, set up to run the service (src/main/python/boot.py). The server's process must have done this
 * before a job's process starts: two processes unpacking Python at once on a new install crash one of them.
 */
object Py {
    private var boot: PyObject? = null

    @Synchronized
    fun boot(context: Context, token: String): PyObject {
        boot?.let { return it }
        val app = context.applicationContext
        if (!Python.isStarted()) Python.start(AndroidPlatform(app))
        val zip = File(app.cacheDir, "runtime-${android.os.Process.myPid()}.zip")
        app.assets.open("runtime.zip").use { input -> zip.outputStream().use { input.copyTo(it) } }
        val module = Python.getInstance().getModule("boot")
        val installed = app.packageManager.getPackageInfo(app.packageName, 0).lastUpdateTime
        module.callAttr("setup", app.filesDir.path, app.cacheDir.path, app.applicationInfo.nativeLibraryDir, zip.path,
            installed.toString(), PORT, token, Build.HARDWARE == "ranchu")
        zip.delete()
        boot = module
        return module
    }
}
