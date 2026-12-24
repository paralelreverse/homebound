package io.github.homebound

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import io.github.homebound.data.Settings
import io.github.homebound.link.Link
import io.github.homebound.ui.AlphaNotice
import io.github.homebound.ui.HomeboundTheme
import io.github.homebound.ui.MainScreen

class MainActivity : ComponentActivity() {
    /** Bumped in onResume so permission states etc. are re-read after visiting system settings. */
    val resumeTick = mutableIntStateOf(0)
    /** A homebound://pair?... link the app was opened with. */
    val pendingPairingLink = mutableStateOf<String?>(null)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        handleIntent(intent)
        val settings = Settings(this)
        setContent {
            HomeboundTheme {
                var accepted by remember { mutableStateOf(settings.alphaAccepted) }
                if (accepted) MainScreen(this)
                else AlphaNotice(
                    onAccept = { settings.alphaAccepted = true; accepted = true },
                    onClose = { finish() })
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        Link.check(this)
        Link.changed(this) // a permission may have been granted in the system settings
        resumeTick.intValue++
    }

    private fun handleIntent(intent: Intent?) {
        val data = intent?.data ?: return
        if (data.scheme == "homebound") pendingPairingLink.value = data.toString()
    }
}
