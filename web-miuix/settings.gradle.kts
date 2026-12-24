// The control app with the miuix library (Compose Multiplatform, wasmJs).
// Build: web-miuix/build.ps1 on Windows, with 3 GB of memory or more for Gradle (README of this folder).
pluginManagement {
    repositories {
        gradlePluginPortal()
        mavenCentral()
        google()
    }
}
dependencyResolutionManagement {
    repositories {
        mavenCentral()
        google()
    }
}
rootProject.name = "nami-app"
