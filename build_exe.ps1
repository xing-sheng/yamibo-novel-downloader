$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$DotVenvPython = Join-Path $Root ".venv\Scripts\python.exe"
$LegacyVenvPython = Join-Path $Root "venv\Scripts\python.exe"

if (Test-Path -LiteralPath $DotVenvPython) {
    & $DotVenvPython (Join-Path $Root "build_exe.py")
} elseif (Test-Path -LiteralPath $LegacyVenvPython) {
    & $LegacyVenvPython (Join-Path $Root "build_exe.py")
} else {
    python (Join-Path $Root "build_exe.py")
}
