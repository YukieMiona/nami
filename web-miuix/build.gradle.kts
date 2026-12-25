// The versions of Kotlin and Compose are those of the miuix release v0.9.5-rc06 (its gradle/libs.versions.toml). It is a release
// candidate.
plugins {
    kotlin("multiplatform") version "2.5.0"
    kotlin("plugin.compose") version "2.5.0"
    id("org.jetbrains.compose") version "1.13.0"
}

kotlin {
    @OptIn(org.jetbrains.kotlin.gradle.ExperimentalWasmDsl::class)
    wasmJs {
        outputModuleName.set("nami")
        browser {
            commonWebpackConfig {
                outputFileName = "nami.js"
            }
        }
        binaries.executable()
    }
    // The resources (the font) are in commonMain; the plugin makes the class Res there.
    sourceSets.named("commonMain") {
        dependencies {
            implementation("org.jetbrains.compose.components:components-resources:1.13.0")
        }
    }
    sourceSets.named("wasmJsMain") {
        dependencies {
            implementation("org.jetbrains.compose.runtime:runtime:1.13.0")
            implementation("org.jetbrains.compose.foundation:foundation:1.13.0")
            implementation("org.jetbrains.compose.ui:ui:1.13.0")
            implementation("top.yukonga.miuix.kmp:miuix-ui:0.9.5-rc06")
            // The icons of miuix since 0.9.5-rc03: MiuixIcons.Symbol (miuix-icons was removed).
            implementation("top.yukonga.miuix.kmp:miuix-icons-symbol:0.9.5-rc06")
            implementation("top.yukonga.miuix.kmp:miuix-preference:0.9.5-rc06")
            // The glass layers. It brings miuix-blur and miuix-material; miuix-ui brings miuix-squircle.
            implementation("top.yukonga.miuix.kmp:miuix-glass:0.9.5-rc06")
            implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.13.0")
        }
    }
}

compose.resources {
    packageOfResClass = "nami.app.res"
    generateResClass = org.jetbrains.compose.resources.ResourcesExtension.ResourceClassGeneration.Always
}
