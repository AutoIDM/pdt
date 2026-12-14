# More ways to install

The [Quick start](../README.md#quick-start) covers the standard installs. Use this page to pick an alternative method, update or uninstall pdt, or verify a release download.

## Choosing an install method

| Method | Best for | Needs admin? | How to update |
| --- | --- | --- | --- |
| [Windows MSI installer](#the-windows-installer) | Windows users who want a point-and-click install | No (per-user) | `pdt upgrade` |
| `winget install AutoIDM.pdt` | Windows users who manage tools with winget | No | `pdt upgrade` or `winget upgrade AutoIDM.pdt` |
| [PowerShell script](#windows-from-powershell) or shell script | Fast one-line install on Windows, macOS, or Linux | No | `pdt upgrade` |
| [`uv tool install pdt-cli`](#with-uv) | Machines that already have [uv](https://docs.astral.sh/uv/) | No | `pdt upgrade` |
| [From a git clone](#from-a-clone) | Contributors running straight from source | No | `git pull` |

## With uv

```bash
uv tool install pdt-cli
uv tool update-shell
```

`uv tool install` places the `pdt` command in uv's tool folder, and `uv tool update-shell` adds that folder to your `PATH`. Because terminal windows that were already open do not pick up `PATH` changes, open a new terminal before running `pdt`. To update later, run `pdt upgrade`.

## Windows, from PowerShell

Paste these lines into PowerShell to install `uv` and `pdt` and use them immediately in the same window:

```powershell
winget install --id astral-sh.uv -e --architecture x64
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
uv tool install pdt-cli
uv tool update-shell
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
pdt --version
```

The `--architecture x64` flag installs the x64 build of `uv` even on Windows ARM64, because every package pdt depends on has a prebuilt x64 wheel while some do not yet ship ARM64 wheels. Because `winget` and `uv tool update-shell` update `PATH` for future windows only, each `$env:Path = ...` line reloads `PATH` into the current PowerShell window. Any other PowerShell window that was already open needs the same reload line or a restart.

## The Windows installer

The [pdt installer](https://github.com/AutoIDM/pdt/releases/latest/download/pdt-windows-x64.msi) installs pdt for your user account only, so it does not require administrator rights. It installs `pdt` and `uv`, adds `pdt` to your `PATH`, and sets up Python 3.12 and pdt. Open a new PowerShell window afterwards and run `pdt init`. If the computer was offline during install, the first `pdt` command finishes setup once you are online.

To uninstall pdt on Windows, open **Settings > Apps > Installed apps** and uninstall pdt. That removes `%LOCALAPPDATA%\AutoIDM\pdt` while leaving the Python managed by `uv` intact.

## From a clone

Clone this repository and run `./pdt` (or `.\pdt.bat` on Windows). It installs `uv` automatically if needed and gives you the exact same commands.

## Check a download

Every release artifact (the MSI installer, `pdt-windows-x64.zip`, `pdt.exe` inside it, `install.sh`, `install.ps1`, and the PyPI wheel and source archive) includes a GitHub build provenance attestation proving GitHub Actions built it from a commit in this repository.

To verify a file you downloaded, install the [GitHub CLI](https://cli.github.com/) and run:

```bash
gh attestation verify <file> --repo AutoIDM/pdt
```

The command prints the commit and workflow that produced the file, and fails if the file was modified after the build.
