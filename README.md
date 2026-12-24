# CachyOS Scheduler Sync

A CoolerControl integration plugin for CachyOS Linux that automatically switches cooling Modes based on the active sched-ext CPU scheduler and `scx_loader` mode.

## Overview

CachyOS Scheduler Sync listens to the `scx_loader` D-Bus interface (`org.scx.Loader`) and systemd notifications for `scx.service`, with kernel sysfs (`/sys/kernel/sched_ext`) as a fallback. When the active scheduler or `scx_loader` mode changes, it activates the assigned CoolerControl Mode via the CoolerControl REST API.

Because monitoring happens at the D-Bus and kernel layer, the plugin works regardless of how you switch schedulers — including `scxctl`, CachyOS Kernel Manager, `scx-manager`, `scxtui`, desktop widgets, or direct CLI commands.

## Features

- **Automatic Mode Switching:** Applies CoolerControl Modes when the active CPU scheduler or `scx_loader` mode changes.
- **Native `scx_loader` Integration:** Monitors `org.scx.Loader` over D-Bus with lightweight periodic state checks (since `scx_loader` does not emit `PropertiesChanged` signals), without triggering D-Bus activation when stopped.
- **`scx.service` & Sysfs Fallback:** Also detects schedulers started outside `scx_loader` via `scx.service` or manually.
- **Dynamic Scheduler Discovery:** Discovers available schedulers from `org.scx.Loader`, `PATH`, and `/etc/scx_loader*.toml` custom paths.
- **Optional Mode Overrides:** Map `scx_loader` modes (`Auto`, `Gaming`, `PowerSave`, `LowLatency`, `Server`) to override per-scheduler mappings when desired.
- **Transition Handling:** Ignores intermediate `enabling`/`disabling` states and briefly holds on `default` during direct scheduler-to-scheduler switches.
- **Unprivileged Operation:** Runs as a CoolerControl-managed unprivileged integration service (`privileged = false`).

## Requirements

- CachyOS (or Arch Linux) with a sched-ext enabled kernel
- `scx-tools` (`scx_loader`) and/or `scx-scheds`
- CoolerControl v5 or higher (5.1+ recommended)
- Python 3 with `python-dbus` and `python-gobject`
- A CoolerControl API token with write access to change Modes

## Installation

1. Run the installer from this repository directory:

   ```bash
   sudo ./install.sh
   ```

2. Enter a CoolerControl API token with write access when prompted (if one is not already saved in `/var/lib/coolercontrol/plugins/cachyos_scheduler_sync/api_token`).

3. Open **CoolerControl → Plugins → cachyos_scheduler_sync** to configure scheduler-to-Mode mappings. On CoolerControl 5.1+, use the **Plugins** page to discover the installation.

## Configuration

Use the plugin UI to assign CoolerControl Modes to discovered schedulers and, optionally, to `scx_loader` modes.

### Example Scheduler Mappings

| Scheduler | CoolerControl Mode |
|---|---|
| Default (Kernel) | Quiet |
| LAVD | Performance |
| Cosmos | Balanced |
| BPFLand | Balanced |
| Cake | Performance |

### Example `scx_loader` Mode Overrides (Optional)

| `scx_loader` Mode | CoolerControl Mode |
|---|---|
| Auto | No change |
| Gaming | Performance |
| PowerSave | Quiet |
| LowLatency | Performance |
| Server | No change |

When a scheduler is started through `scx_loader` with a predefined mode (no custom arguments), a configured override takes precedence over the per-scheduler mapping. Overrides do not apply to the default kernel scheduler or to schedulers started with custom arguments.

Newly discovered schedulers and unconfigured modes default to **No change**.

## Troubleshooting

Check the plugin service status:

```bash
systemctl status cc-plugin-cachyos_scheduler_sync.service
```

View recent logs:

```bash
journalctl -u cc-plugin-cachyos_scheduler_sync.service -n 50 --no-pager
```

Inspect the current `scx_loader` scheduler state:

```bash
scxctl get
```

If the plugin does not appear in CoolerControl, confirm the installation completed cleanly and refresh/discover plugins in CoolerControl (or restart `coolercontrold.service`).

## Security

The plugin runs unprivileged (`privileged = false`) and stores the CoolerControl API token separately in `api_token` with `0600` permissions. Never commit or publish your API token or machine-specific secrets.

## Acknowledgements

A big thank you to [Wolfyloc](https://github.com/Wolfyloc) for creating the original [devario-scheduler-sync](https://github.com/Wolfyloc/devario-scheduler-sync) plugin, which this project is adapted from for CachyOS Linux and `scx_loader`.
