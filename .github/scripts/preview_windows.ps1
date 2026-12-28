# Observe the real updater's detached child, or inspect a failed launch in the isolated Windows demo.
param([int]$ProcessId, [string]$App, [string]$Setup)
$ErrorActionPreference = 'Stop'
if (!$IsWindows -or !$env:RUNNER_TEMP -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'Only for disposable hosted Windows runners.'
}
$process = Get-Process -Id $ProcessId
if ($Setup) {
    # Opening a handle before waiting preserves the exit status even after the last installer window closes.
    $null = $process.Handle
    if ($process.Path -ne $Setup) { throw 'Unexpected setup executable' }
    Write-Host "Waiting for the updater's NSIS process $ProcessId"
    if (!$process.WaitForExit(120000)) { throw 'NSIS did not finish' }
    Write-Host "NSIS exit code: $($process.ExitCode)"
    if ($process.ExitCode -ne 0) { throw 'Background installation failed' }
    $version = (Get-Item -LiteralPath $App).VersionInfo
    $product = "$($version.ProductMajorPart).$($version.ProductMinorPart).$($version.ProductBuildPart)"
    Write-Host "Installed Desktop: $product"
    if ($product -ne '0.2.1') { throw 'Wrong installed desktop version' }
    $running = @(Get-Process -Name Freehand -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $App })
    Write-Host "Desktop processes after silent upgrade: $($running.Count)"
    if ($running.Count) { throw 'Unexpected desktop instance before the first launch' }
    return
}

if ($process.Path -ne $App) { throw 'Not the demo desktop process' }
$window = $process.MainWindowHandle
if ($window -eq [IntPtr]::Zero) { Write-Host 'Desktop process has no visible window'; return }
switch -Exact ($process.MainWindowTitle) {
    'Freehand recovery' { Write-Host 'Native service recovery dialog' }
    'Freehand' { Write-Host 'Desktop window present' }
    default { Write-Host 'Unrecognized window; no capture'; return }
}
# Render only a fixed-size header from this process, never the screen or the diagnostic text of a dialog.
Add-Type -AssemblyName System.Drawing
Add-Type -Name Header -Namespace Demo -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool PrintWindow(System.IntPtr window, System.IntPtr context, uint flags);
'@
$image = [System.Drawing.Bitmap]::new(320, 28)
$graphics = [System.Drawing.Graphics]::FromImage($image)
try {
    $context = $graphics.GetHdc()
    try { $rendered = [Demo.Header]::PrintWindow($window, $context, 2) }
    finally { $graphics.ReleaseHdc($context) }
    if ($rendered) {
        $file = Join-Path $env:RUNNER_TEMP 'windows-startup-header.png'
        $image.Save($file, [System.Drawing.Imaging.ImageFormat]::Png)
    }
} finally {
    $graphics.Dispose()
    $image.Dispose()
}
