# WinToIOSFlutter

**Build, sign, install, and live hot-reload Flutter apps on a physical iPhone or iPad directly from Windows — no Mac required.**

WinToIOSFlutter compiles your local Flutter project (including uncommitted changes) on free cloud macOS runners, signs the `.ipa` locally on Windows (using a **Free Apple ID** or a paid `.p12`), installs it over USB, and attaches **`flutter attach`** for live **Hot Reload (`r`)**, **Hot Restart (`R`)**, and auto-reload on save (**`--watch`**).

---

## Table of Contents

1. [How It Works (Visual Overview)](#how-it-works-visual-overview)
2. [Requirements & Known Limitations](#requirements--known-limitations)
3. [Step-by-Step Windows Installation](#step-by-step-windows-installation)
4. [One-Time Phone & Windows Setup](#one-time-phone--windows-setup)
5. [Choose Your Cloud CI Builder (GitHub vs Codemagic vs Self-Hosted)](#choose-your-cloud-ci-builder)
6. [Choose Your iOS Signing Method (Free Apple ID vs Paid `.p12`)](#choose-your-ios-signing-method)
7. [Run Your First Flutter App on iPhone](#run-your-first-flutter-app-on-iphone)
8. [Everyday Workflow & Adding More Projects](#everyday-workflow--adding-more-projects)
9. [IDE Integration, TUI & Desktop GUI](#ide-integration-tui--desktop-gui)
10. [Command & File Reference](#command--file-reference)
11. [Troubleshooting](#troubleshooting)
12. [Privacy, Telemetry & License](#privacy-telemetry--license)

---

## How It Works (Visual Overview)

```mermaid
flowchart LR
    A["Windows PC (Flutter code + uncommitted edits)"] -->|"1. Ephemeral git snapshot (main untouched)"| B["Cloud macOS Runner (GitHub / Codemagic / Self-Hosted)"]
    B -->|"2. flutter build ios --debug --no-codesign"| C["Windows dist/*-unsigned.ipa"]
    C -->|"3. Local signing (Free Apple ID / Paid .p12)"| D["Signed .ipa"]
    D -->|"4. USB Install + DDI Mount (pymobiledevice3)"| E["Physical iPhone / iPad"]
    E <-->|"5. Live Hot Reload & Logs (flutter attach)"| A
```

### Daily Menu Decision Guide

```text
What changed since your last run?
 ├── Only Dart code (lib/**)          ──▶ [2] Fast Run (0 CI min, ~3 sec, Hot Reload!)
 ├── Assets / fonts OR 7-day expired  ──▶ [3] Re-sign & Install IPA (0 CI min, ~5-10 sec)
 └── Native iOS / pubspec.lock / ios/ ──▶ [1] Build & Run (Cloud macOS build, ~3-10 min)
```

---

## Requirements & Known Limitations

Read this before starting so there are no surprises:

### 1. Hardware & OS Requirements
| Requirement | Details |
| :--- | :--- |
| **Windows PC** | Windows 10 or 11 with `winget` and internet access |
| **Physical iPhone / iPad** | **Required.** Apple only ships the iOS Simulator on macOS, so **there is no iOS Simulator on Windows**. Use `flutter run -d windows` or `chrome` if you only want quick layout previews without a phone. |
| **Data-capable USB cable** | Needed for USB device detection, installation, and debugging |

### 2. Free Apple ID vs Paid Apple Developer Limitations
| Feature | Free Apple ID (No \$99/yr fee) | Paid Apple Developer (\$99/yr `.p12`) |
| :--- | :--- | :--- |
| **App Expiration** | **Expires every 7 days** *(renew locally in ~5s with `[3] Re-sign & Install` — 0 CI min)* | **1 year** |
| **Max Active Certs / Apps** | Apple limits free accounts to **~2 development certificates** and **3 active sideloaded apps** per device (error `7460` if exceeded) | No free-tier 3-app cap |
| **Bundle ID Conflicts** | If `com.example.app` is already claimed globally, WinToIOSFlutter auto-rewrites it to `com.wto.<hash>.<app>` | Uses your exact Bundle ID |
| **Extensions (`.appex` / Widgets / Share)** | **Unsupported on Free Apple IDs** — automatically stripped when signing (disable with `--no-strip-extensions`) | Fully supported |
| **Restricted Capabilities** | Push Notifications, iCloud, App Groups, Apple Pay, Associated Domains, and Watch apps are **not available** on free provisioning profiles | Fully supported |
| **Extra Tool Needed** | Local **Docker Desktop + Anisette v3** recommended *(automatically falls back to public SideStore Anisette v3 servers if Docker/VT-x is unavailable)* | **No Docker needed** (`setup.ps1 -SkipDocker`) |
| **First-Launch Trust** | Must tap **Trust** in iOS *Settings → General → VPN & Device Management* once | Trusted automatically |

### 3. Cloud CI & Workflow Limitations
- **Debug / USB Development Only:** Built for local development and debugging (`--debug --no-codesign`). Submitting release builds to **App Store / TestFlight** still requires Xcode on macOS or a release signing CI pipeline.
- **GitHub Actions `10×` Private Repo Multiplier:** On **private** GitHub repos, `macos-latest` consumes **10 billed minutes per 1 real build minute** against GitHub Free's 2,000 min/month quota (public repos are unlimited/free). **Use Codemagic** if you work on a private company repository.
- **GitHub Actions First-Run Requirement:** GitHub requires `.github/workflows/wintoios-build.yml` to exist on your repo's default branch (`main`/`master`) once. `winToIOSFlutter run` will offer to upload it automatically on first run if your token has the `workflow` scope.
- **iOS 17+ Developer Disk Image:** iOS 17+ devices require an internet connection when mounting the Developer Disk Image (DDI) for the first time after a reboot so Apple can personalize the signature.
- **iOS 14+ Local Network Permission:** `flutter attach` discovers the Dart VM Service via Bonjour (`_dartobservatory._tcp`). Always pass `--patch-plist` during `init` so iOS permits local discovery.

---

## Step-by-Step Windows Installation

### Step 1 — Run the Automatic Installer
Open **PowerShell** in any folder (no repo clone required) and run:

```powershell
irm https://raw.githubusercontent.com/nihhaall/WinToIOSFlutter/main/setup.ps1 | iex
```

<details>
<summary>What <code>setup.ps1</code> installs (and optional flags)</summary>

`setup.ps1` automatically skips tools you already have and installs missing ones:
- **Python 3.12** (3.11+ required)
- **Git for Windows**
- **GitHub CLI (`gh`)**
- **Official Apple iTunes** *(includes **Apple Mobile Device Service**, the USB driver for iPhone — you never need to open iTunes itself)*
- **`uv`** *(fast Python CLI manager)*
- **Docker Desktop** *(for Free Apple ID Anisette v3; skip with `-SkipDocker` if using a paid `.p12`)*
- **`rcodesign.exe`** *(installed to `%LOCALAPPDATA%\winToIOSFlutter\bin\rcodesign.exe`)*

If you cloned this repo locally, you can pass switches:
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -CheckOnly   # Preview what is missing
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipDocker  # Skip Docker (paid .p12 users)
```

</details>

> **During installation:**
> - Click **Yes** on Windows **Administrator (UAC)** prompts.
> - When the **iTunes** installer opens, click **Next → Install → Finish** (then close iTunes if it launches).

### Step 2 — Install Flutter SDK
Download and install **Flutter SDK** from [docs.flutter.dev/install](https://docs.flutter.dev/install) and add `<flutter>\bin` to your Windows `PATH`.

### Step 3 — Restart PowerShell (and Windows if Prompted)
1. **Close PowerShell completely and open a new PowerShell window** so `PATH` changes take effect (`gh`, `uv`, `docker`, `flutter`).
2. **Restart Windows** if **iTunes** or **Docker Desktop / WSL 2** asked for a reboot.

### Step 4 — Install `WinToIOSFlutter` CLI
Run in your **new** PowerShell window:

```powershell
uv tool install git+https://github.com/nihhaall/WinToIOSFlutter
uv tool update-shell
$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
```

*(Backup if `uv` fails: `pip install "winToIOSFlutter[watch] @ git+https://github.com/nihhaall/WinToIOSFlutter"`)*  
*(To update later: `uv tool install --force git+https://github.com/nihhaall/WinToIOSFlutter`)*

---

## One-Time Phone & Windows Setup

### 1. Verify Code Signer & Apple USB Driver
```powershell
& "$env:LOCALAPPDATA\winToIOSFlutter\bin\rcodesign.exe" --version
Get-Service "Apple Mobile Device Service"
```
- `Apple Mobile Device Service` status must be **`Running`**.
- *If the service is missing:* run Apple's full standalone iTunes installer (Microsoft Store / silent `winget` installs often skip the USB driver):
  ```powershell
  winget uninstall -e --id Apple.iTunes --interactive
  curl.exe -L -o "$env:TEMP\iTunes64Setup.exe" "https://www.apple.com/itunes/download/win64"
  Start-Process -FilePath "$env:TEMP\iTunes64Setup.exe" -Wait
  ```
  Restart Windows if prompted.
- *If Status is `Stopped`:* run `Start-Service "Apple Mobile Device Service"` in **PowerShell as Administrator**.

### 2. Prepare Your iPhone / iPad
1. Plug your iPhone/iPad into Windows using a **data-capable USB cable**.
2. Unlock the screen and tap **Trust This Computer** (enter your passcode).
3. Turn on **Developer Mode**: **Settings → Privacy & Security → Developer Mode → ON**.
4. **Restart your iPhone** when prompted, unlock it, and tap **Turn On**.  
   *(If Developer Mode is hidden in Settings, run `pymobiledevice3 amfi reveal-developer-mode` while plugged in.)*

---

## Choose Your Cloud CI Builder

WinToIOSFlutter supports three macOS build backends. Pick the one that fits your project:

| Provider | Free Quota | Rate on Private Repos | Best For |
| :--- | :--- | :--- | :--- |
| **GitHub Actions** *(Default)* | 2,000 min/mo *(public = unlimited)* | **10×** (~20–40 iOS builds/mo) | Personal repos & open-source apps |
| **Codemagic** | **500 min/mo** | **1×** (~100–125 iOS builds/mo) | **Private company repos** (uses 0 company GitHub minutes!) |
| **Self-Hosted Mac** | Unlimited | **0 billed min** | Teams that already have an idle Mac on the network |

---

### Option A: GitHub Actions (Default)
1. Log in with GitHub CLI:
   ```powershell
   gh auth login
   ```
   Choose `GitHub.com` → `HTTPS` → `Yes` → `Login with a web browser`.
   > **Tip:** Make sure your token has the `workflow` scope so `winToIOSFlutter` can auto-upload `.github/workflows/wintoios-build.yml` to your default branch on first run:
   > ```powershell
   > gh auth refresh -s workflow
   > ```
2. *(Optional)* Protect yourself from unexpected charges by setting a **`$0` spending limit** in **GitHub → Settings → Billing and plans → Budgets and alerts**.

---

### Option B: Codemagic (Recommended for Private Company Repos)
Using Codemagic gives you **500 free 1× macOS minutes/month** on your own Codemagic account without consuming any of your company organization's GitHub Actions minutes. **No Mac needed.**

#### 1. Add your repository on Codemagic
1. Sign in to [codemagic.io](https://codemagic.io/) with GitHub and click **Add application**.
2. Connect your repository using **either**:
   - **GitHub** *(if you own the repo or your company GitHub admin approves the Codemagic app)*, **or**
   - **HTTPS/SSH** *(instant, no org admin approval required!)*:
     - **Repository access:** `Private repository`
     - **Repository URL:** `https://github.com/<org>/<repo>.git`
     - **Username:** your GitHub username
     - **Personal access token:** Create a **Tokens (classic)** PAT at `github.com/settings/tokens` with the **`repo`** scope checked *(recommended over fine-grained tokens for organization repos)*.
     - **Project type:** Select **Flutter** → **Finish: Add application**.
3. Copy your **Codemagic App ID** from the browser URL:
   `https://codemagic.io/app/<YOUR_APP_ID>/settings`
4. Copy your **Codemagic API Token**:
   Click **Account settings** (bottom-left) → **Integrations** → **Codemagic API** → copy token.

#### 2. Per-User Team Setup (Every Developer Uses Their Own Codemagic Account!)
Each developer on a team can connect the same repo to their own personal Codemagic account:
- Run `winToIOSFlutter init --provider codemagic` (or pick **`[4] Configure CI Provider & Keys`** in `winToIOSFlutter run`).
- Your **Codemagic App ID** (per-project) and **API Token** are stored locally on your PC in `%LOCALAPPDATA%\winToIOSFlutter\config.json` — teammates don't overwrite each other's IDs even if `wintoios.json` is committed to git!
- You can also override anytime via PowerShell environment variables:
  ```powershell
  $env:CODEMAGIC_APP_ID = "your_app_id"
  $env:CODEMAGIC_API_TOKEN = "your_api_token"
  ```

---

### Option C: Self-Hosted Mac Runner (`0 CI min`)
Attach any spare Mac as a GitHub Actions self-hosted runner on your repo, then initialize with `--provider self-hosted` (or switch via `[4] Configure CI Provider & Keys`).

---

## Choose Your iOS Signing Method

### Option A: Free Apple ID (7-Day Certificate — \$0)
1. Start **Docker Desktop** and wait ~15–30 seconds until the engine icon shows running:
   ```powershell
   Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
   ```
   > **If Docker shows `Virtual Machine Platform is not enabled` or WSL is missing:**  
   > Open **PowerShell as Administrator**, run:
   > ```powershell
   > Enable-WindowsOptionalFeature -Online -FeatureName VirtualMachinePlatform
   > wsl.exe --install
   > ```
   > Then **restart Windows** and launch Docker Desktop again.
2. Start the local **Anisette v3** server (required once; auto-restarts on boot):
   ```powershell
   docker pull dadoum/anisette-v3-server:latest
   docker run -d --name anisette -p 6969:6969 --restart always dadoum/anisette-v3-server:latest
   ```
   *(If `anisette` container already exists: `docker start anisette`. If Docker Desktop cannot run on your PC — e.g. CPU Virtualization VT-x is disabled in BIOS — `winToIOSFlutter` will automatically offer to use a live public SideStore Anisette v3 server instead!)*
3. *(Optional)* Pre-authenticate your Apple ID now (or let `run` prompt you):
   ```powershell
   winToIOSFlutter auth --apple-id your_email@icloud.com
   ```

### Option B: Paid Apple Developer Account (`.p12` + `.mobileprovision`)
No Docker or Anisette needed. Keep your `.p12` certificate and `.mobileprovision` profile paths ready (you can pass `--p12-password` or set `$env:WINTOIOS_P12_PASSWORD`).

---

## Run Your First Flutter App on iPhone

Open PowerShell inside your Flutter project folder (must contain `pubspec.yaml` and `ios/`):

### Step 1 — Run Doctor
```powershell
winToIOSFlutter doctor
```
Make sure all required checks are green (Flutter SDK, Git, Signer, Apple Mobile Device Service, Connected iPhone, Developer Mode, Developer Disk Image).

### Step 2 — Initialize the Project
Pick the command matching your CI provider and signing mode:

```powershell
# GitHub Actions + Free Apple ID:
winToIOSFlutter init --patch-plist --apple-id your_email@icloud.com

# Codemagic (recommended for private company repos) + Free Apple ID:
winToIOSFlutter init --patch-plist --provider codemagic --apple-id your_email@icloud.com

# Paid Apple Developer (.p12 + .mobileprovision):
winToIOSFlutter init --patch-plist --signing-mode p12 --p12 path\to\cert.p12 --mobileprovision path\to\profile.mobileprovision
```
- If you picked `--provider codemagic`, it prompts for your **Codemagic App ID** right away (or you can press Enter to set it per-user later).
- If you picked GitHub Actions and `.github/workflows/wintoios-build.yml` isn't on GitHub's default branch yet, `winToIOSFlutter run` will offer to upload it automatically on Step 3.

### Step 3 — Build, Sign, Install & Hot Reload
```powershell
winToIOSFlutter run
```
You'll see the interactive menu:
```text
╭──────────────────────────────────── winToIOSFlutter ────────────────────────────────────╮
│ Select an action:                                                                       │
│   [1] Build & Run (Remote macOS snapshot -> Sign -> Install -> Debug)                   │
│   [2] Fast Run - Skip Build & Install (0 CI min; launch installed app & attach)         │
│   [3] Re-sign & Install Existing IPA (Use latest dist/*-unsigned.ipa)                   │
│   [4] Configure CI Provider & Keys (GitHub / Codemagic App ID & API Token)              │
│   [5] Doctor (Check tools & connected iPhone)                                           │
│   [6] Quit                                                                              │
╰─────────────────────────────────────────────────────────────────────────────────────────╯
```
1. Choose **`[1]`** for your very first run *(or **`[4]`** first if you still need to enter your Codemagic App ID & API Token)*.
2. Watch the cloud macOS build finish, sign locally on Windows, and install onto your iPhone.
3. **First-time Free Apple ID Trust (iPhone):** If iOS pauses launch, open **Settings → General → VPN & Device Management** on your iPhone → tap your Apple ID → **Trust**. WinToIOSFlutter automatically retries launching!
4. Enjoy live debugging: press **`r`** (Hot Reload), **`R`** (Hot Restart), **`q`** (Quit), or run with `--watch` for automatic reload on save!

---

## Everyday Workflow & Adding More Projects

### Everyday Development Cheat Sheet
- **95% of your day (Dart/UI edits):** Run **`winToIOSFlutter run --fast --watch`** (or choose **`[2] Fast Run`**).
  - Uses **0 CI minutes**, launches in seconds, and hot-reloads whenever you save `.dart` files in `lib/`.
- **Asset/font changes OR every 7 days when Free Apple ID expires:** Choose **`[3] Re-sign & Install Existing IPA`** (`winToIOSFlutter run --install`).
  - Uses **0 CI minutes** — locally runs `flutter build bundle` (~2s), updates `kernel_blob.bin` + assets inside `dist/*-unsigned.ipa`, and re-signs for another 7 days!
- **Only when adding/updating native iOS plugins (`pubspec.yaml`, `ios/`, `Podfile`, `Info.plist`):** Choose **`[1] Build & Run`**.
  - WinToIOSFlutter hashes native files in `.wintoios/state.json` and automatically defaults to **`[2] Fast Run`** whenever no native changes are detected.

### Running a 2nd or 3rd Flutter Project
Your Windows prerequisites, USB driver, Docker/Anisette, Apple ID session, and **Codemagic API Token** are **already saved globally** — you never have to repeat them!

Inside any new Flutter project folder:
1. *(If using Codemagic)* Add the new repo on [codemagic.io](https://codemagic.io/) and copy its new App ID.
2. Run:
   ```powershell
   winToIOSFlutter run
   ```
   On an uninitialized Flutter project, `winToIOSFlutter run` automatically runs first-time auto-setup (`wintoios.json`, CI workflows, and `ios/Runner/Info.plist` Bonjour keys without touching Android or Dart code), then pick **`[1] Build & Run`** once for the new project and **`[2] Fast Run`** daily!

---

## IDE Integration, TUI & Desktop GUI

### VS Code / Android Studio `F5` (`custom-device`)
Register your iPhone as a Flutter custom device so it appears in `flutter devices` and IDE device selectors:
```powershell
winToIOSFlutter custom-device register
flutter devices
```
*(Manage anytime with `winToIOSFlutter custom-device status` or `unregister`.)*

### Interactive TUI & Desktop GUI
- **Terminal Dashboard Loop:** `winToIOSFlutter tui`
- **Desktop GUI (Tkinter):** `winToIOSFlutter gui` *(Doctor, Init, Build & Run, Fast Run, Re-sign & Install with live log viewer)*

---

## Command & File Reference

### CLI Commands
| Command | Purpose | CI Cost |
| :--- | :--- | :-: |
| `winToIOSFlutter doctor` | Check tools, USB driver, Developer Mode, DDI & budget | `0 min` |
| `winToIOSFlutter init` | Create `wintoios.json` & CI workflow files (`--patch-plist`, `--provider`, `--signing-mode`) | `0 min` |
| `winToIOSFlutter run` | Smart interactive menu (`[1]`–`[6]`, defaults to Fast Run when safe) | `Auto` |
| `winToIOSFlutter run --rebuild` | Cloud macOS build → local sign → USB install → attach (`-y` skips prompts) | `~3–10m` |
| `winToIOSFlutter run --fast` | Launch installed app & attach Hot Reload (`--watch` auto-reloads on save) | `0 min` |
| `winToIOSFlutter run --install` | Sync Dart/assets locally (~2s), re-sign & install cached IPA (`--no-sync-bundle` skips sync) | `0 min` |
| `winToIOSFlutter auth` | Authenticate Apple ID (SRP + Anisette v3 + 2FA) or `--clear` cached session | `0 min` |
| `winToIOSFlutter custom-device register \| unregister \| status` | Manage `~/.flutter_custom_devices.json` for VS Code / Android Studio | `0 min` |
| `winToIOSFlutter telemetry on \| off \| status` | Manage optional opt-in anonymous Firebase telemetry | `0 min` |
| `winToIOSFlutter tui` / `gui` | Launch interactive terminal dashboard or Tkinter desktop app | `0 min` |

### Key Environment Variables
| Variable | Purpose |
| :--- | :--- |
| `CODEMAGIC_APP_ID` | Per-user override for Codemagic App ID (takes priority over saved config) |
| `CODEMAGIC_API_TOKEN` | Per-user Codemagic API token override |
| `GITHUB_TOKEN` / `GH_TOKEN` | GitHub PAT fallback if `gh auth login` isn't used |
| `WINTOIOS_P12_PASSWORD` | Password for paid `.p12` certificate |
| `WINTOIOS_APPLE_PASSWORD` | Non-interactive Apple ID password (optional) |
| `WINTOIOS_ZSIGN_PATH` | Custom path to `zsign.exe` |
| `WINTOIOS_NO_TELEMETRY=1` | Suppress telemetry completely |

### Where Data & Files Are Stored
- **Inside your Flutter project:**
  - `wintoios.json` — Project CI provider, repo, bundle ID, and workflow settings
  - `.github/workflows/wintoios-build.yml` / `codemagic.yaml` — Cloud build definitions
  - `dist/*-unsigned.ipa` & `dist/*-signed.ipa` — Cached build artifacts (auto-cleaned so names never stack)
  - `.wintoios/state.json` — Local native file hash & last installed device/bundle state
- **Globally on Windows (`%LOCALAPPDATA%\winToIOSFlutter\`):**
  - `config.json` — Per-user settings (Apple ID, Anisette URL, per-project `codemagic_app_ids`, `codemagic_api_token`)
  - `accounts/`, `certs/`, `profiles/` — Cached Apple ID session, dev certs, and `.mobileprovision` files
  - `bin/` — `rcodesign.exe` / `zsign.exe`
  - `usage.json` — Monthly local CI minute tracking

---

## Troubleshooting

<details>
<summary><strong>GitHub workflow <code>wintoios-build.yml</code> was not found (HTTP 404)</strong></summary>

GitHub Actions requires `.github/workflows/wintoios-build.yml` to exist on the default branch (`main`/`master`) once.
- When `winToIOSFlutter run` asks `Upload .github/workflows/wintoios-build.yml to main on GitHub now and continue? [y/n]`, press **`y`**.
- If your token lacks permission, run `gh auth refresh -s workflow` (or commit & push `.github/workflows/wintoios-build.yml` to `main` manually).

</details>

<details>
<summary><strong>Codemagic: GitHub App shows yellow <code>request</code> badge or private org repo isn't visible</strong></summary>

- Either ask your company's GitHub Org Admin to approve the app at `https://github.com/organizations/<ORG>/settings/installations`, **or**
- In Codemagic's **Connect repository** dialog, choose **HTTPS/SSH**, paste `https://github.com/<ORG>/<REPO>.git`, enter your GitHub username, and use a **Classic Personal Access Token** (`Tokens (classic)`) with the **`repo`** scope (fine-grained tokens owned by your personal account cannot see org private repos without org approval).

</details>

<details>
<summary><strong><code>usbmuxd is unreachable</code> or <code>Apple Mobile Device Service</code> missing</strong></summary>

Microsoft Store / silent `winget` iTunes installs skip `AppleMobileDeviceSupport64.msi`. Run:
```powershell
winget uninstall -e --id Apple.iTunes --interactive
curl.exe -L -o "$env:TEMP\iTunes64Setup.exe" "https://www.apple.com/itunes/download/win64"
Start-Process -FilePath "$env:TEMP\iTunes64Setup.exe" -Wait
```
Restart Windows if prompted, then verify with `winToIOSFlutter doctor`.

</details>

<details>
<summary><strong>Docker Desktop: <code>Virtual Machine Platform is not enabled</code> or <code>docker_engine</code> error</strong></summary>

- **Virtual Machine Platform / WSL missing:** Open **PowerShell as Administrator**, run:
  ```powershell
  Enable-WindowsOptionalFeature -Online -FeatureName VirtualMachinePlatform
  wsl.exe --install
  ```
  **Restart Windows**, then open Docker Desktop.
- **<code>failed to connect to the docker API ... docker_engine</code>:** Docker Desktop isn't running yet. Start Docker Desktop, wait ~20 seconds until the engine icon shows running, then run `docker start anisette` (or `docker run ...`).

</details>

<details>
<summary><strong>iPhone not detected, Developer Mode missing, or DDI mount fails</strong></summary>

1. Use a **data-capable USB cable** (some charge-only cables won't pass data).
2. Unlock iPhone and tap **Trust This Computer**.
3. If Developer Mode isn't visible in **Settings → Privacy & Security**, run `pymobiledevice3 amfi reveal-developer-mode` via USB.
4. For **iOS 17+** DDI mount errors, ensure your Windows PC has active internet access (Apple personalizes the DDI signature online) and the phone screen is unlocked.

</details>

<details>
<summary><strong>Apple Portal errors: <code>7460</code> (max certs), <code>9401</code> (bundle ID), or 7-day expiry</strong></summary>

- **Error `7460` (max development certificates reached):** Free Apple accounts usually allow at most 2 active dev certs on Apple's servers. Revoke an unused dev certificate (e.g. via Xcode or another Apple tool) or wait for an older 7-day cert to expire — or use a separate Free Apple ID. *(Avoid deleting `%LOCALAPPDATA%\winToIOSFlutter\certs\` while a valid cert is still cached, as that forces requesting another cert from Apple.)*
- **Error `9401` (bundle ID taken):** Handled automatically — WinToIOSFlutter rewrites it to `com.wto.<hash>.<app>` and signs with `-b`.
- **7-day Free Apple ID expiry:** Do **not** run `--rebuild`. Run `winToIOSFlutter run --install` (`[3] Re-sign & Install`) to re-sign your cached IPA locally in **0 CI minutes**.
- **<code>winToIOSFlutter</code> command not recognized:** Run `uv tool update-shell` and **restart PowerShell**, or run `$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"`.

</details>

---

## Privacy, Telemetry & License

- **Optional Telemetry (Disabled by Default):** 100% opt-in via `winToIOSFlutter telemetry on` (or suppress anytime with `WINTOIOS_NO_TELEMETRY=1`). When enabled, only anonymous CLI metadata (`install_id`, `app_version`, `os`, `provider`, `last_command`, `last_seen`, plus an optional `--email` only if explicitly passed) is sent using [firestore.rules](firestore.rules). **Apple IDs, passwords, API tokens, certificates, and device UDIDs are never collected.**
- **License:** MIT — see [LICENSE](LICENSE).
