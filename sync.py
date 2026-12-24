#!/usr/bin/env python3
"""CachyOS sched-ext scheduler to CoolerControl Mode synchronization."""
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

ROOT = Path(__file__).resolve().parent
DEFAULT_API_URL = 'http://127.0.0.1:11987'
LOG = logging.getLogger('cachyos_scheduler_sync')
STOP = False
LOOP = None

SCX_LOADER_NAME = 'org.scx.Loader'
SCX_LOADER_PATH = '/org/scx/Loader'
SCX_LOADER_IFACE = 'org.scx.Loader'
SYSTEMD_NAME = 'org.freedesktop.systemd1'
SCX_UNIT_PATH = '/org/freedesktop/systemd1/unit/scx_2eservice'
DBUS_NAME = 'org.freedesktop.DBus'
DBUS_PATH = '/org/freedesktop/DBus'
PROPERTIES_IFACE = 'org.freedesktop.DBus.Properties'

SYSFS_SCHED_EXT = Path('/sys/kernel/sched_ext')
SCX_LOADER_CONFIG_PATHS = (
    Path('/etc/scx_loader.toml'),
    Path('/etc/scx_loader/config.toml'),
)

DEFAULT_STABILIZATION_MS = 750
POLL_INTERVAL_SECONDS = 2
SCHEDULER_ID = re.compile(r'^(?:default|scx_[a-zA-Z0-9_+.-]+)$')
OPS_SCHED_RE = re.compile(
    r'^(?:scx_)?([a-zA-Z][a-zA-Z0-9+.-]*(?:_[a-zA-Z][a-zA-Z0-9+.-]*)*?)(?:_\d+.*)?$'
)
NON_SCHEDULER_BINARIES = frozenset({'scx_loader'})

SCX_LOADER_MODES = {
    0: 'auto',
    1: 'gaming',
    2: 'powersave',
    3: 'lowlatency',
    4: 'server',
}

FRIENDLY_NAMES = {
    'default': 'Default (Kernel)',
    'scx_beerland': 'Beerland',
    'scx_bpfland': 'BPFLand',
    'scx_cake': 'Cake',
    'scx_chaos': 'Chaos',
    'scx_cosmos': 'Cosmos',
    'scx_eevdf': 'EEVDF',
    'scx_flash': 'Flash',
    'scx_flow': 'Flow',
    'scx_forge': 'Forge',
    'scx_lavd': 'LAVD',
    'scx_layered': 'Layered',
    'scx_mavd': 'MAVD',
    'scx_mlfq': 'MLFQ',
    'scx_nitosis': 'Nitosis',
    'scx_p2dq': 'P2DQ',
    'scx_panda': 'Panda',
    'scx_pandemonium': 'Pandemonium',
    'scx_reevdf': 'REEVDF',
    'scx_rustland': 'Rustland',
    'scx_rusty': 'Rusty',
    'scx_tickless': 'Tickless',
}


def stop(*_):
    global STOP
    STOP = True
    if LOOP is not None:
        GLib.idle_add(LOOP.quit)


def format_scheduler_name(sid: str) -> str:
    if sid in FRIENDLY_NAMES:
        return FRIENDLY_NAMES[sid]
    base = sid[4:] if sid.startswith('scx_') else sid
    parts = [part for part in re.split(r'[_-]+', base) if part]
    if not parts:
        return sid
    return ' '.join(part.capitalize() for part in parts)


def read_custom_scheduler_paths(
    config_paths=SCX_LOADER_CONFIG_PATHS,
) -> dict[str, str]:
    custom_paths: dict[str, str] = {}
    for cfg_path in config_paths:
        try:
            data = tomllib.loads(Path(cfg_path).read_text())
        except (OSError, tomllib.TOMLDecodeError):
            continue
        scheds = data.get('scheds')
        if not isinstance(scheds, dict):
            continue
        for sid, entry in scheds.items():
            if (
                not isinstance(sid, str)
                or sid in NON_SCHEDULER_BINARIES
                or not SCHEDULER_ID.fullmatch(sid)
                or sid == 'default'
            ):
                continue
            if isinstance(entry, dict):
                binary_path = entry.get('path')
                if isinstance(binary_path, str) and binary_path.strip():
                    custom_paths[sid] = binary_path.strip()
    return custom_paths


def is_scheduler_installed(
    sid: str,
    custom_paths: dict[str, str] | None = None,
    path_env: str | None = None,
) -> bool:
    if sid == 'default':
        return True
    if path_env is None:
        if shutil.which(sid):
            return True
    elif shutil.which(sid, path=path_env):
        return True
    if custom_paths and sid in custom_paths:
        candidate = Path(custom_paths[sid])
        try:
            return candidate.is_file() and os.access(candidate, os.X_OK)
        except OSError:
            return False
    return False


def read_sysfs_state(
    sysfs_root: Path = SYSFS_SCHED_EXT,
) -> tuple[str | None, str | None]:
    state_path = Path(sysfs_root) / 'state'
    try:
        state = state_path.read_text().strip()
    except OSError:
        return None, None
    ops = None
    ops_path = Path(sysfs_root) / 'root' / 'ops'
    try:
        raw_ops = ops_path.read_text().strip()
        if raw_ops:
            ops = raw_ops
    except OSError:
        pass
    return state, ops


def scheduler_id_from_ops(ops: str | None) -> str | None:
    if not ops or not isinstance(ops, str):
        return None
    raw = ops.strip()
    match = OPS_SCHED_RE.fullmatch(raw)
    if not match:
        return None
    sid = 'scx_' + match.group(1)
    if sid in NON_SCHEDULER_BINARIES or not SCHEDULER_ID.fullmatch(sid):
        return None
    return sid


def read_loader_properties(bus=None) -> dict | None:
    if bus is None:
        return None
    try:
        # Check ownership first so we never trigger D-Bus activation when
        # scx_loader is stopped or disabled.
        if not bus.name_has_owner(SCX_LOADER_NAME):
            return None
        proxy = bus.get_object(SCX_LOADER_NAME, SCX_LOADER_PATH)
        props = dbus.Interface(proxy, PROPERTIES_IFACE).GetAll(SCX_LOADER_IFACE)
        return {
            'CurrentScheduler': str(props.get('CurrentScheduler', '')).strip(),
            'SchedulerMode': int(props.get('SchedulerMode', 0)),
            'CurrentSchedulerArgs': [
                str(arg) for arg in props.get('CurrentSchedulerArgs', ())
            ],
            'SupportedSchedulers': [
                str(sid).strip() for sid in props.get('SupportedSchedulers', ())
            ],
        }
    except (dbus.DBusException, TypeError, ValueError) as exc:
        LOG.debug('scx_loader properties unavailable: %s', exc)
        return None


def get_scheduler_state(
    bus=None,
    sysfs_root: Path = SYSFS_SCHED_EXT,
) -> tuple[str, str | None] | None:
    sysfs_state, sysfs_ops = read_sysfs_state(sysfs_root)
    if sysfs_state in ('enabling', 'disabling'):
        return None

    loader_props = read_loader_properties(bus)
    if loader_props is not None:
        current = str(loader_props.get('CurrentScheduler', '')).strip()
        args = [str(a) for a in loader_props.get('CurrentSchedulerArgs', ())]
        mode_num = int(loader_props.get('SchedulerMode', 0))
        if (
            current
            and current != 'unknown'
            and SCHEDULER_ID.fullmatch(current)
            and current not in NON_SCHEDULER_BINARIES
        ):
            if sysfs_state == 'disabled':
                # Loader reports a scheduler while kernel has not attached it yet.
                return None
            scx_mode = None if args else SCX_LOADER_MODES.get(mode_num)
            return current, scx_mode

    if sysfs_state == 'enabled':
        # A scheduler is attached outside scx_loader (e.g. scx.service or CLI).
        sid = scheduler_id_from_ops(sysfs_ops)
        return (sid, None) if sid else None

    if sysfs_state == 'disabled' or (sysfs_state is None and loader_props is not None):
        return 'default', None

    return None


def scan_installed_scx_binaries(path_env: str | None = None) -> set[str]:
    found: set[str] = set()
    raw_path = os.environ.get('PATH', '') if path_env is None else path_env
    if not raw_path:
        return found
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        directory = Path(entry)
        try:
            children = list(directory.iterdir())
        except OSError:
            continue
        for child in children:
            name = child.name
            if not name.startswith('scx_') or name in NON_SCHEDULER_BINARIES:
                continue
            if not SCHEDULER_ID.fullmatch(name):
                continue
            try:
                if child.is_file() and os.access(child, os.X_OK):
                    found.add(name)
            except OSError:
                continue
    return found


def discover_schedulers(
    bus=None,
    config_paths=SCX_LOADER_CONFIG_PATHS,
    path_env: str | None = None,
) -> list[dict]:
    custom_paths = read_custom_scheduler_paths(config_paths)
    loader_props = read_loader_properties(bus)

    candidates: set[str] = set()
    if loader_props is not None:
        candidates.update(loader_props.get('SupportedSchedulers', ()))
    candidates.update(scan_installed_scx_binaries(path_env))
    candidates.update(custom_paths.keys())

    installed_entries = []
    uninstalled_entries = []
    for sid in candidates:
        if (
            not isinstance(sid, str)
            or sid == 'default'
            or sid in NON_SCHEDULER_BINARIES
            or not SCHEDULER_ID.fullmatch(sid)
        ):
            continue
        installed = is_scheduler_installed(sid, custom_paths, path_env)
        entry = {
            'id': sid,
            'name': format_scheduler_name(sid),
            'installed': installed,
        }
        if installed:
            installed_entries.append(entry)
        else:
            uninstalled_entries.append(entry)

    installed_entries.sort(key=lambda item: (item['name'].lower(), item['id']))
    uninstalled_entries.sort(key=lambda item: (item['name'].lower(), item['id']))

    return [
        {'id': 'default', 'name': format_scheduler_name('default'), 'installed': True},
        *installed_entries,
        *uninstalled_entries,
    ]


def resolve_target_mode(
    active_scheduler: str,
    active_scx_mode: str | None,
    scheduler_modes: dict,
    scx_loader_modes: dict,
) -> tuple[str | None, str | None]:
    if active_scheduler != 'default' and active_scx_mode:
        override = scx_loader_modes.get(active_scx_mode)
        if override:
            return override, f'scx_loader mode {active_scx_mode}'
    mapped = scheduler_modes.get(active_scheduler)
    if mapped:
        return mapped, f'scheduler {active_scheduler}'
    return None, None


def load_config(root: Path | None = None) -> tuple[dict, dict, dict]:
    base = ROOT if root is None else Path(root)
    config = json.loads((base / 'config.json').read_text())
    scheduler_modes = config.get('scheduler_modes', {})
    if not isinstance(scheduler_modes, dict):
        raise ValueError('scheduler_modes must be an object')
    scx_loader_modes = config.get('scx_loader_modes', {})
    if not isinstance(scx_loader_modes, dict):
        raise ValueError('scx_loader_modes must be an object')
    return config, scheduler_modes, scx_loader_modes


def publish_catalog(catalog: list[dict], root: Path | None = None) -> None:
    # The plugin UI only has CoolerControl's config API; expose discovered
    # schedulers through config.json. Re-read before updating to reduce races.
    base = ROOT if root is None else Path(root)
    path = base / 'config.json'
    config = json.loads(path.read_text())
    if config.get('discovered_schedulers') == catalog:
        return
    config['discovered_schedulers'] = catalog
    temp = base / '.config.json.tmp'
    try:
        temp.write_text(json.dumps(config, indent=2) + '\n')
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    LOG.info(
        'Discovered %d schedulers (%d installed)',
        len(catalog),
        sum(1 for item in catalog if item['installed']),
    )


def api_url_from_config(config: dict) -> str:
    value = config.get('api_url', DEFAULT_API_URL)
    if not isinstance(value, str):
        raise ValueError('api_url must be a URL string')
    value = value.strip().rstrip('/')
    parts = urlsplit(value)
    if (
        parts.scheme not in ('http', 'https')
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError('api_url must be an http(s) URL without credentials or query')
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError('Invalid port in api_url') from exc
    return value


def request(path: str, token: str, api_url: str, method: str = 'GET') -> dict:
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
    data = None
    if method == 'POST':
        data = b'{}'
        headers['Content-Type'] = 'application/json'
    req = Request(api_url + path, headers=headers, data=data, method=method)
    with urlopen(req, timeout=5) as response:
        raw = response.read()
        return json.loads(raw) if raw else {}


class SchedulerMonitor:
    """Monitor scheduler changes via D-Bus signals and lightweight periodic checks."""

    def __init__(self, root: Path | None = None):
        self.root = root
        self.bus = None
        self.receivers = []
        self.loop = GLib.MainLoop()
        self.sync_source = None
        self.retry_source = None
        self.last_success = None
        self.last_observed = None
        self.last_settings = None
        self.transition_logged = False
        self.default_since = None

    def _base_root(self) -> Path:
        return ROOT if self.root is None else Path(self.root)

    def connect(self):
        try:
            bus = dbus.SystemBus()
            receivers = []

            # Subscribe to org.scx.Loader property changes (unprivileged allowed).
            receivers.append(
                bus.add_signal_receiver(
                    self.on_loader_properties_changed,
                    signal_name='PropertiesChanged',
                    dbus_interface=PROPERTIES_IFACE,
                    path=SCX_LOADER_PATH,
                    bus_name=SCX_LOADER_NAME,
                )
            )

            # Track scx_loader starting/stopping without triggering activation.
            receivers.append(
                bus.add_signal_receiver(
                    self.on_loader_owner_changed,
                    signal_name='NameOwnerChanged',
                    dbus_interface=DBUS_NAME,
                    path=DBUS_PATH,
                    bus_name=DBUS_NAME,
                    arg0=SCX_LOADER_NAME,
                )
            )

            # Fallback for users running scx.service instead of scx_loader.
            receivers.append(
                bus.add_signal_receiver(
                    self.on_systemd_properties_changed,
                    signal_name='PropertiesChanged',
                    dbus_interface=PROPERTIES_IFACE,
                    path=SCX_UNIT_PATH,
                    bus_name=SYSTEMD_NAME,
                )
            )

            try:
                manager = dbus.Interface(
                    bus.get_object(SYSTEMD_NAME, '/org/freedesktop/systemd1'),
                    'org.freedesktop.systemd1.Manager',
                )
                manager.Subscribe()
            except dbus.DBusException as exc:
                LOG.debug('systemd Subscribe unavailable: %s', exc)

            self.bus = bus
            self.receivers = receivers
            LOG.info('Subscribed to scx_loader and scx.service D-Bus notifications')
            self.queue_sync(0)
        except dbus.DBusException as exc:
            LOG.warning('D-Bus connection unavailable (retrying): %s', exc)
            self.disconnect()

    def disconnect(self):
        for receiver in self.receivers:
            try:
                receiver.remove()
            except Exception:
                pass
        self.receivers = []
        self.bus = None

    def on_loader_properties_changed(self, interface, changed, invalidated):
        if interface != SCX_LOADER_IFACE:
            return
        if 'SupportedSchedulers' in changed or 'SupportedSchedulers' in invalidated:
            GLib.idle_add(self._refresh_catalog_once)
        if any(
            key in changed or key in invalidated
            for key in ('CurrentScheduler', 'SchedulerMode', 'CurrentSchedulerArgs')
        ):
            self.queue_sync(350)

    def on_loader_owner_changed(self, _name, old_owner, new_owner):
        if new_owner and not old_owner:
            LOG.info('scx_loader D-Bus service started')
        elif old_owner and not new_owner:
            LOG.info('scx_loader D-Bus service stopped')
        GLib.idle_add(self._refresh_catalog_once)
        self.queue_sync(350)

    def on_systemd_properties_changed(self, interface, changed, invalidated):
        if interface not in (
            'org.freedesktop.systemd1.Unit',
            'org.freedesktop.systemd1.Service',
        ):
            return
        if any(
            key in changed or key in invalidated
            for key in ('ActiveState', 'SubState', 'MainPID', 'ExecMainPID')
        ):
            self.queue_sync(350)

    def _refresh_catalog_once(self):
        self.refresh_catalog()
        return GLib.SOURCE_REMOVE

    def queue_sync(self, delay_ms=350):
        if self.sync_source is not None:
            GLib.source_remove(self.sync_source)
        self.sync_source = GLib.timeout_add(delay_ms, self.run_sync)

    def schedule_retry(self, seconds=5):
        if self.retry_source is not None:
            GLib.source_remove(self.retry_source)
        self.retry_source = GLib.timeout_add_seconds(seconds, self.retry)

    def retry(self):
        self.retry_source = None
        self.queue_sync(0)
        return GLib.SOURCE_REMOVE

    def run_sync(self):
        self.sync_source = None
        if STOP:
            return GLib.SOURCE_REMOVE
        try:
            base = self._base_root()
            config, scheduler_modes, scx_loader_modes = load_config(base)
            api_url = api_url_from_config(config)
            settings = (
                bool(config.get('enabled', True)),
                tuple(sorted(scheduler_modes.items())),
                tuple(sorted(scx_loader_modes.items())),
                api_url,
            )
            if settings != self.last_settings:
                self.last_success = None
                self.last_settings = settings
            if not config.get('enabled', True):
                self.last_observed = None
                self.default_since = None
                return GLib.SOURCE_REMOVE

            observed = get_scheduler_state(self.bus)
            if observed is None:
                self.default_since = None
                if not self.transition_logged:
                    LOG.info('Scheduler transition detected; waiting for stable state')
                    self.transition_logged = True
                self.schedule_retry(1)
                return GLib.SOURCE_REMOVE

            active, scx_mode = observed
            # A direct scx -> scx switch briefly passes through the kernel's
            # default scheduler. Only apply its mapping if it stays active.
            if active == 'default':
                now = time.monotonic()
                if self.default_since is None:
                    self.default_since = now
                remaining = DEFAULT_STABILIZATION_MS - int(
                    (now - self.default_since) * 1000
                )
                if remaining > 0:
                    # A single fixed deadline: duplicate D-Bus signals must
                    # not extend the delay indefinitely.
                    self.queue_sync(remaining)
                    return GLib.SOURCE_REMOVE
            else:
                self.default_since = None

            self.transition_logged = False
            if observed != self.last_observed:
                if scx_mode:
                    LOG.info('Active scheduler: %s (mode: %s)', active, scx_mode)
                else:
                    LOG.info('Active scheduler: %s', active)
                self.last_observed = observed

            target, reason = resolve_target_mode(
                active, scx_mode, scheduler_modes, scx_loader_modes
            )
            state = (active, scx_mode, target, api_url)
            if state == self.last_success:
                return GLib.SOURCE_REMOVE

            if target:
                if not isinstance(target, str) or not re.fullmatch(
                    r'[0-9a-fA-F-]{36}', target
                ):
                    raise ValueError(f'Invalid Mode UID for {reason or active}')
                token = (base / 'api_token').read_text().strip()
                if not token:
                    raise ValueError('API token is empty')
                current = request('/modes-active', token, api_url).get(
                    'current_mode_uid'
                )
                if current != target:
                    request('/modes-active/' + target, token, api_url, 'POST')
                    LOG.info(
                        'Activated CoolerControl mode %s (matched %s)', target, reason
                    )
                else:
                    LOG.info('Target mode already active (matched %s)', reason)
            else:
                if scx_mode:
                    LOG.info(
                        'Scheduler %s (mode: %s): no mapping; leaving cooling unchanged',
                        active,
                        scx_mode,
                    )
                else:
                    LOG.info(
                        'Scheduler %s: no mapping; leaving cooling unchanged', active
                    )
            self.last_success = state
        except (
            OSError,
            ValueError,
            TypeError,
            HTTPError,
            URLError,
        ) as exc:
            LOG.error('Sync failed (will retry): %s', exc)
            self.last_success = None
            self.schedule_retry(5)
        return GLib.SOURCE_REMOVE

    def poll_scheduler(self):
        if STOP:
            return GLib.SOURCE_REMOVE
        if self.sync_source is not None or self.retry_source is not None:
            return GLib.SOURCE_CONTINUE
        if self.last_settings is not None and not self.last_settings[0]:
            return GLib.SOURCE_CONTINUE
        try:
            observed = get_scheduler_state(self.bus)
            if observed is None or observed != self.last_observed:
                self.queue_sync(0)
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning('Scheduler state check failed: %s', exc)
        return GLib.SOURCE_CONTINUE

    def refresh_settings(self):
        if STOP:
            return GLib.SOURCE_REMOVE
        try:
            config, scheduler_modes, scx_loader_modes = load_config(self._base_root())
            settings = (
                bool(config.get('enabled', True)),
                tuple(sorted(scheduler_modes.items())),
                tuple(sorted(scx_loader_modes.items())),
                api_url_from_config(config),
            )
            if settings != self.last_settings:
                self.queue_sync(0)
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning('Configuration check failed: %s', exc)
        return GLib.SOURCE_CONTINUE

    def refresh_catalog(self):
        if STOP:
            return GLib.SOURCE_REMOVE
        try:
            publish_catalog(discover_schedulers(self.bus), self._base_root())
        except (OSError, ValueError) as exc:
            LOG.warning('Scheduler discovery unavailable: %s', exc)
        return GLib.SOURCE_CONTINUE

    def check_bus(self):
        if STOP:
            return GLib.SOURCE_REMOVE
        if self.bus is None:
            self.connect()
        else:
            try:
                self.bus.get_name_owner(DBUS_NAME)
            except dbus.DBusException as exc:
                LOG.warning('Lost system D-Bus connection: %s', exc)
                self.disconnect()
                self.connect()
        return GLib.SOURCE_CONTINUE

    def run(self):
        global LOOP
        LOOP = self.loop
        self.connect()
        self.refresh_catalog()
        GLib.timeout_add_seconds(2, self.refresh_settings)
        GLib.timeout_add_seconds(POLL_INTERVAL_SECONDS, self.poll_scheduler)
        GLib.timeout_add_seconds(30, self.refresh_catalog)
        GLib.timeout_add_seconds(10, self.check_bus)
        try:
            self.loop.run()
        finally:
            self.disconnect()
            LOG.info('Stopped')


def main():
    logging.basicConfig(
        level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s'
    )
    DBusGMainLoop(set_as_default=True)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    SchedulerMonitor().run()


if __name__ == '__main__':
    main()
