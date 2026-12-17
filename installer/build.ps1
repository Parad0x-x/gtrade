# Builds installer\dist\gtrade-Setup.exe. Uses only what Windows ships (PowerShell, the .NET Framework C# compiler) and the
# official Python and Node.js downloads, checked against the hashes below. Run:
#   powershell -ExecutionPolicy Bypass -File installer\build.ps1
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Drawing, System.IO.Compression.FileSystem

$root = Split-Path $PSScriptRoot
$cache = "$PSScriptRoot\cache"; $dist = "$PSScriptRoot\dist"; $stage = "$dist\stage"
$tag = 'python314'
$files = @{
  'python.zip' = 'https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip', '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964'
  'node.exe'   = 'https://nodejs.org/dist/v26.15.0/win-x64/node.exe', '833569f1bb586ea2e7547383f02b5f1fc3fb70fd9204399c40625603c3794588'
  'node-LICENSE.txt' = 'https://raw.githubusercontent.com/nodejs/node/v26.15.0/LICENSE', '8e603aa87c70d36e497004f0dec63111511cb61b7d65ace12e10ea791599286c'
}
New-Item -ItemType Directory -Force $cache | Out-Null
foreach ($name in $files.Keys) {
  $url, $hash = $files[$name]
  if (-not (Test-Path "$cache\$name")) { Invoke-WebRequest -UseBasicParsing $url -OutFile "$cache\$name" }
  if ((Get-FileHash "$cache\$name").Hash -ne $hash) { throw "$name does not match its expected hash. Delete it from $cache and check the source." }
}

if (Test-Path $dist) { Remove-Item -Recurse -Force $dist }
New-Item -ItemType Directory -Force "$stage\python", "$stage\node", "$stage\app\hedge_desk\static" | Out-Null
[IO.Compression.ZipFile]::ExtractToDirectory("$cache\python.zip", "$stage\python")
# The only folders Python may load code from. This also makes it ignore any other Python on the PC.
Set-Content "$stage\python\$tag._pth" "$tag.zip", '.', '..\app' -Encoding ascii
Copy-Item "$cache\node.exe" "$stage\node\node.exe"
Copy-Item "$cache\node-LICENSE.txt" "$stage\node\LICENSE.txt"
# grokbot.mjs stays out: Grok Bot's rules appear to ban scripted control of its window.
Copy-Item "$root\hedge_desk\*.py", "$root\hedge_desk\coinbase.mjs" "$stage\app\hedge_desk"
Copy-Item "$root\hedge_desk\static\index.html" "$stage\app\hedge_desk\static"
Copy-Item "$root\portfolio.example.csv" "$stage\app\sample.csv"
Copy-Item "$root\settings.small.txt" "$stage\app\settings.txt"

# Icon: the face from the top of the page.
$bmp = New-Object Drawing.Bitmap 64, 64
$g = [Drawing.Graphics]::FromImage($bmp); $g.SmoothingMode = 'AntiAlias'; $g.Clear([Drawing.Color]::FromArgb(34, 37, 45))
$g.FillEllipse([Drawing.Brushes]::WhiteSmoke, 7, 11, 50, 42)
$dark = New-Object Drawing.SolidBrush ([Drawing.Color]::FromArgb(22, 24, 29))
$g.FillEllipse($dark, 24, 24, 8, 15); $g.FillEllipse($dark, 39, 24, 8, 15); $g.Dispose()
$png = New-Object IO.MemoryStream; $bmp.Save($png, [Drawing.Imaging.ImageFormat]::Png)
$ico = New-Object IO.BinaryWriter ([IO.File]::Create("$dist\icon.ico"))
$ico.Write([uint16]0); $ico.Write([uint16]1); $ico.Write([uint16]1); $ico.Write([byte]64); $ico.Write([byte]64); $ico.Write([uint16]0)
$ico.Write([uint16]1); $ico.Write([uint16]32); $ico.Write([uint32]$png.Length); $ico.Write([uint32]22); $ico.Write($png.ToArray()); $ico.Close()

$csc = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$flags = '/nologo', '/target:winexe', '/platform:x64', '/optimize', "/win32icon:$dist\icon.ico", "/win32manifest:$PSScriptRoot\app.manifest",
  '/r:System.IO.Compression.dll', '/r:System.IO.Compression.FileSystem.dll', '/r:Microsoft.CSharp.dll'
& $csc $flags "/out:$stage\gtrade.exe" "$PSScriptRoot\gtrade.cs"
if ($LASTEXITCODE) { throw 'Compile failed' }
[IO.Compression.ZipFile]::CreateFromDirectory($stage, "$dist\payload.zip")
& $csc $flags "/res:$dist\payload.zip,payload.zip" "/out:$dist\gtrade-Setup.exe" "$PSScriptRoot\gtrade.cs"
if ($LASTEXITCODE) { throw 'Compile failed' }
Remove-Item -Recurse -Force $stage, "$dist\payload.zip", "$dist\icon.ico"
Get-FileHash "$dist\gtrade-Setup.exe" | Format-List Hash, Path
