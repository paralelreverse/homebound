package io.github.homebound.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp

/** First screen of the app until the user accepts.  Keep in step with ALPHA_* in linux/homebound/__init__.py. */
@Composable
fun AlphaNotice(onAccept: () -> Unit, onClose: () -> Unit) {
    Scaffold { padding ->
        Column(
            Modifier.fillMaxSize().padding(padding).verticalScroll(rememberScrollState()).padding(24.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp, Alignment.CenterVertically),
        ) {
            Text("Mobile Link is in its alpha stage", style = MaterialTheme.typography.headlineMedium,
                fontWeight = FontWeight.Bold)
            Text("This is an early test version. It may have bugs that lose, damage or overwrite your files, " +
                "messages or other data. Keep a separate backup of anything you can't afford to lose.",
                style = MaterialTheme.typography.bodyLarge)
            Text("You test and use Mobile Link entirely at your own risk. Any liability for what happens while you " +
                "use it, including lost data, is strictly yours. The developers are not responsible.",
                style = MaterialTheme.typography.bodyLarge, fontWeight = FontWeight.Medium)
            Button(onClick = onAccept, modifier = Modifier.fillMaxWidth()) { Text("I understand and accept") }
            TextButton(onClick = onClose, modifier = Modifier.fillMaxWidth()) { Text("Close app") }
        }
    }
}
