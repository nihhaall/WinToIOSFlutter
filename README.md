# winToIOSFlutter

**Free, open-source Windows-to-iOS Flutter build, code-signing, installation, and live hot-reload CLI (plus TUI & lightweight GUI) — with NO Mac required.**

Build your local Flutter working tree (including uncommitted changes) on free GitHub Actions `macos-latest` runners, sign the resulting unsigned Debug `.ipa` locally on Windows using either a **Free Apple ID** (SRP + Anisette v3 + 7-day dev cert) or your own **Paid `.p12` + `.mobileprovision`**, install directly onto your USB-connected iPhone/iPad via `pymobiledevice3`, and attach `flutter attach` for **Hot Reload (`r`), Hot Restart (`R`), DevTools, and `--watch` auto-reload**.

---

## 5-Minute Quickstart (Beginners)

### 1. Install Apple USB Drivers on Windows
Your Windows PC needs Apple's `usbmuxd` / **Apple Mobile Device Service** so `pymobiledevice3` can talk to your iPhone over USB:
- **Option A (Recommended):** Install **iTunes for Windows** (classic desktop installer from Apple — *not* needed to stay open, it installs Apple Mobile Device Support) or install **Apple Devices** from the Microsoft Store.
- Plug your iPhone into Windows with a data-capable USB cable, unlock the iPhone, and tap **Trust This Computer**.

### 2. Enable Developer Mode on Your iPhone (iOS 16+)
1. Open **Settings → Privacy & Security → Developer Mode**.
2. Toggle **Developer Mode** ON, restart your iPhone when prompted, and confirm **Turn On** after reboot.
*(If Developer Mode isn't visible yet, plug in the iPhone and run `pymobiledevice3 amfi reveal-developer-mode`.)*

### 3. Install `winToIOSFlutter` & `zsign.exe`
Requires **Python 3.11+**, **Flutter**, **Git**, and **GitHub CLI (`gh`)** (or `GITHUB_TOKEN`).

```powershell
# Using uv (recommended) or pipx / pip
uv tool install git+https://github.com/your-org/winToIOSFlutter
# OR locally from source:
pip install -e ".[watch]"
```

Place **`zsign.exe`** (Windows build from `zhlynn/zsign` or `mega6453/zsign-Windows-dadoum`) in:
- `%LOCALAPPDATA%\winToIOSFlutter\bin\zsign.exe` (or anywhere on `PATH`).
*(Optional fallback: `rcodesign.exe` from `indygreg/apple-codesign` is also auto-detected.)*

### 4. Set Up Signing (Free Apple ID OR Paid `.p12`)
- **Free Apple ID (7-day certificates):**
  Start a local **Anisette v3** server (Docker one-liner) or point `anisette_url` in `wintoios.json` to any Anisette v3 server:
  ```powershell
  docker run -d --name anisette -p 6969:6969 dadoum/anisette-v3-server
  ```
- **Paid Apple Developer Account (`.p12` + `.mobileprovision`):**
  Pass `--signing-mode p12 --p12 path\to\cert.p12 --mobileprovision path\to\dev.mobileprovision` to `init` or `run`.

### 5. Run `doctor`, `init`, and `run`!
Inside your Flutter project directory:

```powershell
# 1. Verify Flutter, Git, GitHub auth, zsign, usbmuxd, Developer Mode & DDI mount
winToIOSFlutter doctor

# 2. Generate wintoios.json and .github/workflows/wintoios-build.yml
winToIOSFlutter init --patch-plist

# 3. Commit & push the workflow file once so GitHub Actions can dispatch it
git add .github/workflows/wintoios-build.yml wintoios.json
git commit -m "Add winToIOSFlutter macOS build workflow"
git push origin main

# 4. Build, Sign, Install, Launch & Hot Reload!
winToIOSFlutter run --rebuild --watch
```

> **Zero-Waste CI & Budget Safety:** GitHub `macos-latest` runners use a **10x minute multiplier** (a 5-minute build consumes 50 billed minutes of GitHub Free's 2,000 min/month). Keep a **`$0` Actions budget cap** in **GitHub Settings → Billing and plans → Budgets and alerts** so overages are blocked automatically.
> - Only editing Dart files (`lib/**`)? `winToIOSFlutter run` detects unchanged native files via `.wintoios/state.json` and automatically defaults to **`[2] Fast Run` (0 CI minutes)**.
> - Need more macOS minutes? Set `"provider": "codemagic"` (500 real 1x macOS min/month) or `"provider": "self-hosted"` (0 billed minutes) in `wintoios.json` (or `winToIOSFlutter init --provider codemagic`).

### 6. Trust Your Developer Profile on iPhone (First Install Only)
On the very first install with a Free Apple ID, iOS requires trusting your certificate:
1. Open **Settings → General → VPN & Device Management**.
2. Tap your Apple ID under **Developer App**, then tap **Trust**.
3. `winToIOSFlutter` detects the first-launch pause automatically, displays this reminder, and retries launching and attaching without reinstalling!

---

## Commands & Modes

| Command | Purpose |
| --- | --- |
| `winToIOSFlutter doctor` | Verifies `flutter`, `git`, `gh`/token, `zsign`, `usbmuxd`, connected iPhone, iOS 17+ RSD tunnel readiness, Developer Mode, and auto-mounts DDI. |
| `winToIOSFlutter init` | Creates `wintoios.json` and `.github/workflows/wintoios-build.yml`; checks `ios/Runner/Info.plist` for iOS 14+ Bonjour keys (`--patch-plist` adds them). |
| `winToIOSFlutter run` | Opens interactive menu (`[1] Build & Run`, `[2] Fast Run`, `[3] Re-sign & Install`, `[4] Doctor`). |
| `winToIOSFlutter run --rebuild` | Cleans `dist/`, pushes temporary snapshot (never touches `main`), builds unsigned Debug `.ipa` on `macos-latest`, signs via `zsign`, installs, launches via DVT, and attaches debugger. |
| `winToIOSFlutter run --fast` | Skips GitHub build & install; launches already-installed app via DVT and attaches `flutter attach`. |
| `winToIOSFlutter run --install` | Re-signs and installs the latest `dist/*-unsigned.ipa` without triggering a remote macOS build. |
| `winToIOSFlutter run --watch` | Adds automatic hot reload (`r`) whenever `.dart` files in `lib/` change, while keeping interactive `r` / `R` / `q` active. |
| `winToIOSFlutter auth` | Pre-authenticates Apple ID (SRP-6a + Anisette v3 + 2FA) and caches session metadata in `%LOCALAPPDATA%\winToIOSFlutter\`. |
| `winToIOSFlutter custom-device register` | Registers your iPhone in `~/.flutter_custom_devices.json` and enables `flutter config --enable-custom-devices` for VS Code / Android Studio **F5**. |
| `winToIOSFlutter tui` / `gui` | Launches Rich TUI or lightweight Tkinter desktop window. |

---

## Architecture

```text
src/wintoios/
├── cli/                # Typer CLI, interactive menu, and run orchestration
├── gui/                # Optional lightweight Tkinter desktop UI
├── github_builder/     # Isolated GIT_INDEX_FILE snapshot ref + GitHub Actions workflow API
├── apple_auth/         # Pure-Python RFC5054 SRP-6a (s2k/s2k_fo), Anisette v3, 2FA, QH65B2 portal
├── signer/             # RSA/CSR/PKCS12 generation, .mobileprovision parser, dist/ cleanup, zsign
├── device_bridge/      # pymobiledevice3 doctor, DDI auto-mount, install, DVT launch, syslog, USB forward
├── flutter_attach/     # Dart VM Service URI regex parser, 60s trust-retry, flutter attach --watch, custom-device
└── workflow_templates/ # Packaged .github/workflows/wintoios-build.yml template
```

### How Uncommitted Local Changes Are Built Without Polluting `main`
`github_builder/snapshot.py` copies your repository state into an isolated temporary `GIT_INDEX_FILE`, stages tracked and untracked (non-gitignored) changes while excluding `dist/`, writes a detached commit with `git write-tree` / `git commit-tree`, and pushes it to `refs/wintoios/snap-<run_id>`. Your `main` branch and local git status stay completely clean, and both the workflow's `if: always()` cleanup step and the CLI's `finally` block delete the temporary ref automatically.

---

## Troubleshooting

- **iOS 17+ DDI / DVT commands fail on Windows:** `pymobiledevice3` 4+/11+ automatically establishes a no-admin pure-Python userspace RemoteXPC/RSD tunnel over USB. Ensure your iPhone is unlocked, **Developer Mode** is enabled, and you have internet access the first time DDI is downloaded/personalized.
- **Bundle ID fails on Free Apple ID (`resultCode 9401`):** Free accounts cannot register bundle IDs already claimed globally (like `com.example.*`). `winToIOSFlutter` automatically derives a deterministic personal ID (`com.wto.<teamhash>.<app>`), registers it, and rewrites `-b` during `zsign`.
- **Nested `.appex` extension warnings:** Free Apple ID provisioning profiles cannot sign embedded Widgets / Share / Notification Extensions with App Groups. `winToIOSFlutter` warns clearly and strips incompatible `.appex` folders by default (`--no-strip-extensions` disables stripping).
- **No `*-signed-signed.ipa` filenames:** `clean_dist_directory` removes stale IPAs in `dist/` and `canonical_signed_ipa_path` normalizes output to `<app>-signed.ipa`.
