$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Install-Pdt {
    $PdtVersion = ''
    $UvVersion = '0.13.5'
    $UvSha256 = 'a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a'

    $uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
    if (-not $uv) {
        Write-Host "uv is not installed; installing uv $UvVersion..."
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $work = Join-Path ([IO.Path]::GetTempPath()) "pdt-uv-$([guid]::NewGuid())"
        New-Item -ItemType Directory $work | Out-Null
        try {
            $zip = Join-Path $work 'uv.zip'
            Invoke-WebRequest "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip" -OutFile $zip -UseBasicParsing
            $hash = (Get-FileHash $zip -Algorithm SHA256).Hash
            if ($hash -ne $UvSha256) { throw "the uv $UvVersion download has SHA256 $hash, not $UvSha256." }
            Expand-Archive $zip $work
            $bin = if ($env:UV_INSTALL_DIR) { $env:UV_INSTALL_DIR } else { Join-Path $HOME '.local\bin' }
            New-Item -ItemType Directory -Force $bin | Out-Null
            Copy-Item (Join-Path $work 'uv.exe'), (Join-Path $work 'uvx.exe') $bin
            $uv = Join-Path $bin 'uv.exe'
        } finally {
            Remove-Item -Recurse -Force $work
        }
    }

    $spec = if ($PdtVersion) { "pdt-cli==$PdtVersion" } else { 'pdt-cli' }
    & $uv tool install --upgrade --python 3.12 $spec
    if ($LASTEXITCODE) { throw "uv tool install exited with code $LASTEXITCODE." }
    & { $ErrorActionPreference = 'Continue'; & $uv tool update-shell 2>&1 | Out-Null }

    $bin = & $uv tool dir --bin
    $pdt = Join-Path $bin 'pdt.exe'
    Write-Host ''
    Write-Host "Installed pdt $(& $pdt --version) at $pdt"
    if (($env:Path -split ';') -contains $bin) {
        Write-Host 'Next, run: pdt init my-jobs'
    } else {
        Write-Host 'Next, open a new terminal window and run: pdt init my-jobs'
    }
}

Install-Pdt
