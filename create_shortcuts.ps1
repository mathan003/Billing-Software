# Create Shortcuts for SmartBillingPOS and MathanHub POS
$ErrorActionPreference = "SilentlyContinue"
$projectDir = $PSScriptRoot
if (-not $projectDir) { $projectDir = "D:\billing software" }

$pythonwPath = "C:\Users\netco\AppData\Local\Programs\Python\Python315\pythonw.exe"
if (-not (Test-Path $pythonwPath)) {
    $cmd = Get-Command pythonw -ErrorAction SilentlyContinue
    if ($cmd) { $pythonwPath = $cmd.Source }
}

$appPyPath = Join-Path $projectDir "windows_app\app.py"
$iconPath = Join-Path $projectDir "logo.ico"
$workingDir = Join-Path $projectDir "windows_app"

$wsh = New-Object -ComObject WScript.Shell

# 1. Shortcuts in Application Directory
foreach ($name in @("SmartBillingPOS.lnk", "MathanHub.lnk")) {
    $folderLnk = Join-Path $projectDir $name
    $sc = $wsh.CreateShortcut($folderLnk)
    $sc.TargetPath = $pythonwPath
    $sc.Arguments = "`"$appPyPath`""
    $sc.WorkingDirectory = $workingDir
    if (Test-Path $iconPath) {
        $sc.IconLocation = "$iconPath,0"
    }
    $sc.Description = "MathanHub POS - Offline Billing & Stock Management"
    $sc.Save()
    Write-Host "[+] Application directory shortcut created: $folderLnk"
}

# 2. Shortcuts on User Desktop
try {
    $desktopPath = [Environment]::GetFolderPath("Desktop")
    if ($desktopPath -and (Test-Path $desktopPath)) {
        foreach ($name in @("SmartBillingPOS.lnk", "MathanHub POS.lnk")) {
            $desktopLnk = Join-Path $desktopPath $name
            $sc2 = $wsh.CreateShortcut($desktopLnk)
            $sc2.TargetPath = $pythonwPath
            $sc2.Arguments = "`"$appPyPath`""
            $sc2.WorkingDirectory = $workingDir
            if (Test-Path $iconPath) {
                $sc2.IconLocation = "$iconPath,0"
            }
            $sc2.Description = "MathanHub POS - Offline Billing & Stock Management"
            $sc2.Save()
            Write-Host "[+] Desktop shortcut created: $desktopLnk"
        }
    }
} catch {
    Write-Host "[!] Note on Desktop shortcut: $($_.Exception.Message)"
}
