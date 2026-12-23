# Sign MathanHub and SmartBillingPOS Executables with Authenticode Certificate
param(
    [string]$TargetExe = ""
)

$ErrorActionPreference = "Continue"

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  MathanHub POS - Windows Code Signing & Unblock Utility" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

# 1. Unblock all EXEs and ZIPs from Mark-of-the-Web (Zone.Identifier)
Write-Host "`n[*] Step 1: Unblocking files from Mark of the Web (Zone.Identifier)..." -ForegroundColor Yellow
$filesToUnblock = Get-ChildItem -Path $PSScriptRoot -Include *.exe, *.zip, *.bat, *.ps1 -Recurse -ErrorAction SilentlyContinue
foreach ($f in $filesToUnblock) {
    try {
        Unblock-File -Path $f.FullName -ErrorAction SilentlyContinue
    } catch {}
}
Write-Host "    [+] Mark of the Web removed from $($filesToUnblock.Count) files." -ForegroundColor Green

# 2. Find or Create Code Signing Certificate
Write-Host "`n[*] Step 2: Checking Code Signing Certificate..." -ForegroundColor Yellow
$cert = Get-ChildItem -Path Cert:\CurrentUser\My -CodeSigningCert -ErrorAction SilentlyContinue | Where-Object { $_.Subject -like "*MathanHub*" } | Select-Object -First 1

if (-not $cert) {
    Write-Host "    [+] Generating new self-signed Authenticode Code Signing Certificate..." -ForegroundColor Cyan
    $cert = New-SelfSignedCertificate `
        -Type CodeSigningCert `
        -Subject "CN=MathanHub Technologies, O=MathanHub POS, C=IN" `
        -CertStoreLocation "Cert:\CurrentUser\My" `
        -NotAfter (Get-Date).AddYears(10) `
        -FriendlyName "MathanHub POS Code Signing"
}

Write-Host "    [+] Active Certificate: $($cert.Subject)" -ForegroundColor Green
Write-Host "    [+] Thumbprint: $($cert.Thumbprint)" -ForegroundColor Green

# Export public certificate
$cerPath = Join-Path $PSScriptRoot "MathanHub_CodeSign.cer"
Export-Certificate -Cert $cert -FilePath $cerPath -Force | Out-Null
Write-Host "    [+] Certificate exported to: $cerPath" -ForegroundColor Green

# Install into Trusted Root & Trusted Publisher so Windows trusts it locally
try {
    Import-Certificate -FilePath $cerPath -CertStoreLocation "Cert:\CurrentUser\Root" -ErrorAction SilentlyContinue | Out-Null
    Import-Certificate -FilePath $cerPath -CertStoreLocation "Cert:\CurrentUser\TrustedPublisher" -ErrorAction SilentlyContinue | Out-Null
    Write-Host "    [+] Certificate registered in CurrentUser Trusted Root & Trusted Publishers [OK]" -ForegroundColor Green
} catch {
    Write-Host "    [!] Note on root trust: $_" -ForegroundColor DarkGray
}

# 3. Sign Executables
Write-Host "`n[*] Step 3: Digitally Signing Executables with Authenticode Signature..." -ForegroundColor Yellow

$exeList = @()
if ($TargetExe -and (Test-Path $TargetExe)) {
    $exeList += Get-Item $TargetExe
} else {
    $candidates = @(
        (Join-Path $PSScriptRoot "MathanHub.exe"),
        (Join-Path $PSScriptRoot "SmartBillingPOS.exe"),
        (Join-Path $PSScriptRoot "dist\MathanHub.exe"),
        (Join-Path $PSScriptRoot "dist\SmartBillingPOS.exe")
    )
    foreach ($cand in $candidates) {
        if (Test-Path $cand) {
            $exeList += Get-Item $cand
        }
    }
}

foreach ($exe in $exeList) {
    try {
        Write-Host "    Signing: $($exe.Name)..." -NoNewline
        $sig = Set-AuthenticodeSignature -FilePath $exe.FullName -Certificate $cert -HashAlgorithm SHA256
        if ($sig.Status -eq "Valid") {
            Write-Host " [VALID - SIGNED]" -ForegroundColor Green
        } else {
            Write-Host " [$($sig.Status)]" -ForegroundColor Yellow
        }
    } catch {
        Write-Host " [ERROR: $_]" -ForegroundColor Red
    }
}

Write-Host "`n[*] Verification Summary:" -ForegroundColor Yellow
foreach ($exe in $exeList) {
    $check = Get-AuthenticodeSignature -FilePath $exe.FullName
    Write-Host "    $($exe.Name): Status = $($check.Status) | Signer = $($check.SignerCertificate.Subject)"
}

Write-Host "`n[✓] Code signing and unblocking completed successfully!" -ForegroundColor Green
