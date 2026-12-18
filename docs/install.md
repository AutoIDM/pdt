# More ways to install

The [Quick Start](../README.md#quick-start) covers the usual way. These are the others.

## With uv

```
uv tool install pdt-cli
uv tool update-shell
```

`uv tool install` puts the `pdt` command in uv's tool folder. `uv tool update-shell` adds that folder to your PATH if it is not there yet. A terminal window that was already open does not see a PATH change, so open a new window before you type `pdt`. To update pdt later, run `pdt upgrade`.

## Windows, from PowerShell

Paste these lines into PowerShell. They install `uv` and pdt, and they work in the window you type them in:

```powershell
winget install --id astral-sh.uv -e --architecture x64
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
uv tool install pdt-cli
uv tool update-shell
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
pdt --version
```

`--architecture x64` installs the x64 `uv` also on Windows ARM64, because an x64 Python has a wheel for every package pdt needs and an ARM64 Python does not. `winget` and `uv tool update-shell` change the PATH for new windows only. Each `$env:Path = ...` line reads the new PATH into the current window. Another PowerShell window that was open before the install does not find `uv` or `pdt` until you paste the same line into it or open a new window.

## The Windows installer

The [pdt installer](https://github.com/AutoIDM/pdt/releases/latest/download/pdt-windows-x64.msi) installs pdt for your user only, so it does not ask for administrator rights. It installs `pdt` and `uv`, adds `pdt` to your PATH, and sets up Python 3.12 and pdt. Then open a new PowerShell window and run `pdt init`. If the computer had no network during the install, the first `pdt` command finishes the setup. To remove pdt, open **Settings > Apps > Installed apps** and uninstall pdt. This removes the pdt files in `%LOCALAPPDATA%\AutoIDM\pdt` but keeps the Python that uv installed.

## From a clone

Clone this repository and run `./pdt` (or `.\pdt.bat` on Windows). It installs `uv` for you if you do not have it. Every way gives you the same commands.

A pdt run from a clone, or installed from one with `uv tool install --editable <clone>`, may hold code that no release has yet, so `pdt --version` says how far past the last release it is: `0.1.20.dev22+gf2ea047` is 22 commits after 0.1.19, at commit `f2ea047`, and ends in `.dirty` when the clone has changes not yet committed. A release says just its number, such as `0.1.19`. New apps still pin the release the clone came from, because a dev version is not on PyPI, and `pdt upgrade` leaves a pdt installed from a clone as it is: update the clone with git.

## Check a download

Each release file (the installer, `pdt-windows-x64.zip`, the `pdt.exe` inside it, `install.sh`, `install.ps1`, and the PyPI wheel and source archive) has a build provenance attestation. It proves that GitHub Actions built the file from a commit of this repository. To check a file you downloaded, run `gh attestation verify <file> --repo AutoIDM/pdt` with the [GitHub CLI](https://cli.github.com/). The command prints the commit and the workflow that built the file, and fails if the file changed after the build.
