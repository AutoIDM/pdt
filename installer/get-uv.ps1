param(
  [Parameter(Mandatory)][string]$Out
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# The x64 uv gives an x64 Python, which has a wheel for every package pdt needs, also on Windows ARM64.
$UvVersion = '0.13.5'
$UvSha256 = 'a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a'

$work = Join-Path ([IO.Path]::GetTempPath()) "pdt-uv-$([guid]::NewGuid())"
New-Item -ItemType Directory -Force $work, $Out | Out-Null
$zip = Join-Path $work 'uv.zip'
Invoke-WebRequest "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip" -OutFile $zip
$hash = (Get-FileHash $zip -Algorithm SHA256).Hash
if ($hash -ne $UvSha256) { throw "uv $UvVersion zip has SHA256 $hash, not $UvSha256" }
Expand-Archive $zip (Join-Path $work 'uv')
Copy-Item (Join-Path $work 'uv\uv.exe') $Out
# uv's MIT license requires every copy of uv.exe to carry its license text.
Invoke-WebRequest "https://raw.githubusercontent.com/astral-sh/uv/$UvVersion/LICENSE-MIT" -OutFile (Join-Path $Out 'uv-LICENSE-MIT.txt')
