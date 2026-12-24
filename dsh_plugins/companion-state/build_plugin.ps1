# build_plugin.ps1 -- build companion-state plugin and deploy to dsh_home (pure ASCII)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$dest = 'D:\xunlian\dsh_home\profiles\headless\node_modules\dsh-plugin-companion-state\lib'

$tsc = Join-Path $root 'node_modules\typescript\bin\tsc'
Write-Host "[build] tsc $tsc -p tsconfig.json"
& node $tsc -p (Join-Path $root 'tsconfig.json')
if ($LASTEXITCODE -ne 0) { Write-Host "[build] tsc FAILED"; exit 1 }

$srcFiles = @('src\index.ts', 'src\state.ts')
$h = New-Object System.Text.StringBuilder
foreach ($f in $srcFiles) {
  $fp = Join-Path $root $f
  $fh = (Get-FileHash -Algorithm SHA256 -Path $fp).Hash.ToLower()
  [void]$h.Append($fh)
}
$sha = [System.Security.Cryptography.SHA256]::Create()
$bytes = [System.Text.Encoding]::ASCII.GetBytes($h.ToString())
$srcHash = ([System.BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').ToLower()
$builtAt = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
$info = @{ src_hash = $srcHash; built_at = $builtAt; files = $srcFiles } | ConvertTo-Json -Compress
[System.IO.File]::WriteAllText((Join-Path $root 'lib\build-info.json'), $info, (New-Object System.Text.UTF8Encoding($false)))

if (-not (Test-Path $dest)) { New-Item -ItemType Directory -Path $dest -Force | Out-Null }
foreach ($name in @('index.js', 'state.js', 'build-info.json')) {
  $src = Join-Path $root ('lib\' + $name)
  $dst = Join-Path $dest $name
  $same = $false
  if (Test-Path $dst) {
    $same = ((Get-FileHash -Algorithm SHA256 -Path $src).Hash -eq (Get-FileHash -Algorithm SHA256 -Path $dst).Hash)
  }
  if ($same) { Write-Host "[build] skip unchanged $name"; continue }
  $ok = $false
  for ($i = 0; $i -lt 12; $i++) {
    try {
      Copy-Item -Force $src $dst
      $ok = $true
      break
    } catch {
      Start-Sleep -Milliseconds 400
    }
  }
  if (-not $ok) { Write-Host "[build] COPY FAILED $name (file in use)"; exit 1 }
  Write-Host "[build] copied $name"
}

$srcH = (Get-FileHash -Algorithm SHA256 -Path (Join-Path $root 'lib\index.js')).Hash.ToLower()
$dstH = (Get-FileHash -Algorithm SHA256 -Path (Join-Path $dest 'index.js')).Hash.ToLower()
Write-Host "[build] src_hash=$srcHash built_at=$builtAt"
Write-Host "[build] lib\index.js=$srcH"
Write-Host "[build] deployed   =$dstH"
if ($srcH -ne $dstH) { Write-Host "[build] DEPLOY MISMATCH"; exit 1 }
Write-Host "[build] OK deployed to $dest"
exit 0
