# WinToIOSFlutter

**Build, sign, install, and live hot-reload Flutter apps on a physical iPhone or iPad from Windows — no Mac required.**

> **Physical iPhone / iPad Required:** Apple's iOS Simulator only runs on macOS, so there is **no iOS Simulator on Windows**. You must connect a **physical iPhone or iPad via USB** (with Developer Mode turned on and Apple's USB driver installed). *(Tip: use `flutter run -d windows` or `chrome` if you only want quick UI layout previews without a phone.)*

WinToIOSFlutter compiles your local Flutter project (including uncommitted changes) on free cloud macOS runners, signs the `.ipa` on Windows using a free Apple ID or paid developer certificate, installs it over USB, and attaches **`flutter attach`** for live **Hot Reload (`r`)**, **Hot Restart (`R`)**, and auto-reload on save (**`--watch`**).

---

## 1. Install Prerequisites (Windows)

### Before You Start
- **Windows 10 / 11** with `winget` (built-in) and an active internet connection.
- A **physical iPhone / iPad** with a data-capable USB cable.
- A **GitHub account** (free) + either a **Free Apple ID** or Paid Apple Developer account.

### Automatic Install (Skips Tools You Already Have)
Run this in PowerShell from **any folder** (no repo clone needed) — it runs [setup.ps1](setup.ps1) to install **Python 3.12**, **Git**, **GitHub CLI (`gh`)**, **iTunes** *(only for the background Apple USB driver — you never need to open iTunes)*, **`uv`**, **Docker Desktop**, and **`rcodesign.exe`** *(automatic iOS `.ipa` signer)*, skipping any tool already installed on your PC:

```powershell
irm https://raw.githubusercontent.com/nihhaall/WinToIOSFlutter/main/setup.ps1 | iex
```

*(If you already cloned the repo, you can run `powershell -ExecutionPolicy Bypass -File .\setup.ps1` instead, or add `-SkipDocker` if using a paid `.p12`.)*

> **During install:** Windows will show **Administrator (UAC) prompts** for iTunes, Visual C++ Redistributable, and Docker Desktop — click **Yes** to allow them.

### After `setup.ps1` Finishes (Important!)
1. **Close and reopen PowerShell** (restart your shell) so `PATH` updates take effect and `gh`, `uv`, `docker`, and `winToIOSFlutter` are recognized.
2. **If Docker Desktop asks to reboot Windows** (or enable WSL 2), restart your PC and launch **Docker Desktop** once before running Docker commands.

### Manual Download (No `winget` Installer)
Install **Flutter SDK** manually (and restart PowerShell afterward if you add it to `PATH`):

| Tool | What It's For | Official Download |
| :--- | :--- | :--- |
| **Flutter SDK** | Builds & hot-reloads your app | [docs.flutter.dev/install](https://docs.flutter.dev/install) |

*(Optional: `setup.ps1` auto-installs `rcodesign.exe`; if you prefer `zsign.exe`, place it at `$env:LOCALAPPDATA\winToIOSFlutter\bin\zsign.exe`.)*

---

## 2. One-Time Setup (Windows + iPhone)

1. **Verify IPA signer** (`setup.ps1` installs `rcodesign.exe` automatically; verify it works in PowerShell):
   ```powershell
   & "$env:LOCALAPPDATA\winToIOSFlutter\bin\rcodesign.exe" --version
   ```

2. **Connect & Prepare Your iPhone:**
   - Plug your iPhone into Windows via USB, unlock it, and tap **Trust This Computer**.
   - Enable Developer Mode on iPhone (**Settings → Privacy & Security → Developer Mode → ON**), then restart when prompted.
   *(If hidden, run `pymobiledevice3 amfi reveal-developer-mode` with the iPhone connected.)*

3. **Log in to GitHub CLI:**
   ```powershell
   gh auth login
   ```
   Press **Enter** through the prompts: `GitHub.com` → `HTTPS` → `Yes` → `Login with a web browser`, then authorize in your browser.
   *(Backup if `gh` isn't working: set `$env:GITHUB_TOKEN = "your_github_personal_access_token"` in PowerShell.)*

4. **Install `WinToIOSFlutter`** *(in a **restarted** PowerShell window so `uv` is on `PATH`)*:
   ```powershell
   uv tool install git+https://github.com/nihhaall/WinToIOSFlutter
   uv tool update-shell
   $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
   ```
   - *Backup if `uv` fails:* `pip install "winToIOSFlutter[watch] @ git+https://github.com/nihhaall/WinToIOSFlutter"`

5. **Choose Your Signing Method:**
   - **Free Apple ID (7-day cert):**
     1. Launch **Docker Desktop** and wait ~15–30 seconds until it says **Docker Desktop is running** (accept any initial setup prompt; reboot PC once if WSL 2 asks):
        ```powershell
        Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
        ```
     2. Pull the image (shows download progress) and start the Anisette v3 container:
        ```powershell
        docker pull dadoum/anisette-v3-server:latest
        docker run -d --name anisette -p 6969:6969 --restart always dadoum/anisette-v3-server:latest
        ```
        - *If `failed to connect to the docker API ... docker_engine`:* Docker Desktop is still starting (or closed) — open Docker Desktop, wait for the system tray icon to become ready, then retry.
        - *If container name `anisette` already exists:* run `docker start anisette`.
   - **Paid Apple Developer Account:** Keep your `.p12` certificate and `.mobileprovision` file ready.

---

## 3. Run Your Flutter App on iPhone (5 Minutes)

Open PowerShell inside your Flutter project folder (`pubspec.yaml` + `ios/`):

### Step 1 — Check Everything
```powershell
winToIOSFlutter doctor
```

### Step 2 — Initialize Your Project
```powershell
# Free Apple ID:
winToIOSFlutter init --patch-plist --apple-id your_email@icloud.com

# Paid Developer (.p12 + .mobileprovision):
winToIOSFlutter init --patch-plist --signing-mode p12 --p12 path\to\cert.p12 --mobileprovision path\to\profile.mobileprovision
```

### Step 3 — Push Workflow Once to GitHub
```powershell
git add .github/workflows/wintoios-build.yml wintoios.json
git commit -m "Add winToIOSFlutter iOS build workflow"
git push origin main
```
*(If your Flutter project is not on GitHub yet, create a private repo and push it in one command: `git init -b main; git add .; git commit -m "Initial commit"; gh repo create --private --source=. --remote=origin --push`.)*

### Step 4 — Build, Sign, Install & Hot Reload
```powershell
winToIOSFlutter run --rebuild --watch
```

### Step 5 — Trust Developer Profile on iPhone (First Install Only)
On the very first Free Apple ID install, iOS pauses launch until trusted:
1. Open **Settings → General → VPN & Device Management** on your iPhone.
2. Tap your Apple ID under **Developer App** → **Trust**.
3. `winToIOSFlutter` automatically detects this and retries launching without reinstalling.

While running: press **`r`** (Hot Reload), **`R`** (Hot Restart), **`q`** (Quit) — or just save any `.dart` file in `lib/` when `--watch` is enabled.

---

## 4. Zero-Waste CI & Budget Protection

> **GitHub Billing Tip:** On **private** repos, GitHub `macos-latest` runners count at **10×** (a 5-minute macOS build = 50 billed minutes of GitHub Free's 2,000 min/month). Keep a **`$0` Actions spending budget cap** in **GitHub Settings → Billing and plans → Budgets and alerts** so overages are blocked automatically.

How to minimize (or eliminate) cloud macOS build minutes:
- **Dart-only edits (`lib/**`) — `0 CI min`:** Run `winToIOSFlutter run --fast` (or `--watch`). No cloud build, no re-install — attaches Hot Reload directly in seconds.
- **7-day expiry OR Dart + Asset edits (`lib/**`, `assets/**`) — `0 CI min`:** Run `winToIOSFlutter run --install`. It runs `flutter build bundle` locally on Windows (~2s), updates `kernel_blob.bin` and assets inside your cached `dist/*-unsigned.ipa`, and re-signs for another 7 days via `zsign` — **no macOS cloud rebuild required!**
- **Auto Fast-Run:** Every build hashes native files (`ios/**`, `pubspec.lock`, `assets/**`, `wintoios.json`) in `.wintoios/state.json`. When only Dart code changed, `winToIOSFlutter run` defaults straight to **`[2] Fast Run`**, and `--rebuild` asks before burning CI minutes.
- **Alternative CI Providers:**
  - **Codemagic (500 real macOS min/mo, 1× multiplier):** [codemagic.io](https://codemagic.io/) — ~125 builds/mo free (`winToIOSFlutter init --provider codemagic --codemagic-app-id <APP_ID>` + `$env:CODEMAGIC_API_TOKEN`).
  - **Public GitHub Repo (`0 billed min`):** Public repositories have unlimited standard GitHub Actions runners *(only use for open-source apps — never commit secrets or private code to a public repo)*.
  - **Self-Hosted Mac Runner (`0 billed min`):** Set `"provider": "self-hosted"` in `wintoios.json`.

---

## 5. Command Cheat Sheet

| Command | Purpose | CI Cost |
| :--- | :--- | :-: |
| `winToIOSFlutter doctor` | Verify tools, USB driver, Developer Mode, DDI & budget | `0 min` |
| `winToIOSFlutter init` | Create `wintoios.json` & `.github/workflows/wintoios-build.yml` | `0 min` |
| `winToIOSFlutter run` | Smart interactive menu (defaults to Fast Run when safe) | `Auto` |
| `winToIOSFlutter run --rebuild` | Cloud macOS build → local sign → USB install → attach | `~30–50 billed min` |
| `winToIOSFlutter run --fast` | Launch already-installed app & attach Hot Reload | `0 min` |
| `winToIOSFlutter run --install` | Patch Dart/assets locally (~2s), re-sign & install cached IPA | `0 min` |
| `winToIOSFlutter run --watch` | Auto Hot Reload (`r`) whenever `.dart` files change | — |
| `winToIOSFlutter auth` | Pre-authenticate Apple ID (SRP + Anisette v3 + 2FA) | `0 min` |
| `winToIOSFlutter custom-device register` | Enable iPhone target in VS Code / Android Studio **F5** | `0 min` |
| `winToIOSFlutter telemetry on \| off` | Manage optional opt-in anonymous Firebase usage stats | `0 min` |
| `winToIOSFlutter tui` / `gui` | Launch Rich terminal dashboard or Tkinter desktop UI | `0 min` |

---

## 6. Quick Troubleshooting

- **`Virtual Machine Platform is not enabled` (Docker Desktop):** Open **PowerShell as Administrator** and run `Enable-WindowsOptionalFeature -Online -FeatureName VirtualMachinePlatform`, then **restart Windows** and reopen Docker Desktop.
- **`failed to connect to the docker API ... docker_engine`:** Docker Desktop is not running. Launch it (`Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"`), wait until it finishes starting, then re-run `docker run ...` (or `docker start anisette`).
- **`winToIOSFlutter` is not recognized:** Run `uv tool update-shell`, then close and reopen PowerShell (or run `$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"`).
- **No iOS Simulator:** Apple only ships iOS Simulator on macOS. On Windows, you need a physical iPhone/iPad over USB (use `flutter run -d windows` or `chrome` for quick non-device UI layout checks).
- **7-day Free Apple ID expiry / Dart-only updates:** You do **not** need `--rebuild`. Run `winToIOSFlutter run --install` to locally sync Dart/assets and re-sign your cached IPA for 7 more days in **0 CI minutes**, or `--fast` while within the 7-day window.
- **iPhone not detected:** Run `winget install -e --id Apple.iTunes` (or `9NP83LWLPZ9K`), unlock iPhone, tap **Trust This Computer**, and run `winToIOSFlutter doctor`.
- **Uncommitted changes:** `winToIOSFlutter` creates a temporary snapshot (`refs/wintoios/snap-*`) using an isolated git index and cleans it up automatically — `main` stays untouched.
- **Free Apple ID Bundle ID taken (`9401`):** Automatically rewrites to `com.wto.<hash>.<app>` when registering the App ID and signs with `-b`.
- **`.appex` extension errors on Free Apple ID:** Incompatible extensions are stripped cleanly with a warning (pass `--no-strip-extensions` to keep them).
- **Double-signed filenames:** `dist/` is cleaned automatically so outputs stay `<app>-signed.ipa`.

---

## 7. Privacy & Optional Telemetry

Telemetry is **disabled by default** (100% opt-in via `winToIOSFlutter telemetry on`, or suppress anytime with `WINTOIOS_NO_TELEMETRY=1`). When enabled, only anonymous CLI metadata (`install_id`, `app_version`, `os`, `provider`, `last_command`, `last_seen`, plus an optional `--email` only if you pass it) is written to Cloud Firestore using [firestore.rules](firestore.rules). Apple IDs, passwords, tokens, certificates, and device UDIDs are **never** collected.

---

## License

MIT — see [LICENSE](LICENSE).
