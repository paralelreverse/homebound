plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.plugin.compose")
}

android {
    namespace = "io.github.homebound"
    compileSdk = 36

    defaultConfig {
        applicationId = "io.github.homebound"
        minSdk = 26
        targetSdk = 36
        versionCode = 3
        versionName = "1.2.0"
    }

    // Releases are signed with the project's own key, which only GitHub Actions and the owner have.
    // Without it, `assembleRelease` uses the debug key: installable, but not over a published version.
    val releaseKey = System.getenv("HOMEBOUND_KEYSTORE")
    if (!releaseKey.isNullOrEmpty()) signingConfigs.create("release") {
        storeFile = file(releaseKey)
        storeType = "PKCS12"
        storePassword = System.getenv("HOMEBOUND_KEYSTORE_PASSWORD")
        keyAlias = "homebound"
        keyPassword = System.getenv("HOMEBOUND_KEYSTORE_PASSWORD")
    }

    buildTypes {
        release {
            // R8 stays off on purpose: it removed constructors that WorkManager needs (crash on start),
            // and published builds should run the same code that was tested.
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        compose = true
    }

    packaging {
        resources.excludes += "/META-INF/{AL2.0,LGPL2.1}"
    }
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2024.11.00")
    implementation(composeBom)
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.ui:ui-tooling-preview")
    debugImplementation("androidx.compose.ui:ui-tooling")

    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("androidx.work:work-runtime-ktx:2.10.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")

    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    // QR scanner that works without Google Play Services
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")
}
