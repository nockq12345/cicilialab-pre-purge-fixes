param(
  [string]$Out = "D:\xunlian\wt_home\state\_last_shot.jpg",
  [int]$MaxW = 1280,
  [int]$Quality = 60
)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$b = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size)
$w = $MaxW
$h = $b.Height
if ($b.Width -gt $w) { $h = [int]($b.Height * $w / $b.Width) } else { $w = $b.Width; $h = $b.Height }
$small = New-Object System.Drawing.Bitmap $w, $h
$g2 = [System.Drawing.Graphics]::FromImage($small)
$g2.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$g2.DrawImage($bmp, 0, 0, $w, $h)
$codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq "image/jpeg" }
$encParams = New-Object System.Drawing.Imaging.EncoderParameters 1
$encParams.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter ([System.Drawing.Imaging.Encoder]::Quality, [int]$Quality)
$small.Save($Out, $codec, $encParams)
$g.Dispose()
$g2.Dispose()
$bmp.Dispose()
$small.Dispose()
Write-Output ("ok " + $w + "x" + $h)
