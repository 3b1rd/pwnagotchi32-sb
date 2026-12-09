# User Entry Point

- [Flashing](#flashing)
- [IP and SSH Configuration](#ip-and-ssh-configuration)
- [File Paths](#file-paths)
- [Terminal Commands](#terminal-commands)
- [Operating Modes](#operating-modes)
- [AI Pauses](#ai-pauses)
- [Pwngrid Integration](#pwngrid-integration)
- [Plugins](#plugins)
- [System Resilience & SD Protection](#system-resilience--sd-protection)
- [Troubleshooting & Diagnostics](#troubleshooting--diagnostics)
- [System Architecture & Hardware Updates](#system-architecture--hardware-updates)

## Flashing
The easiest way is to use [**Raspberry Pi Imager**](https://raspberrypi.com); everything there is extremely straightforward and doesn't require instructions.

## IP and SSH Configuration
To connect to your Pwnagotchi, plug the device into your computer's data port and configure your OS network adapter settings:
* **Share your Internet connection** from your main internet adapter to the Pwnagotchi adapter (Remote NDIS/USB Ethernet).
* Assign a static IP to the Pwnagotchi network interface:
  * **IP address:** `10.0.0.1`
  * **Subnet mask:** `255.255.255.0`

Once configured, you can access the device using the following credentials:
* **SSH Connection:** `ssh pi@10.0.0.2` (Default password: `raspberry`)
* **Web UI:** Navigate to `http://10.0.0.2:8080` in your browser.

## File Paths
You can manage your device settings and files using the following paths:
* `/etc/pwnagotchi/config.toml` - User configuration file for editing.  
*Note: You can easily generate or update this file interactively using the `pwnygen` terminal command.*
* `/etc/pwnagotchi/default.toml` - Automatically regenerated config used for viewing default parameters.
* `/home/pi/handshakes/` - Default handshakes folder location. It is configured with full read/write permissions for all users, making file transfers via SSH or SFTP clients (like FileZilla) seamless.
* `/home/pi/custom_plugins/` - Directory for your custom plugins.

## Terminal Commands
You can interactively manage the core features, battery power modules, and states of your device directly from the CLI using the following built-in commands:
* `pwnygen` - The most essential; opens a menu: **1** creates or modifies your config.toml, **2** sets the **active Wi-Fi interface** (internal chip or a USB adapter, 2.4 GHz, 5 GHz or both - see *Active Wi-Fi Interface* below). `sudo pwnygen 1` / `sudo pwnygen 2` skip the menu. Option 1 generates your config.toml. Answers are validated (screen model list via `?`, FPS, ports, API keys, URLs), the generated TOML is checked before writing, and the previous config is saved as `config.toml.bak-<timestamp>`. It also covers notifications (with handshake alerts and the daily digest), wpa-sec, GPS, portrait mode, memtemp, AI epochs on screen and session stats. You also pick your battery board there (PiSugar, UPS Lite or UPS HAT (C)); for PiSugar it installs the bundled power management packages, triggering interactive **debconf** terminal windows to select your hardware revision.
* `pwnystatus` - Displays the current operational status, active modes, and health metrics of the unit.
* `pwnyauto` - Forces the device back into automatic scanning and network interaction mode.
* `pwnykill` - Safely stops the main Pwnagotchi processes, AI scripts, and active routines.
* `pwnylog` - Launches a real-time terminal output stream for monitoring system and service logs.

## Operating Modes
The Pwnagotchi operates in several modes depending on its state and the AI status:

### Standard Modes
* **AUTO**: The default automated mode where the device independently scans for networks and handshakes.
* **MANU**: Manual mode, activated when connecting via computer, allowing manual control and stopping automatic scanning.

### New Modes
* **WAIT**: Displayed during the initial bootstrapping process on Epoch 0, such as setting up PyTorch dependencies or generating Pwnagotchi RSA keys.
* **EVAL**: Neural network inference mode. In this state, the AI is actively running its pre-trained model to make real-time decisions based on past experience, optimizing its behavior without modifying the underlying weights.
* **LEARN**: Active training mode. The AI is processing new data in real time, progressing through pure training epochs to adjust its neural network weights and adapt to the environment.

## AI Pauses
The system logic handles automatic pauses during operation based on specific conditions:
* **Home Networks & Bored/Sad Triggers**: The unit automatically pauses training when any Wi-Fi networks specified in your `home_networks` list are detected, or when it enters a `bored` or `sad` state.
* **Why it Pauses**: Stationary time and dead zones heavily corrupt policy training. Continuous learning at home creates severe sampling bias, causing the model to mistake a single static environment for a general pattern.

## Pwngrid Integration
The network reporting system has been overhauled to drastically improve user experience and performance:
* **Modern API Backend**: The original grid API has been replaced with the modern `opwngrid.xyz` platform.
* **Under-the-Hood Overhaul**: The core plugin architecture, internal reporting server, and binary components have been completely re-engineered.
* **Process Isolation & Smart Caching**: Data processing is now decoupled from the main loops. This architectural separation and aggressive caching eliminate the legacy system lag and idle bugs that previously caused freezes or slow performance at the beginning of a new epoch.

### Pwngrid stability (32.236)
The whole pwngrid stack (`pwngrid` binary service, `pwnagotchi/grid.py`, the `grid` plugin, identity handling) was reviewed. Main fixes:
* **Identity safety**: an I/O error (full or read-only SD card) while reading keys used to delete `id_rsa`, which changes your unit's fingerprint. Keys are now only ever moved aside (`*.corrupt-<time>`) when they are really invalid, and key generation is bounded instead of looping forever.
* **Re-advertising**: pwngrid-peer keeps the advertisement only in memory, so after any restart the unit stayed invisible until pwnagotchi restarted. The poller now detects a returning peer and sends it again; a short outage no longer reports every friend as lost.
* **Reports**: an ESSID containing `_` made the plugin crash on every cycle and stopped all later reports; new handshakes were also hidden after you deleted old ones. A report is only marked as sent when pwngrid really accepted it.
* **No more stalls**: the connectivity check no longer blocks the main loop (DNS timeouts were ineffective) or web requests, and the auto-restart of `pwngrid-peer` only acts after repeated refusals, never during an update or while the monitor interface is missing, and checks that the restart worked.
* **Less log spam**: repeated errors are logged once per minute; HTTP bodies are no longer dumped; an `iface.env` aware `pwngrid-peer.service` creates its log directory.

### Active Wi-Fi Interface (32.236)
`sudo pwnygen 2` lists the Wi-Fi adapters found (driver, internal/USB, bands, monitor support), lets you pick one and the band (2.4 GHz, 5 GHz or both), asks for your country code (needed for 5 GHz) and writes `/etc/pwnagotchi/iface.env` plus the drop-in `/etc/pwnagotchi/conf.d/iface.toml` (interface names, watchdog and the channel list; channels the adapter cannot transmit on are left out, 6 GHz is not used). It can restart bettercap, pwngrid-peer and pwnagotchi for you. With a USB adapter the internal chip stays untouched; the watchdog no longer runs the Broadcom recovery for it and restarts bettercap if the dongle disappears. To go back, delete both files and restart. These changes also touch `/usr/bin/pwnlib`, `bettercap-launcher` and `pwngrid-peer.service`, which auto-update does not replace: on an existing install run `sudo python3 setup.py install` from the repository (pwnygen warns if they are old).

### Dark web UI (32.236)
With `ui.invert = true` the web interface (all tabs, and pages served by plugins) uses a dark theme. Text drawn by plugins on the e-ink/OLED screen follows the inverted colors as well.

### Battery Center (32.236)
`battery-center` replaces `pisugarx`, `ups_lite` and `ups_hat_c`: one plugin, one setting.
```toml
[main.plugins.battery-center]
enabled = true
ups = "pisugar"   # pisugar (2 / 2 Plus / 3) | ups_lite | ups_hat_c | auto
```
The percentage is shown the same way and in the same place for every board (`BAT`, or `CHG` while charging); the optional clock (`datetime_enabled`, `datetime_position`, `datetime_format`) is unchanged. A single background thread reads the board, so drawing the screen never waits for I2C. Old `pisugarx`, `ups_lite` and `ups_hat_c` sections are translated automatically (with a warning). Low-battery shutdown (`lowpower_shutdown`, `lowpower_shutdown_level`) now works for all boards and needs three consecutive low readings while not charging. Author: 3b1rd (hardware code credits are kept in the plugin header).

## Plugins
Countless fixes have been implemented across the entire plugin ecosystem. Since it is impossible to list every tweak, you can check full details in the [main image repository](https://github.com/3b1rd/pwnagotchi32-sb/) or browse comprehensive descriptions in the [dedicated plugins repository](https://github.com/3b1rd/pwnagotchi32-plugins/).

### Bluetooth Tethering & Status UI
The ultra-lightweight `bt-pan` script manages background Bluetooth NAP auto-connections via `bluetoothctl` (perfect for handling dynamic phone IPs like the Pixel 10 Pro), while the `control` plugin aggregates these metrics to map them straight onto your display. 

1. **Pair your phone via CLI:**
   ```bash
   sudo bluetoothctl
   scan on
   pair XX:XX:XX:XX:XX:XX
   trust XX:XX:XX:XX:XX:XX
   exit
   ```
2. **Enable both modules in `/etc/pwnagotchi/config.toml`:**
   ```toml
   [main.plugins.bt-pan]
   enabled = true
   dhcp = true
   interval = 60

   [main.plugins.control]
   enabled = true
   iface = true
   iface_pos = "5,32"
   blinds = true
   blinds_pos = "50,32"
   wan = true
   wan_pos = "100,0"
   ip = true
   ip_pos = "0,96"
   uptime = false
   uptime_pos = "0,110"
   net_check_interval = 30
   ```

When connected, the `control` UI automatically updates the status line to `WAN: BT` and displays the dynamic Bluetooth IP address. This allows you to immediately access the Pwnagotchi Web UI at port `8080` right from your phone's browser on the move. Set `ai_epochs = true` to show the lifetime number of AI training epochs (`AGE`, read from `brain.json`, position `ai_epochs_pos`, default `125,96`). Set `uptime = true` to also show how long the unit has been running since its last boot (`up:2d03h`, `up:45m`, ...), handy for spotting a watchdog-triggered reboot at a glance.

### Notifications & Daily Digest

Three subsystems (`watchdog`, `auto-update`, `battery-center`) can push a short, best-effort notification through a shared `pwnagotchi.notify` helper whenever something important happens: a watchdog-triggered reboot (or a suppressed one, when the reboot budget is exhausted), an applied update, or a critical-battery shutdown. It is disabled by default and adds nothing to the UI; it simply fires a background HTTP request, so it can never block or crash the caller.

1. **Enable it in `/etc/pwnagotchi/config.toml`:**
   ```toml
   [main.notify]
   enabled = true
   webhook_url = ""        # POSTs {"title", "message"} as JSON to any generic webhook
   ntfy_topic = ""         # or push a plain message to https://ntfy.sh/<topic> (or your own server)
   ntfy_server = "https://ntfy.sh"
   timeout = 8
   ```
   Fill in `webhook_url`, `ntfy_topic`, or both - whichever you have set up.

2. **Daily Digest** (`daily-digest` plugin) rides on the same helper: once a day, at a configurable time, it sends a one-line summary of the unit's health - uptime, handshakes captured in the last 24h, and watchdog reset count.
   ```toml
   [main.plugins.daily-digest]
   enabled = true
   hour = 9
   minute = 0
   ```

3. **Handshake alerts** (option of the same `daily-digest` plugin, new in 32.235) push a short message when new handshakes are captured. Events are batched (one message per `alert_interval` seconds, default 5 minutes) so a busy spot never floods your phone, and by default each AP is reported once per session. Set `digest = false` if you want only the alerts and no daily summary.
   ```toml
   [main.plugins.daily-digest]
   enabled = true
   digest = true               # the once-a-day summary
   handshake_alerts = true
   alert_interval = 300        # minimum seconds between alerts
   alert_max_names = 5         # AP names listed per message
   alert_include_ssid = true   # false = report BSSIDs only
   alert_unique_only = true    # report each AP once per session
   ```

### Auto-Update

The `auto-update` plugin checks for updates when internet access is available. It supports GitHub Releases for `bettercap` and `pwngrid`, plus source-based updates for the Pwnagotchi package, the bundled `pwnagotchi` and `pwnygen` executables and the Python dependencies (prebuilt wheels, see below).

The bundled executables are downloaded from `bin/pwnagotchi` and `bin/pwnygen` in the configured repository and installed to `/usr/local/bin/`. Package, executable and wheel update states are tracked independently.

**Python wheels.** The plugin reads `requirements.txt` from the same commit, skips lines whose environment marker does not match the device (for example the `armv6l` torch wheels on other boards), and compares every requirement with what is installed. A package that is missing or whose version does not satisfy the requirement is installed with `pip install --only-binary=:all:` - only ready-made wheels from PyPI/piwheels (or the direct `https://...whl` URL from `requirements.txt`), nothing is ever compiled on the Pi. Packages are installed one by one, so a missing wheel for one of them does not block the rest; failed ones are retried on the next check. Wheels are installed before the package code, and the service is restarted afterwards.

1. **Enable it in `/etc/pwnagotchi/config.toml`:**
   ```toml
   [main.plugins.auto-update]
   enabled = true
   interval = 1
   install = true
   token = ""
   reboot = false
   update_pwnagotchi = true
   update_wheels = true
   pwnagotchi_repo = "3b1rd/pwnagotchi32-sb"
   pwnagotchi_branch = "main"
   ```
   If the plugin is not included in your image, copy `auto-update.py` to `/home/pi/custom_plugins/`.

2. **Key options:**
   - `interval` - check interval in hours; required.
   - `install` - set to `true` to install updates automatically, or `false` to report available updates only.
   - `token` - optional GitHub API token.
   - `reboot` - defaults to `false`; source-based updates restart the Pwnagotchi service instead of rebooting the device.
   - `update_pwnagotchi` - enables updates for the Python package and the bundled `pwnagotchi`/`pwnygen` executables.
   - `update_wheels` - with `update_pwnagotchi`, also bring the Python dependencies in line with `requirements.txt` (default `true`).
   - `wheel_index` - optional extra pip index URL for wheels (the image already uses piwheels through `/etc/pip.conf`).
   - `pwnagotchi_repo` / `pwnagotchi_branch` - source repository and branch; default to `3b1rd/pwnagotchi32-sb` and `main`.
   - `pwnagotchi_dir` - optional override for the installed Python package directory.
   - `work_dir` - optional staging directory; defaults to `/opt/auto-update`.
   - `repos` - optional override for the `bettercap` and `pwngrid` release repositories.

**Update targets:**

| Component | Source | Default destination |
|---|---|---|
| `bettercap`, `pwngrid` | Their GitHub Releases | `/usr/local/bin/` |
| Pwnagotchi package | Latest commit on the configured branch | Detected installed `pwnagotchi/` package |
| Python dependencies | `requirements.txt` of that commit, prebuilt wheels only | System Python (`pip`) |
| `pwnagotchi`, `pwnygen` | `bin/` at the selected repository commit | `/usr/local/bin/` |

**Safety and recovery:**

- Release binaries require a matching SHA256 checksum and must pass ELF validation.
- Source-based executables are validated before installation and receive executable permissions.
- The package is syntax-checked before replacement. Previous files are backed up, and the updater attempts to roll back failed replacements.
- Update state is tracked separately, so a failed target can be retried without blocking other updates.
- Only the managed package directory, named executables and the Python packages listed in `requirements.txt` are touched (wheels only, never compiled); apt packages and service definitions are not updated. Keep custom plugins in `/home/pi/custom_plugins/`.

Logs use the `[update]` prefix. Follow them with `pwnylog`.

## System Resilience & SD Protection

The OS includes built-in safeguards to prevent data loss and protect physical hardware during unexpected shutdowns or software failures:

- **Graceful State Persistence** (`SIGTERM`): Upon receiving a termination signal, the process instantly triggers an emergency save. The active weights and configuration states (`brain.nn` and `brain.json`) are immediately flushed to non-volatile memory to prevent loss of epoch progress.
- **2048 MB Swap Allocation**: A dedicated 2048 MB swap file has been pre-configured to prevent system freezes and out-of-memory kernel panics during heavy neural network training, adding a critical layer of stability alongside other SD card protections.
- **Watchdog Protection & SD Wear Reduction**: The system tracks hardware and software restarts over short intervals. If an excessive loop of watchdog reboots is detected, it automatically initiates protective protocols - throttling aggressive IO operations and switching dangerous write buffers to prevent corruption and prolong the lifespan of your SD card.
  
## Troubleshooting & Diagnostics

If your Pwnagotchi isn't behaving as expected or fails to boot, follow these diagnostic steps to identify the issue before opening an issue or submitting a bug report:

1. **Verify Connectivity & Interfaces**:
   - Check DNS and internet routing:
     ```bash
     ping -c 3 8.8.8.8
     ```
   - Verify wireless interface state and active monitors:
     ```bash
     iw dev
     ```

2. **Inspect System Logs**:
   - View live output or log history:
     ```bash
     pwnylog
     # or
     cat /var/log/pwnagotchi.log
     ```

3. **Debug Early Boot Crashes**:
   - If the system crashes *before* the service fully starts, standard log files will often remain empty. Run the process manually in debug mode to expose deep boot traces:
     ```bash
     sudo pwnagotchi --debug
     ```

4. **Recovering from AI Crashes**:
   - If the AI engine fails to initialize or freezes, check the neural network files stored in `/root/` (`brain.nn` and `brain.json`).
   - Restore the auto-saved backup generated by `SIGTERM`, or remove the corrupted brain files entirely to allow the system to generate fresh ones on the next boot:
     ```bash
     sudo rm /root/brain.nn /root/brain.json
     ```
   - Rerun `sudo pwnagotchi --debug` to verify if the AI engine loads properly.

## System Architecture & Hardware Updates

- **Core OS & Dependency Engine**: The base system has been fully migrated to a newer Debian distribution release. A custom image builder utility is now integrated into the development workflow to handle environment provisioning and reproducible builds.
- **Optimized AI & Machine Learning Stack**: Core AI scripts and model runtime execution were heavily refactored for maximum efficiency across all operational scenarios. Neural network operations rely on custom-built wheel packages for `torch` and `torchvision`, optimized specifically for ARM architecture to minimize inference latency and runtime memory overhead.
- **Identity & Key Management**: Refactored internal architecture (`identity.py`, `faces.py`, `voice.py`) optimizes cryptographic key generation routines, expands the system status expression dataset, and isolates voice line handling.
- **Display Engine & Smart Layout Manager**: Extended native driver support to modern e-ink panels, including the Waveshare 2.13-inch V4 and decoupled the unit name and last captured handshake SSID into isolated UI widgets. The SSID widget enforces automatic character truncation to prevent overlay collisions on the status bar, while the layout system dynamically calculates font metrics to right-align operational mode labels longer than 4 characters, preventing text overflow.
- **Configuration & Security Control**: Added fine-grained control parameters in `/etc/pwnagotchi/config.toml` to manage display rendering and Web UI authentication (including `ui.invert`, `ui.cursor`, and `ui.web.auth`).

**Good luck with your training, and be careful! (♥‿‿♥)**
