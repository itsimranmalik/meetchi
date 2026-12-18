# Builds small BitLocker test disks on Windows (run as Administrator; used by the BitLocker workflow).
$ErrorActionPreference = "Continue"
$out = Join-Path $PWD "out"; New-Item -ItemType Directory -Force $out | Out-Null
$methods = @("XtsAes128", "XtsAes256", "Aes128", "Aes256")
$info = @{}
foreach ($m in $methods) {
  $vhd = Join-Path $env:RUNNER_TEMP "bl_$m.vhd"
  if (Test-Path $vhd) { Remove-Item $vhd }
  $script = @"
create vdisk file="$vhd" maximum=96 type=fixed
select vdisk file="$vhd"
attach vdisk
create partition primary
format fs=ntfs quick label=BLTEST
assign letter=X
"@
  $script | Out-File -Encoding ascii "$env:RUNNER_TEMP\dp.txt"
  diskpart /s "$env:RUNNER_TEMP\dp.txt" | Out-Host
  python tests\bitlocker_files.py X:\ "$out\files_$m.json"
  $pw = ConvertTo-SecureString "Meetchi-test-1" -AsPlainText -Force
  try {
    Enable-BitLocker -MountPoint "X:" -EncryptionMethod $m -UsedSpaceOnly -RecoveryPasswordProtector -SkipHardwareTest -ErrorAction Stop | Out-Host
    Add-BitLockerKeyProtector -MountPoint "X:" -PasswordProtector -Password $pw | Out-Host
  } catch { Write-Host "Enable-BitLocker failed: $_"; manage-bde -on X: -RecoveryPassword -EncryptionMethod $m.ToLower() -UsedSpaceOnly | Out-Host }
  for ($i = 0; $i -lt 120; $i++) {
    $v = Get-BitLockerVolume -MountPoint "X:"
    if ($v.VolumeStatus -eq "FullyEncrypted") { break }
    Start-Sleep -Seconds 2
  }
  $v = Get-BitLockerVolume -MountPoint "X:"
  $rp = ($v.KeyProtector | Where-Object { $_.KeyProtectorType -eq "RecoveryPassword" }).RecoveryPassword
  Write-Host "$m status $($v.VolumeStatus) method $($v.EncryptionMethod) key $rp"
  $info[$m] = @{ recovery = "$rp"; password = "Meetchi-test-1"; status = "$($v.VolumeStatus)"; method = "$($v.EncryptionMethod)" }
  "select vdisk file=`"$vhd`"`ndetach vdisk" | Out-File -Encoding ascii "$env:RUNNER_TEMP\dp2.txt"
  diskpart /s "$env:RUNNER_TEMP\dp2.txt" | Out-Host
  Copy-Item $vhd "$out\bl_$m.vhd"
}
$info | ConvertTo-Json | Out-File -Encoding utf8 "$out\bitlocker.json"
Get-ChildItem $out | Out-Host
