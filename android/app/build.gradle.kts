import java.util.Properties
plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}
val machine = Properties().apply {
    val localProperties = rootProject.file("local.properties")
    if (localProperties.isFile) localProperties.inputStream().use { load(it) }
}
android {
    namespace = "cl.planos.local"
    buildFeatures { buildConfig = true }
    compileSdk = 36
    defaultConfig {
        applicationId = "cl.planos.local"
        minSdk = 26
        targetSdk = 36
        versionCode = providers.gradleProperty("planosVersionCode").map(String::toInt).getOrElse(14)
        versionName = providers.gradleProperty("planosVersionName").getOrElse("0.2.11")
        ndk { abiFilters += if (project.hasProperty("emulator")) listOf("x86_64") else listOf("arm64-v8a") }
    }
    signingConfigs {
        create("owner") {
            val signingFile = System.getenv("PLANOS_SIGNING_FILE")
            if (signingFile != null) {
                storeFile = file(signingFile)
                storePassword = System.getenv("PLANOS_SIGNING_PASSWORD")
                keyAlias = "planos"
                keyPassword = System.getenv("PLANOS_SIGNING_PASSWORD")
            }
        }
    }
    buildTypes {
        debug { applicationIdSuffix = ".debug"; versionNameSuffix = "-debug" }
        release {
            isMinifyEnabled = false
            if (System.getenv("PLANOS_SIGNING_FILE") != null) signingConfig = signingConfigs.getByName("owner")
        }
    }
    sourceSets.getByName("main").assets.srcDir("../../web")
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
    kotlinOptions { jvmTarget = "17" }
}
chaquopy {
    defaultConfig {
        version = "3.13"
        val pythonCommand = providers.gradleProperty("planosBuildPython").orNull ?: machine.getProperty("buildPython")
        if (pythonCommand != null) buildPython(pythonCommand)
        pip { install("-r", "../../python/requirements-android.txt") }
    }
    sourceSets.getByName("main") { srcDir("../../python") }
}
dependencies {
    implementation("androidx.activity:activity:1.8.2")
    implementation("androidx.webkit:webkit:1.14.0")
    implementation("androidx.work:work-runtime-ktx:2.10.1")
}
