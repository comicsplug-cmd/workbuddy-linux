# WorkBuddy for Linux

[![Latest release](https://img.shields.io/github/v/release/comicsplug-cmd/workbuddy-linux?style=flat-square&label=release)](https://github.com/comicsplug-cmd/workbuddy-linux/releases)
[![Build and release](https://github.com/comicsplug-cmd/workbuddy-linux/actions/workflows/release.yml/badge.svg)](https://github.com/comicsplug-cmd/workbuddy-linux/actions/workflows/release.yml)
[![Platform](https://img.shields.io/badge/platform-linux%20x86__64-informational?style=flat-square)](#requirements)
[![Packaging license](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

**Run the latest international [WorkBuddy](https://www.workbuddy.ai) desktop app on Linux.**

Tencent's official Linux build trails the macOS release by several versions — the
international Linux feed still serves 5.5.2 while macOS is on 5.12.x. This project
rebuilds each macOS release for Linux in CI using Tencent's own Linux Electron
runtime, then publishes installable Debian/Ubuntu packages and a portable archive.

> This is an unofficial community port. It is not affiliated with, endorsed by, or
> supported by Tencent. WorkBuddy itself remains proprietary software and still
> requires a WorkBuddy account.

![WorkBuddy sign-in screen on Linux](docs/screenshot.png)

## What you get

| | |
|---|---|
| **App** | WorkBuddy international edition, latest macOS release (whatever the feed serves) |
| **Runtime** | Tencent Electron 37.10.3 (Linux x64, ABI 136) from Tencent's Linux package |
| **Packages** | `.deb` for Debian/Ubuntu/Mint/Pop!_OS, portable `.tar.gz`, Arch recipe |
| **Updates** | Checked daily at 08:00 UTC+8; a new upstream version is rebuilt and released automatically |
| **Paths** | `workbuddy` command, `/opt/WorkBuddy`, profile in `~/.workbuddy` |

The application code, UI, CLI and prompts are the unmodified upstream macOS build.
Only one small Linux compatibility patch is applied (an IM startup guard falls back
to the upstream headless backend, because the enterprise IM SDK ships Windows/macOS
natives only). Everything else comes from the vendor or has an upstream fallback.

## Install

### Debian / Ubuntu / Linux Mint / Pop!_OS

Download the `.deb` from [Releases](https://github.com/comicsplug-cmd/workbuddy-linux/releases), then:

```sh
sudo apt install ./workbuddy_*_amd64.deb
```

`apt` pulls in the required GTK/Electron libraries. The package installs
`/opt/WorkBuddy`, the `workbuddy` launcher and a desktop entry. Upgrading is just
installing the newer `.deb`; `~/.workbuddy` is left alone.

When upgrading directly from Tencent's Debian package, its maintainer script stops
the running app and may force-stop it after five seconds. Finish and save active
tasks first, and back up `~/.workbuddy` plus any project folders stored elsewhere.

### Portable archive

The portable archive does not install the Chromium sandbox helper with root
ownership. For a supported sandboxed installation, use the `.deb`. Do not run
`sudo chown` or `sudo chmod` on files extracted from the archive.

Running the portable build with `--no-sandbox` disables Chromium's sandbox.
Use that only in a trusted, isolated environment.

```sh
tar -xzf workbuddy_*_amd64.tar.gz
cd WorkBuddy
./launch-workbuddy --no-sandbox
```

### Arch Linux / Manjaro

A verified portable archive is all the Arch recipe needs:

```sh
./scripts/build-arch.sh /path/to/workbuddy_*_amd64.tar.gz
```

This requires `makepkg`. The resulting package also goes to `dist/`.

## How it works

Every build is assembled from public, versioned inputs and verifies published
checksums or integrity metadata where available:

1. Query `https://www.workbuddy.ai/v2/update?platform=workbuddy-darwin-x64` for the
   latest macOS version, URL and SHA-256.
2. Download the macOS zip, verify the checksum, and read the Electron version from
   `Electron Framework.framework/.../Info.plist`.
3. Download the matching Tencent Linux `.deb` and verify it. Its Electron binary,
   loader fuses and native helpers are reused; its application code is not.
4. Replace the donor's bundled Node with the exact Node release the macOS app
   declares, fetched from nodejs.org and verified against `SHASUMS256.txt`.
5. Fetch ABI-matched native modules (`better-sqlite3`, `koffi`, `node-pty`,
   `node-screenshots`, the sandbox CLI and the agent harness) from their official
   sources, checking npm integrity or GitHub release asset SHA-256 metadata.
6. Apply the single Linux IM patch, repack `app.asar`, and write
   `port-manifest.json` with every input and version.
7. Run native-module checks, then launch under Xvfb and verify that the window, the
   background daemon and encrypted credential bootstrap all start.
8. Produce the `.deb` and `.tar.gz` with SHA-256 files.

If upstream changes a layout or a patch anchor, the build fails instead of shipping
a partially working package.

## Requirements

- Linux x86_64 with glibc, X11 or Wayland (through XWayland), and GTK3
- `libayatana-appindicator3` if you want the system-tray icon
- The `.deb` uses zstd compression and needs dpkg 1.21.18 or newer (Debian 12,
  Ubuntu 24.04 and later).
- No Node, Python or Electron installation is needed to *run* the app — everything
  is bundled

Only `amd64` is published. The scripts understand `arm64`, but Tencent's Linux ARM
runtime does not currently match the macOS build, so no ARM release is produced.

## Build from source

Requirements: Linux x86_64, Python 3.11+, Pillow (`python3-pil`), `curl`, `tar`
and `dpkg-deb`. Allow
about 10 GB of free disk for a fresh single build's extracted workspace and package
staging, about 2 GB of downloads, and 15–30 minutes on a typical connection.
Workspaces are retained under `work/` for local launch/debug, downloads remain in
`work/cache`, and packages remain in `dist/`; these accumulate across repeated
builds, so allow extra space or remove only specific generated artifacts you no
longer need. Failed runs can leave additional work directories.

```sh
git clone https://github.com/comicsplug-cmd/workbuddy-linux.git
cd workbuddy-linux

# unit tests
python3 -m unittest discover -s scripts -p 'test_*.py'

# full build: dist/*.deb and dist/*.tar.gz
./scripts/build-linux.sh
```

Useful environment variables: `ARCH=amd64`, `VERSION`, `SOURCE_URL` and
`SOURCE_SHA256` (to rebuild a specific release), `ELECTRON_VERSION` (must match the
macOS framework), `SOURCE_DATE_EPOCH` (override the upstream metadata timestamp used
for reproducible package timestamps), `WORKBUDDY_DISABLE_CODE_CACHE=1` (to troubleshoot
the V8 cache).

### Verify a build

```sh
# native modules, PTY and CLI under the bundled runtimes
work/current-amd64/WorkBuddy/resources/runtime/node/bin/node \
  scripts/verify-native.cjs work/current-amd64/WorkBuddy/resources/app.asar.unpacked --cli

# full smoke test: window, daemon, credential storage, idle CPU
node scripts/smoke-test.mjs work/current-amd64/WorkBuddy
```

The smoke test needs a display. On a headless machine install `xvfb` and set
`XVFB=/usr/bin/Xvfb`.

## Troubleshooting

**`The SUID sandbox helper binary was found, but is not configured correctly`**
Use the `.deb` package, which installs the sandbox helper with the required
ownership and permissions.

**Blank window or GPU crashes**
Try `workbuddy --disable-gpu`. This is usually a driver issue, not a packaging issue.

**No tray icon**
Install `libayatana-appindicator3-1`.

**The window icon does not group with the launcher in the taskbar**
The desktop entry uses `StartupWMClass=workbuddy`, which matches the app's
executable name. If your shell still shows a separate icon, click the window and
run `xprop WM_CLASS`, then set `StartupWMClass` in `WorkBuddy.desktop` to the
reported class and rebuild the package.

**Where is my data?**
Profile, sessions and settings live in `~/.workbuddy`. Removing it resets the app.

**A newer macOS version exists but no Linux release**
The daily job runs at 08:00 UTC+8. You can trigger it immediately from the Actions
tab (`Build and release Linux port` → *Run workflow*); set `force` to rebuild a
release that already exists.

## Credits

- [Tencent WorkBuddy China Linux update feed](https://copilot.tencent.com/v2/update?platform=workbuddy-linux-x64-deb)
  and [official product documentation](https://www.workbuddy.cn/docs/workbuddy/)
  — references for the Linux runtime and product behavior used by this port.
- [acgq/workbuddy-linux](https://github.com/acgq/workbuddy-linux) — the original
  Chinese-language Linux port this repository is derived from. The build and
  packaging scripts started there.
- Tencent for WorkBuddy and the Linux Electron runtime.
- The Electron project and the maintainers of the native modules used above.

## 中文说明

本仓库是 **WorkBuddy 国际版** 的 Linux 非官方移植。应用代码来自最新 macOS 国际版，
Electron 运行时和 Linux 原生组件来自腾讯官方 Linux 安装包；GitHub Actions 每天检查
上游版本，自动构建并提供 `.deb` 与便携压缩包。

如果你需要 **国内版**，或者想使用原作者维护的 AUR 包，请前往本项目的上游原作：
[acgq/workbuddy-linux](https://github.com/acgq/workbuddy-linux)。

## License

The build and packaging scripts in this repository are MIT-licensed; see
[LICENSE](LICENSE). WorkBuddy, its application resources and the Tencent Electron
runtime remain the property of Tencent and their respective rights holders. This
repository grants no additional license to them and redistributes the official
application resources unmodified apart from the compatibility patch described above.

If you are a rights holder and want a build removed, open an issue.
