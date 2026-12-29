plugins {
    id("com.android.application")
}

android {
    namespace = "ua.ozu.kinotv"
    compileSdk = 37

    defaultConfig {
        applicationId = "ua.ozu.kinotv"
        minSdk = 23
        targetSdk = 37
        versionCode = 27
        versionName = "2.16"
        // Для перевірки на тестовій копії: ./gradlew assembleDebug -PkinoBase=http://10.0.2.2:8095 -PkinoStart=/__t
        val base = (project.findProperty("kinoBase") as String?) ?: "https://voicestats.tailf155f5.ts.net"
        buildConfigField("String", "BASE_URL", "\"$base\"")
        buildConfigField("String", "START_PATH", "\"${(project.findProperty("kinoStart") as String?) ?: "/kino"}\"")
        manifestPlaceholders["cleartext"] = if (base.startsWith("http://")) "true" else "false"
    }

    buildFeatures {
        buildConfig = true
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    val media3 = "1.9.0"
    implementation("androidx.media3:media3-exoplayer:$media3")
    implementation("androidx.media3:media3-exoplayer-hls:$media3")
    implementation("androidx.media3:media3-ui:$media3")
    implementation("androidx.media3:media3-session:$media3")
    implementation("com.squareup.okhttp3:okhttp:5.5.1")
    // AC3/E-AC3/DTS/TrueHD програмно, якщо телефон чи ТВ сам не вміє (збірка Jellyfin; версія = media3)
    implementation("org.jellyfin.media3:media3-ffmpeg-decoder:1.9.0+1")
    testImplementation("junit:junit:4.13.2")
}
