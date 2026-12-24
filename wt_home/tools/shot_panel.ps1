Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$procs = Get-CimInstance Win32_Process | Where-Object {
  $_.Name -eq 'electron.exe' -and $_.CommandLine -notmatch '--type=' -and $_.CommandLine -match 'panel_app'
}
if (-not $procs) { 'panel app not running'; exit 1 }
$proc = Get-Process -Id $procs.ProcessId
$h = $proc.MainWindowHandle
'pid=' + $procs.ProcessId + ' hwnd=' + $h

$sig = '[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);' +
       '[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);' +
       '[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);' +
       'public struct RECT { public int L; public int T; public int R; public int B; }'
$t = Add-Type -MemberDefinition $sig -Name 'W' -Namespace 'UIW' -PassThru
[UIW.W]::ShowWindow($h, 9) | Out-Null
[UIW.W]::SetForegroundWindow($h) | Out-Null
Start-Sleep -Milliseconds 900

$r = New-Object UIW.W+RECT
[UIW.W]::GetWindowRect($h, [ref]$r) | Out-Null
'rect=' + $r.L + ',' + $r.T + ' ' + ($r.R - $r.L) + 'x' + ($r.B - $r.T)

$bmp = New-Object System.Drawing.Bitmap(($r.R - $r.L), ($r.B - $r.T))
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($r.L, $r.T, 0, 0, $bmp.Size)
$bmp.Save('D:\xunlian\wt_home\state\_panel_win.png', [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
'saved _panel_win.png'
