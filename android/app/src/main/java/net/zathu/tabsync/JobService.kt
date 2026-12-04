package net.zathu.tabsync

import android.app.Service
import android.content.Intent
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.Message
import android.os.Messenger
import android.os.Process
import android.util.Log
import kotlin.concurrent.thread

/**
 * Runs the one runner it is sent, in a process of its own (see the manifest), and then ends that process, with whatever the
 * job left running in it. The server learns that the job is over from the process ending, however it ends.
 */
class JobService : Service() {
    private var running = false

    private val inbox = Messenger(Handler(Looper.getMainLooper()) { message: Message ->
        val command = message.data.getString("command")
        val job = message.data.getString("job")
        if (!running && command != null && job != null) {
            running = true
            thread {
                try {
                    Py.boot(this, "").callAttr("run_job", command, job)
                } catch (e: Throwable) {
                    Log.e(TAG, "job $job failed", e)
                }
                Process.killProcess(Process.myPid())
            }
        }
        true
    })

    override fun onBind(intent: Intent?): IBinder = inbox.binder
}
