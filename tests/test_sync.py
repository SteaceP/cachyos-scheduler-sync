import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync  # noqa: E402


class FakeBus:
    def __init__(self, owned=True, props=None):
        self.owned = owned
        self.props = props or {}
        self.get_object_called = False

    def name_has_owner(self, name):
        return name == sync.SCX_LOADER_NAME and self.owned

    def get_object(self, name, path):
        self.get_object_called = True
        return object()


class FakeHTTPResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode('utf-8')

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def write_sysfs(root: Path, state: str | None, ops: str | None = None):
    if state is not None:
        root.mkdir(parents=True, exist_ok=True)
        (root / 'state').write_text(state + '\n')
    if ops is not None:
        (root / 'root').mkdir(parents=True, exist_ok=True)
        (root / 'root' / 'ops').write_text(ops + '\n')


def make_exec(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestSchedulerState(unittest.TestCase):
    def test_loader_active_with_predefined_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            write_sysfs(sysfs, 'enabled', 'lavd_1.1.5_x86_64_unknown_linux_gnu')
            props = {
                'CurrentScheduler': 'scx_lavd',
                'SchedulerMode': 1,
                'CurrentSchedulerArgs': [],
                'SupportedSchedulers': ['scx_lavd'],
            }
            with patch.object(sync, 'read_loader_properties', return_value=props):
                self.assertEqual(
                    sync.get_scheduler_state(bus=object(), sysfs_root=sysfs),
                    ('scx_lavd', 'gaming'),
                )

    def test_loader_active_with_custom_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            write_sysfs(sysfs, 'enabled', 'bpfland_1.0.0_x86_64')
            props = {
                'CurrentScheduler': 'scx_bpfland',
                'SchedulerMode': 1,
                'CurrentSchedulerArgs': ['-m', 'all'],
                'SupportedSchedulers': ['scx_bpfland'],
            }
            with patch.object(sync, 'read_loader_properties', return_value=props):
                self.assertEqual(
                    sync.get_scheduler_state(bus=object(), sysfs_root=sysfs),
                    ('scx_bpfland', None),
                )

    def test_loader_stopped_sysfs_disabled_returns_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            write_sysfs(sysfs, 'disabled')
            props = {
                'CurrentScheduler': 'unknown',
                'SchedulerMode': 0,
                'CurrentSchedulerArgs': [],
                'SupportedSchedulers': [],
            }
            with patch.object(sync, 'read_loader_properties', return_value=props):
                self.assertEqual(
                    sync.get_scheduler_state(bus=object(), sysfs_root=sysfs),
                    ('default', None),
                )

    def test_loader_unknown_sysfs_enabled_parses_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            write_sysfs(sysfs, 'enabled', 'cosmos_1.2.3_x86_64_unknown_linux_gnu')
            props = {
                'CurrentScheduler': 'unknown',
                'SchedulerMode': 0,
                'CurrentSchedulerArgs': [],
                'SupportedSchedulers': [],
            }
            with patch.object(sync, 'read_loader_properties', return_value=props):
                self.assertEqual(
                    sync.get_scheduler_state(bus=object(), sysfs_root=sysfs),
                    ('scx_cosmos', None),
                )

    def test_loader_unavailable_uses_sysfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            write_sysfs(sysfs, 'enabled', 'scx_layered_1.0')
            with patch.object(sync, 'read_loader_properties', return_value=None):
                self.assertEqual(
                    sync.get_scheduler_state(bus=None, sysfs_root=sysfs),
                    ('scx_layered', None),
                )
            (sysfs / 'state').write_text('disabled\n')
            with patch.object(sync, 'read_loader_properties', return_value=None):
                self.assertEqual(
                    sync.get_scheduler_state(bus=None, sysfs_root=sysfs),
                    ('default', None),
                )

    def test_sysfs_transition_states_return_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            for transition in ('enabling', 'disabling'):
                write_sysfs(sysfs, transition, 'lavd_1.1.5')
                self.assertIsNone(
                    sync.get_scheduler_state(bus=object(), sysfs_root=sysfs)
                )

    def test_loader_sysfs_mismatch_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / 'sched_ext'
            write_sysfs(sysfs, 'disabled')
            props = {
                'CurrentScheduler': 'scx_lavd',
                'SchedulerMode': 0,
                'CurrentSchedulerArgs': [],
                'SupportedSchedulers': ['scx_lavd'],
            }
            with patch.object(sync, 'read_loader_properties', return_value=props):
                self.assertIsNone(
                    sync.get_scheduler_state(bus=object(), sysfs_root=sysfs)
                )

    def test_no_dbus_activation_when_loader_has_no_owner(self):
        bus = FakeBus(owned=False)
        self.assertIsNone(sync.read_loader_properties(bus))
        self.assertFalse(bus.get_object_called)

    def test_scheduler_id_from_ops_rejects_invalid_and_scx_loader(self):
        self.assertEqual(
            sync.scheduler_id_from_ops('lavd_1.1.5_x86_64_unknown_linux_gnu'),
            'scx_lavd',
        )
        self.assertEqual(sync.scheduler_id_from_ops('scx_p2dq_1.0.2'), 'scx_p2dq')
        self.assertIsNone(sync.scheduler_id_from_ops('scx_loader_1.2.0'))
        self.assertIsNone(sync.scheduler_id_from_ops(''))
        self.assertIsNone(sync.scheduler_id_from_ops(None))


class TestResolveTargetMode(unittest.TestCase):
    def test_mode_override_takes_precedence(self):
        target, reason = sync.resolve_target_mode(
            'scx_lavd',
            'gaming',
            {'scx_lavd': '11111111-1111-1111-1111-111111111111'},
            {'gaming': '22222222-2222-2222-2222-222222222222'},
        )
        self.assertEqual(target, '22222222-2222-2222-2222-222222222222')
        self.assertIn('gaming', reason)

    def test_fallback_to_scheduler_mapping_when_mode_unmapped(self):
        target, reason = sync.resolve_target_mode(
            'scx_lavd',
            'auto',
            {'scx_lavd': '11111111-1111-1111-1111-111111111111'},
            {'gaming': '22222222-2222-2222-2222-222222222222'},
        )
        self.assertEqual(target, '11111111-1111-1111-1111-111111111111')
        self.assertIn('scx_lavd', reason)

    def test_mode_override_not_applied_to_default_or_custom_args(self):
        target, reason = sync.resolve_target_mode(
            'default',
            'gaming',
            {'default': '33333333-3333-3333-3333-333333333333'},
            {'gaming': '22222222-2222-2222-2222-222222222222'},
        )
        self.assertEqual(target, '33333333-3333-3333-3333-333333333333')
        self.assertIn('default', reason)

        target, reason = sync.resolve_target_mode(
            'scx_lavd',
            None,
            {'scx_lavd': '11111111-1111-1111-1111-111111111111'},
            {'gaming': '22222222-2222-2222-2222-222222222222'},
        )
        self.assertEqual(target, '11111111-1111-1111-1111-111111111111')
        self.assertIn('scx_lavd', reason)

        target, reason = sync.resolve_target_mode('scx_cosmos', 'powersave', {}, {})
        self.assertIsNone(target)
        self.assertIsNone(reason)


class TestDiscoveryAndConfig(unittest.TestCase):
    def test_discover_ordering_excludes_loader_and_detects_custom_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / 'bin'
            custom_bin = Path(tmp) / 'custom' / 'scx_mysched'
            make_exec(bindir / 'scx_lavd')
            make_exec(bindir / 'scx_cosmos')
            make_exec(bindir / 'scx_loader')
            make_exec(custom_bin)

            cfg = Path(tmp) / 'scx_loader.toml'
            cfg.write_text(
                f'[scheds.scx_mysched]\npath = "{custom_bin}"\n'
                '[scheds.scx_missing_custom]\npath = "/nonexistent/scx_missing_custom"\n'
            )

            props = {
                'SupportedSchedulers': ['scx_lavd', 'scx_rburst', 'scx_loader'],
            }
            with patch.object(sync, 'read_loader_properties', return_value=props):
                catalog = sync.discover_schedulers(
                    bus=object(),
                    config_paths=(cfg,),
                    path_env=str(bindir),
                )

            ids = [item['id'] for item in catalog]
            self.assertNotIn('scx_loader', ids)
            self.assertEqual(ids[0], 'default')
            self.assertEqual(
                catalog[1:4],
                [
                    {'id': 'scx_cosmos', 'name': 'Cosmos', 'installed': True},
                    {'id': 'scx_lavd', 'name': 'LAVD', 'installed': True},
                    {'id': 'scx_mysched', 'name': 'Mysched', 'installed': True},
                ],
            )
            uninstalled = [item['id'] for item in catalog[4:]]
            self.assertEqual(uninstalled, ['scx_missing_custom', 'scx_rburst'])
            self.assertTrue(all(not item['installed'] for item in catalog[4:]))

    def test_api_url_validation(self):
        self.assertEqual(
            sync.api_url_from_config({'api_url': 'http://127.0.0.1:11987/'}),
            'http://127.0.0.1:11987',
        )
        for bad in (
            'ftp://127.0.0.1:11987',
            'http://user:pass@127.0.0.1:11987',
            'http://127.0.0.1:11987?x=1',
            'http://127.0.0.1:11987#frag',
            'http://127.0.0.1:badport',
            123,
        ):
            with self.assertRaises(ValueError):
                sync.api_url_from_config({'api_url': bad})

    def test_publish_catalog_atomic_and_noop_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / 'config.json'
            cfg_path.write_text(json.dumps({'enabled': True, 'scheduler_modes': {}}))
            catalog = [{'id': 'default', 'name': 'Default (Kernel)', 'installed': True}]

            sync.publish_catalog(catalog, root=root)
            written = json.loads(cfg_path.read_text())
            self.assertEqual(written['discovered_schedulers'], catalog)
            self.assertFalse((root / '.config.json.tmp').exists())

            mtime_before = cfg_path.stat().st_mtime_ns
            sync.publish_catalog(catalog, root=root)
            self.assertEqual(cfg_path.stat().st_mtime_ns, mtime_before)


class TestSchedulerMonitorRunSync(unittest.TestCase):
    UID_A = '11111111-1111-1111-1111-111111111111'
    UID_B = '22222222-2222-2222-2222-222222222222'

    def _setup_root(self, tmp: str, config: dict, token: str = 'secret-token') -> Path:
        root = Path(tmp)
        (root / 'config.json').write_text(json.dumps(config))
        (root / 'api_token').write_text(token + '\n')
        return root

    def test_default_stabilization_fixed_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_root(
                tmp,
                {
                    'enabled': True,
                    'scheduler_modes': {'default': self.UID_A},
                    'scx_loader_modes': {},
                    'api_url': 'http://127.0.0.1:11987',
                },
            )
            monitor = sync.SchedulerMonitor(root=root)
            queued = []
            monitor.queue_sync = lambda delay_ms=350: queued.append(delay_ms)

            with (
                patch.object(sync, 'get_scheduler_state', return_value=('default', None)),
                patch.object(sync.time, 'monotonic', side_effect=[100.0, 100.25, 100.8]),
                patch.object(sync, 'urlopen') as mock_open,
            ):
                # First observation starts the deadline and queues 750ms.
                monitor.run_sync()
                self.assertEqual(queued, [750])
                mock_open.assert_not_called()

                # Duplicate signal 250ms later only waits remaining 500ms.
                monitor.run_sync()
                self.assertEqual(queued, [750, 500])
                mock_open.assert_not_called()

                # Once 800ms elapsed, mode switch executes.
                mock_open.side_effect = [
                    FakeHTTPResponse({'current_mode_uid': self.UID_B}),
                    FakeHTTPResponse({}),
                ]
                monitor.run_sync()
                self.assertEqual(mock_open.call_count, 2)

    def test_run_sync_posts_mode_change_and_skips_when_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_root(
                tmp,
                {
                    'enabled': True,
                    'scheduler_modes': {'scx_lavd': self.UID_A},
                    'scx_loader_modes': {'gaming': self.UID_B},
                    'api_url': 'http://127.0.0.1:11987',
                },
            )
            monitor = sync.SchedulerMonitor(root=root)
            requests_made = []

            def fake_urlopen(req, timeout=5):
                requests_made.append((req.get_method(), req.full_url, req.headers))
                if req.get_method() == 'GET':
                    return FakeHTTPResponse({'current_mode_uid': self.UID_A})
                return FakeHTTPResponse({})

            with (
                patch.object(
                    sync, 'get_scheduler_state', return_value=('scx_lavd', 'gaming')
                ),
                patch.object(sync, 'urlopen', side_effect=fake_urlopen),
            ):
                monitor.run_sync()
                self.assertEqual(
                    [(m, u) for m, u, _ in requests_made],
                    [
                        ('GET', 'http://127.0.0.1:11987/modes-active'),
                        (
                            'POST',
                            f'http://127.0.0.1:11987/modes-active/{self.UID_B}',
                        ),
                    ],
                )
                # Second call with same state skips HTTP completely.
                monitor.run_sync()
                self.assertEqual(len(requests_made), 2)

    def test_run_sync_skips_post_when_target_already_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_root(
                tmp,
                {
                    'enabled': True,
                    'scheduler_modes': {'scx_lavd': self.UID_A},
                    'scx_loader_modes': {},
                    'api_url': 'http://127.0.0.1:11987',
                },
            )
            monitor = sync.SchedulerMonitor(root=root)
            methods = []

            def fake_urlopen(req, timeout=5):
                methods.append(req.get_method())
                return FakeHTTPResponse({'current_mode_uid': self.UID_A})

            with (
                patch.object(
                    sync, 'get_scheduler_state', return_value=('scx_lavd', None)
                ),
                patch.object(sync, 'urlopen', side_effect=fake_urlopen),
            ):
                monitor.run_sync()
                self.assertEqual(methods, ['GET'])

    def test_run_sync_skips_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_root(
                tmp,
                {
                    'enabled': False,
                    'scheduler_modes': {'scx_lavd': self.UID_A},
                    'scx_loader_modes': {},
                    'api_url': 'http://127.0.0.1:11987',
                },
            )
            monitor = sync.SchedulerMonitor(root=root)
            with (
                patch.object(sync, 'get_scheduler_state') as mock_state,
                patch.object(sync, 'urlopen') as mock_open,
            ):
                monitor.run_sync()
                mock_state.assert_not_called()
                mock_open.assert_not_called()

    def test_run_sync_rejects_invalid_uuid_and_schedules_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_root(
                tmp,
                {
                    'enabled': True,
                    'scheduler_modes': {'scx_lavd': 'not-a-uuid'},
                    'scx_loader_modes': {},
                    'api_url': 'http://127.0.0.1:11987',
                },
            )
            monitor = sync.SchedulerMonitor(root=root)
            retries = []
            monitor.schedule_retry = lambda seconds=5: retries.append(seconds)
            with (
                patch.object(
                    sync, 'get_scheduler_state', return_value=('scx_lavd', None)
                ),
                patch.object(sync, 'urlopen') as mock_open,
                patch.object(sync.LOG, 'error'),
            ):
                monitor.run_sync()
                mock_open.assert_not_called()
                self.assertEqual(retries, [5])
                self.assertIsNone(monitor.last_success)

    def test_run_sync_clears_default_since_on_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_root(
                tmp,
                {
                    'enabled': True,
                    'scheduler_modes': {'default': self.UID_A},
                    'scx_loader_modes': {},
                    'api_url': 'http://127.0.0.1:11987',
                },
            )
            monitor = sync.SchedulerMonitor(root=root)
            monitor.default_since = 123.0
            retries = []
            monitor.schedule_retry = lambda seconds=5: retries.append(seconds)
            with patch.object(sync, 'get_scheduler_state', return_value=None):
                monitor.run_sync()
            self.assertIsNone(monitor.default_since)
            self.assertEqual(retries, [1])

    def test_poll_scheduler_triggers_sync_on_scheduler_or_mode_change(self):
        monitor = sync.SchedulerMonitor()
        monitor.last_settings = (True, (), (), 'http://127.0.0.1:11987')
        monitor.last_observed = ('default', None)
        queued = []
        monitor.queue_sync = lambda delay_ms=350: queued.append(delay_ms)

        with patch.object(sync, 'get_scheduler_state', return_value=('default', None)):
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)
        self.assertEqual(queued, [])

        with patch.object(
            sync, 'get_scheduler_state', return_value=('scx_lavd', 'gaming')
        ):
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)
        self.assertEqual(queued, [0])

        monitor.last_observed = ('scx_lavd', 'gaming')
        with patch.object(
            sync, 'get_scheduler_state', return_value=('scx_lavd', 'powersave')
        ):
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)
        self.assertEqual(queued, [0, 0])

    def test_poll_scheduler_triggers_sync_on_transition_state(self):
        monitor = sync.SchedulerMonitor()
        monitor.last_settings = (True, (), (), 'http://127.0.0.1:11987')
        monitor.last_observed = ('scx_lavd', 'gaming')
        queued = []
        monitor.queue_sync = lambda delay_ms=350: queued.append(delay_ms)

        with patch.object(sync, 'get_scheduler_state', return_value=None):
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)
        self.assertEqual(queued, [0])

    def test_poll_scheduler_skips_when_pending_or_disabled(self):
        monitor = sync.SchedulerMonitor()
        monitor.last_settings = (True, (), (), 'http://127.0.0.1:11987')
        queued = []
        monitor.queue_sync = lambda delay_ms=350: queued.append(delay_ms)

        with patch.object(sync, 'get_scheduler_state') as mock_state:
            monitor.sync_source = 1
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)
            monitor.sync_source = None

            monitor.retry_source = 2
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)
            monitor.retry_source = None

            monitor.last_settings = (False, (), (), 'http://127.0.0.1:11987')
            self.assertEqual(monitor.poll_scheduler(), sync.GLib.SOURCE_CONTINUE)

            mock_state.assert_not_called()
            self.assertEqual(queued, [])


if __name__ == '__main__':
    unittest.main()
