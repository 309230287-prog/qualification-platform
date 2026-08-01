param(
    [string]$InnoSetupCompiler = "ISCC.exe"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$BaseVersion = "0.1.19"
$TargetVersion = "0.1.19"
$ApplicationVersion = (uv run python -c "from app.core.version import APP_VERSION; print(APP_VERSION)").Trim()
if ($ApplicationVersion -ne $TargetVersion) {
    throw "Patch target version mismatch. Expected $TargetVersion, got $ApplicationVersion."
}

$BundleDirectory = Join-Path $ProjectRoot "dist-patch-0.1.19\QualificationPlatform"
$BundleExecutable = Join-Path $BundleDirectory "QualificationPlatform.exe"
if (-not (Test-Path -LiteralPath $BundleExecutable -PathType Leaf)) {
    throw "The $TargetVersion application bundle is missing. Build the full package first: $BundleExecutable"
}

$ExpectedPatch = Join-Path $ProjectRoot "release\资质整理平台-$TargetVersion-OCR结果自动写回补丁.exe"
if (Test-Path -LiteralPath $ExpectedPatch) {
    throw "Patch already exists and will not be overwritten: $ExpectedPatch"
}

$BundleVerification = Join-Path $ProjectRoot "release\资质整理平台-$TargetVersion-patch-bundle-verification.json"
uv run python scripts\verify_delivery.py --bundle-dir $BundleDirectory --report $BundleVerification

$CompilerCommand = Get-Command $InnoSetupCompiler -ErrorAction SilentlyContinue
if (-not $CompilerCommand) {
    $CompilerCandidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    $DetectedCompiler = $CompilerCandidates |
        Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
        Select-Object -First 1
    if ($DetectedCompiler) {
        $CompilerCommand = Get-Command $DetectedCompiler -ErrorAction Stop
    }
}
if (-not $CompilerCommand) {
    throw "Inno Setup compiler not found: $InnoSetupCompiler"
}

& $CompilerCommand.Source installer\qualification_platform_patch.iss
if (-not (Test-Path -LiteralPath $ExpectedPatch -PathType Leaf)) {
    throw "Patch output was not created: $ExpectedPatch"
}

$Hash = Get-FileHash -Algorithm SHA256 -LiteralPath $ExpectedPatch
$Hash.Hash | Set-Content -Encoding ASCII -LiteralPath "$ExpectedPatch.sha256"

Write-Host "Patch: $ExpectedPatch"
Write-Host "SHA256: $($Hash.Hash)"
Write-Host "Bundle verification: $BundleVerification"
