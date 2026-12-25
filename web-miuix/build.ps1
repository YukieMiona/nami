# Build the miuix app on Windows. Run it in the folder of the project (a copy of web-miuix):
#   powershell -NoProfile -ExecutionPolicy Bypass -File build.ps1
# It needs Java 17 or newer. It downloads Gradle (the version of the miuix release) into ..\gradle-dist,
# keeps the Gradle cache in ..\gradle-home, runs on cores 1 to 8 (mask 1FE) at low priority, and writes the bundle to
# build\dist\wasmJs\productionExecutable. The log is build.log in this folder.
# -AllCores: all cores at normal priority; else cores 1 to 8 (mask 1FE), low priority.
param([switch]$AllCores)
$ErrorActionPreference = "Stop"
$version = "9.9.3"
$here = (Get-Location).Path
$jobs = Split-Path $here -Parent
$dist = Join-Path $jobs "gradle-dist"
$gradle = Join-Path $dist "gradle-$version\bin\gradle.bat"
if (-not (Test-Path $gradle)) {
    New-Item -ItemType Directory -Force -Path $dist | Out-Null
    $zip = Join-Path $dist "gradle-$version-bin.zip"
    Invoke-WebRequest -UseBasicParsing -Uri "https://services.gradle.org/distributions/gradle-$version-bin.zip" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $dist -Force
    Remove-Item $zip
}
# The font MiSans (Xiaomi; free for commercial use, embedded with a note in the app; not modified,
# not committed): MiSans-Regular.otf of the official package, and the license, both checked.
$fontDir = Join-Path $here "src\commonMain\composeResources\font"
$font = Join-Path $fontDir "misans_regular.otf"
$license = Join-Path $here "src\wasmJsMain\resources\MiSans-License.pdf"
if (-not (Test-Path $font) -or -not (Test-Path $license)) {
    $cache = Join-Path $jobs "misans-cache"
    New-Item -ItemType Directory -Force -Path $cache, $fontDir | Out-Null
    $zip = Join-Path $cache "MiSans.zip"
    $pdf = Join-Path $cache "license.pdf"
    if (-not (Test-Path $zip)) { Invoke-WebRequest -UseBasicParsing -Uri "https://hyperos.mi.com/font-download/MiSans.zip" -OutFile $zip }
    if (-not (Test-Path $pdf)) {
        # The file name is Chinese; it is written percent-encoded (Windows PowerShell 5 reads this file as ANSI).
        Invoke-WebRequest -UseBasicParsing -OutFile $pdf -Uri "https://hyperos.mi.com/font-download/MiSans%E5%AD%97%E4%BD%93%E7%9F%A5%E8%AF%86%E4%BA%A7%E6%9D%83%E8%AE%B8%E5%8F%AF%E5%8D%8F%E8%AE%AE.pdf"
    }
    if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne "B6AA1FC827035922612DF8EDF36E5609BCA1C5441E25CD57572204569B7B81D9") { throw "MiSans.zip: the checksum differs" }
    if ((Get-FileHash $pdf -Algorithm SHA256).Hash -ne "4A93A27CD2BD81B3B5ECFD0A853144A876FA26938A93A68443C67D74172FCB86") { throw "license.pdf: the checksum differs" }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($zip)
    try {
        $entry = $archive.Entries | Where-Object { $_.FullName -eq "MiSans/otf/MiSans-Regular.otf" }
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $font, $true)
    } finally { $archive.Dispose() }
    Copy-Item $pdf $license -Force
}

# The emoji font: Fluent UI Emoji (Microsoft, MIT) as a COLRv1 font, made by emoji\make_font.py with
# nanoemoji (about 11 minutes; 1 MB). It is made once and kept in ..\emoji-cache; not committed.
$emojiFont = Join-Path $fontDir "nami_emoji.ttf"
$emojiLicense = Join-Path $here "src\wasmJsMain\resources\FluentUI-Emoji-LICENSE.txt"
$emojiCache = Join-Path $jobs "emoji-cache"
if (-not (Test-Path (Join-Path $emojiCache "NamiEmoji.ttf"))) {
    New-Item -ItemType Directory -Force -Path $emojiCache | Out-Null
    $venv = Join-Path $emojiCache "venv"
    # NAMI_PYTHON: a Python that can write files, if the python on PATH cannot; default `python`.
    $py = if ($env:NAMI_PYTHON) { $env:NAMI_PYTHON } else { "python" }
    if (-not (Test-Path "$venv\Scripts\python.exe")) { & $py -m venv $venv }
    & "$venv\Scripts\python.exe" -m pip install --quiet "nanoemoji==0.16.0"
    $env:PATH = "$venv\Scripts;" + $env:PATH
    & "$venv\Scripts\python.exe" (Join-Path $here "emoji\make_font.py") (Join-Path $emojiCache "work") (Join-Path $emojiCache "NamiEmoji.ttf")
    if ($LASTEXITCODE -ne 0) { throw "make_font.py: exit $LASTEXITCODE" }
}
Copy-Item (Join-Path $emojiCache "NamiEmoji.ttf") $emojiFont -Force
Copy-Item (Join-Path $emojiCache "FluentUI-Emoji-LICENSE.txt") $emojiLicense -Force
# The files from the miuix example have the Apache-2.0 license, so its text goes into the bundle.
Copy-Item (Join-Path $here "LICENSE-Apache-2.0.txt") (Join-Path $here "src\wasmJsMain\resources\LICENSE-Apache-2.0.txt") -Force

$env:GRADLE_USER_HOME = Join-Path $jobs "gradle-home"
# `start /affinity /low` sets the cores and the priority before Gradle starts; its children keep them.
$build = "`"$gradle`" wasmJsBrowserDistribution --no-daemon --console=plain > build.log 2>&1"
if ($AllCores) { $start = "start `"`" /wait /b cmd /c $build" } else { $start = "start `"`" /wait /b /low /affinity 1FE cmd /c $build" }
$p = Start-Process -FilePath "cmd.exe" -ArgumentList "/c $start" -WorkingDirectory $here -PassThru -WindowStyle Hidden
$null = $p.Handle  # keep the handle, so that ExitCode is there after the end
$p.WaitForExit()
$code = $p.ExitCode
# `start /wait` gives 0 also when Gradle fails, and the bundle of the last build is still there: the log decides.
if ($code -eq 0 -and -not (Select-String -Path (Join-Path $here "build.log") -Pattern "^BUILD SUCCESSFUL" -Quiet)) { $code = 1 }
if ($code -ne 0) { Select-String -Path (Join-Path $here "build.log") -Pattern "^e: |^FAILURE" | ForEach-Object { $_.Line } }
"exit=$code"
exit $code
