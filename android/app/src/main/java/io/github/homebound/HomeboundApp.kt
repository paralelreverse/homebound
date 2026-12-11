package io.github.homebound

import android.app.Application
import io.github.homebound.backup.Notifications
import io.github.homebound.trigger.Triggers

class HomeboundApp : Application() {
    override fun onCreate() {
        super.onCreate()
        Notifications.createChannels(this)
        Triggers.setup(this)
    }
}
