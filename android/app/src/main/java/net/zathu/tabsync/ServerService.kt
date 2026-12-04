package net.zathu.tabsync

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.os.Message
import android.os.Messenger
import android.os.PowerManager
import android.util.Log
import com.chaquo.python.Python
import java.security.SecureRandom
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

const val TAG = "tabsync"
private const val WORK = "net.zathu.tabsync.WORK"
private const val IDLE = "net.zathu.tabsync.IDLE"

/** The token the server asks for: other apps on the device can reach 127.0.0.1 too. */
fun token(context: Context): String {
    val prefs = context.getSharedPreferences("server", Context.MODE_PRIVATE)
    prefs.getString("token", null)?.let { return it }
    val bytes = ByteArray(24).also { SecureRandom().nextBytes(it) }
    val made = bytes.joinToString("") { "%02x".format(it) }
    prefs.edit().putString("token", made).commit()
    return made
}

/** Runs the server on a thread, and holds the app in the foreground, awake, while there are jobs. */
class ServerService : Service() {
    private var wake: PowerManager.WakeLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            WORK -> work()
            IDLE -> rest()
        }
        serve(applicationContext)
        return START_NOT_STICKY
    }

    private fun work() {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel("jobs", "Jobs", NotificationManager.IMPORTANCE_LOW))
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val note = Notification.Builder(this, "jobs").setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle("Tab Sync is working").setContentIntent(open).setOngoing(true).build()
        val type = if (Build.VERSION.SDK_INT >= 35) ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROCESSING
        else ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        try {
            startForeground(1, note, type)
        } catch (e: RuntimeException) {   // not allowed from the background: the jobs still run while the system lets them
            Log.w(TAG, "cannot go to the foreground", e)
        }
        if (wake == null) {
            wake = getSystemService(PowerManager::class.java).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "tabsync:jobs")
                .apply { setReferenceCounted(false) }
        }
        wake?.acquire(6 * 60 * 60 * 1000L)
    }

    private fun rest() {
        stopForeground(STOP_FOREGROUND_REMOVE)
        wake?.let { if (it.isHeld) it.release() }
    }

    /** Android limits how long a day an app may work in the background. */
    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "out of background time: stopping the jobs")
        thread { Python.getInstance().getModule("on_android").callAttr("stop_all") }
        rest()
        stopSelf()
    }

    companion object {
        private var serving = false

        @Synchronized
        private fun serve(context: Context) {
            if (serving) return
            serving = true
            thread {
                try {
                    val info = context.packageManager.getPackageInfo(context.packageName, 0)
                    Py.boot(context, token(context)).callAttr("serve", Host(context), info.versionName, info.longVersionCode)
                } catch (e: Throwable) {
                    Log.e(TAG, "the server stopped", e)
                }
                synchronized(this) { serving = false }
            }
        }
    }
}

/** What the server (app/on_android.py) asks of the app. */
class Host(private val context: Context) {
    fun busy(on: Boolean) {
        val intent = Intent(context, ServerService::class.java).setAction(if (on) WORK else IDLE)
        try {
            if (on) context.startForegroundService(intent) else context.startService(intent)
        } catch (e: RuntimeException) {
            Log.w(TAG, "cannot tell the service", e)
        }
    }

    fun install(path: String) = installPackage(context, path)

    /** Run one runner in a new job process, and return when that process has ended. */
    fun run(command: String, job: String) {
        val connected = CountDownLatch(1)
        val ended = CountDownLatch(1)
        val connection = object : ServiceConnection {
            private var sent = false

            override fun onServiceConnected(name: ComponentName, binder: IBinder) {
                if (sent) return   // the system brought the process back before we let go of it
                sent = true
                val message = Message.obtain()
                message.data = Bundle().apply { putString("command", command); putString("job", job) }
                Messenger(binder).send(message)
                connected.countDown()
            }

            override fun onServiceDisconnected(name: ComponentName) = ended.countDown()
            override fun onBindingDied(name: ComponentName) = ended.countDown()
            override fun onNullBinding(name: ComponentName) = ended.countDown()
        }
        val flags = Context.BIND_AUTO_CREATE or Context.BIND_IMPORTANT
        try {
            if (!context.bindService(Intent(context, JobService::class.java), connection, flags)) {
                Log.e(TAG, "cannot start a job process")
            } else if (connected.await(60, TimeUnit.SECONDS)) {
                ended.await()
            } else {
                Log.e(TAG, "the job process did not start")
            }
        } finally {
            context.unbindService(connection)
        }
    }
}
