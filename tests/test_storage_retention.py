"""Bounded on-disk diagnostics, samples and download caches."""
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import threading
from types import SimpleNamespace
import unittest

import numpy as np

APP = Path(__file__).resolve().parents[1] / 'app'
sys.path.insert(0, str(APP))
import nightmare_candidate as candidate  # noqa: E402
from star_map_download import prune_installed_downloads  # noqa: E402
from diagnostic_export import prune_diagnostic_logs  # noqa: E402


def touch(path: Path, age: int, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x' * size)
    stamp = 1_700_000_000 + age
    os.utime(path, (stamp, stamp))
    return path


def frame(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, 255, (60, 120, 3), dtype=np.uint8)


def qt_startup_statements(*, include_lifecycle=False):
    """Execute the current startup boundary without constructing unrelated UI.

    The optional end includes the real journal's first record. The trace writer
    remains a separately substituted opt-in service in that test.
    """
    source = (APP.parent / 'experiments/qt_quick/client.py').read_text(encoding='utf-8-sig')
    start = source.index('        try:\n            from diagnostic_export import DIAGNOSTIC_LOG_LIMIT, prune_diagnostic_logs')
    end = source.index('        self._closed = False' if include_lifecycle else
                       '        from client_lifecycle_trace', start)
    return textwrap.dedent(source[start:end])


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        # Resolved: /var on macOS is a symlink and the import guards reject links.
        self.root = Path(self.folder.name).resolve()
        pack = SimpleNamespace(pack_id='p', by_id={'m': SimpleNamespace(id='m', name='图')},
                               maps=[SimpleNamespace(id='m', name='图')])
        self.store = candidate.NightmareMemoryStore(pack, root=self.root / 'memory',
                                                    portable_seed_path=self.root / 'none.json')

    def tearDown(self):
        self.folder.cleanup()

    def test_legacy_logs_are_preserved_while_new_writers_have_separate_owned_budget(self):
        # Preserve unknown historical logs; current Qt logs share the bounded export policy.
        prune = prune_diagnostic_logs
        live = self.root / 'live'
        for age in range(12):
            touch(live / f'events-{age:02d}.jsonl', age)
        touch(live / 'startup-error-a.log', 1)
        touch(live / 'hang-diagnostics' / 'thread-stacks-1.jsonl', 0)
        self.assertIsNone(prune(live, 7))
        self.assertEqual(sorted(p.name for p in live.glob('events-*.jsonl')),
                         [f'events-{age:02d}.jsonl' for age in range(12)])
        self.assertTrue((live / 'startup-error-a.log').is_file())
        self.assertTrue((live / 'hang-diagnostics' / 'thread-stacks-1.jsonl').is_file())

    def test_qt_startup_prune_statements_preserve_unknown_files_and_none_abi(self):
        # Execute the actual Qt startup statements, not a reimplementation.
        from unittest.mock import patch
        import diagnostic_export
        from client_paths import RuntimePaths
        paths = RuntimePaths(self.root, production=False)
        live = paths.work_root / 'nightmare-live'
        sentinel = touch(live / 'events-user.jsonl', 0)
        state = paths.work_root / 'map-packages'
        archive = touch(state / 'downloads' / f'pack-{"a" * 64}.zip', 0)
        unknown = touch(state / 'downloads' / 'user-download.zip', 1)
        partial = touch(state / 'downloads' / 'star-map-user.part', 2)
        receipt = state / 'pack.json'
        receipt.write_text(json.dumps(dict(packageId='pack', archiveSha256='a' * 64)), encoding='utf-8')
        before = {path: path.read_bytes() for path in (sentinel, archive, unknown, partial, receipt)}
        results = []
        def observe_prune(*args):
            result = prune_diagnostic_logs(*args)
            results.append(result)
            return result
        with patch.object(diagnostic_export, 'prune_diagnostic_logs', side_effect=observe_prune) as call, \
             patch('star_map_download.prune_installed_downloads', wraps=prune_installed_downloads) as downloads:
            exec(qt_startup_statements(), dict(self=SimpleNamespace(sandbox=self.root, paths=paths)))
            call.assert_called_once_with(live, 7)
            downloads.assert_not_called()
        self.assertEqual(results, [None])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(set((state / 'downloads').iterdir()), {archive, unknown, partial})
        status = diagnostic_export.diagnostic_log_retention_status()
        self.assertEqual(status['legacyHistory'], 'preserved-unowned-not-pruned')
        self.assertEqual(status['budgetScope'], 'new-managed-logs-only-not-all-historical-files')
        self.assertEqual(status['boundaryJournal'], 'events-qt-lifecycle-ring.jsonl')
        self.assertEqual(status['boundaryPrevious'], 'events-qt-lifecycle-ring-previous.jsonl')
        self.assertEqual(status['boundaryFileBytes'], 1024 * 1024)
        self.assertEqual(status['boundaryHistoricalPidFiles'], 'retained-not-adopted')

    def test_failure_budget_evicts_oldest_images_not_the_journal(self):
        failures = self.root / 'memory' / 'failures' / 'm' / '1'
        for age in range(5):
            touch(failures / f'{age}.jpg', age, 100)
        touch(failures / '.inflight.tmp', 0, 100)
        self.store._failure_sampling.max_disk_bytes = 450
        self.store._reserve_failure_bytes(150)
        # 600 bytes counted (the temporary too); three oldest images go to fit 150 more.
        self.assertEqual(sorted(p.name for p in failures.glob('*.jpg')), ['3.jpg', '4.jpg'])
        self.assertTrue((failures / '.inflight.tmp').is_file())
        self.assertEqual(self.store._failure_disk_bytes, 450)
        with self.assertRaisesRegex(OSError, 'budget-exhausted'):
            self.store._reserve_failure_bytes(1000)

    def test_success_frames_keep_newest_per_floor(self):
        fit = dict(success=True, profileCurrentFrameValidated=True, matrixSourceToClient=np.eye(3).tolist())
        for seed in range(9):
            self.store.record_alignment_success_evidence('m', '1', fit, frame(seed), route_profile_id='r')
        rows = (self.root / 'memory' / 'alignment-success-evidence.jsonl').read_text('utf-8').splitlines()
        kept = list((self.root / 'memory' / 'runtime-successes' / 'm' / '1').iterdir())
        self.assertEqual(len(rows), 9)
        self.assertEqual(len(kept), candidate.SUCCESS_SAMPLES_PER_FLOOR)
        self.assertIn(self.root / 'memory' / json.loads(rows[-1])['samplePath'], kept)

    def test_confirmation_crops_bounded_without_changing_exemplars(self):
        rows = [self.store.record_confirmation('m', '1', frame(seed)) for seed in range(16)]
        on_disk = list((self.root / 'memory' / 'samples' / 'm' / '1').iterdir())
        self.assertEqual(len(on_disk), candidate.CONFIRMATION_SAMPLES_ON_DISK)
        newest = [self.root / 'memory' / row['samplePath'] for row in reversed(rows[-6:])]
        self.assertEqual(self.store.exemplar_paths('1')['m'], newest)
        self.assertEqual(self.store.confirmation_counts('1')['m'], candidate.CONFIRMATION_SAMPLES_ON_DISK)
        self.assertEqual(len(self.store.records()), 16)

    def test_only_installed_download_archives_are_removed(self):
        state = self.root / 'work' / 'map-packages'
        downloads = state / 'downloads'
        installed, other = 'a' * 64, 'b' * 64
        touch(downloads / f'pack-{installed}.zip', 0)
        touch(downloads / f'pack-{other}.zip', 0)
        touch(downloads / f'new-{installed}.zip', 0)
        touch(downloads / 'star-map-x.part', 0)
        (state / 'pack.json').write_text(json.dumps(dict(packageId='pack', archiveSha256=installed)), 'utf-8')
        self.assertEqual(prune_installed_downloads(downloads, self.root), [f'pack-{installed}.zip'])
        self.assertEqual(sorted(p.name for p in downloads.iterdir()),
                         [f'new-{installed}.zip', f'pack-{other}.zip', 'star-map-x.part'])

    def test_pending_import_work_keeps_every_download(self):
        state = self.root / 'work' / 'map-packages'
        archive = touch(state / 'downloads' / f'pack-{"a" * 64}.zip', 0)
        (state / 'pack.json').write_text(json.dumps(dict(packageId='pack', archiveSha256='a' * 64)), 'utf-8')
        for marker in ('pending-upgrade.json', 'main-import-request.json', 'import.lock',
                       'qt-import-pending.json', 'qt-recovery-pending.json'):
            with self.subTest(marker=marker):
                (state / marker).write_text('{}', 'utf-8')
                self.assertEqual(prune_installed_downloads(state / 'downloads', self.root), [])
                self.assertTrue(archive.is_file())
                (state / marker).unlink()
        self.assertEqual(prune_installed_downloads(state / 'downloads', self.root), [archive.name])


class StartupWiringTests(unittest.TestCase):
    def test_qt_client_prunes_before_opening_their_logs(self):
        from unittest.mock import patch
        import diagnostic_export
        import diagnostic_storage
        from client_paths import RuntimePaths
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            paths = RuntimePaths(root, production=False)
            live = paths.work_root / 'nightmare-live'
            events = []
            write_log = diagnostic_storage.append_record
            def observe_prune(*args):
                self.assertEqual(list(live.glob('events-qt-lifecycle-*.jsonl')), [])
                events.append('prune')
                return prune_diagnostic_logs(*args)
            def observe_write(*args, **kwargs):
                events.append('log-open')
                return write_log(*args, **kwargs)
            owner = SimpleNamespace(sandbox=root, paths=paths)
            # Only opt-in tracing is substituted; the startup statements and
            # lifecycle file open/write/flush are the production implementation.
            with patch.object(diagnostic_export, 'prune_diagnostic_logs', side_effect=observe_prune) as prune, \
                 patch('star_map_download.prune_installed_downloads', wraps=prune_installed_downloads) as downloads, \
                 patch('client_lifecycle_trace.create_lifecycle_trace', return_value=None), \
                 patch('s1_candidate_purpose.packaged_native_candidate_purpose', return_value=None), \
                 patch.object(diagnostic_storage, 'append_record', side_effect=observe_write):
                exec(qt_startup_statements(include_lifecycle=True), dict(self=owner))
                prune.assert_called_once_with(live, 7)
                downloads.assert_not_called()
            self.assertEqual(events, ['prune', 'log-open'])
            self.assertEqual(owner.lifecycle.path.name, 'events-qt-lifecycle-ring.jsonl')
            rows = [json.loads(row) for row in owner.lifecycle.path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual([row['stage'] for row in rows], ['client-created'])


class LifecycleJournalRetentionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name).resolve()
        self.live = self.root / 'nightmare-live'
        self.live.mkdir()
        from client_lifecycle import LifecycleJournal
        self.journal = LifecycleJournal(self.root)

    def tearDown(self):
        self.folder.cleanup()

    def test_boundary_record_keeps_schema_fields_and_drops_free_text(self):
        started, release = threading.Event(), threading.Event()
        def hold():
            started.set()
            release.wait(5)
        worker = threading.Thread(target=hold, name='AliceSecret')
        worker.start()
        started.wait(5)
        try:
            self.journal.record_event(dict(
                stage='client-created', exitCode=7, sourceCommit='a' * 40, buildFingerprint='ABCD1234',
                closing=True, closeReady=False, hookRunning=False, pendingWrites=True,
                reason='not-a-real-code-with-secret',
                pools={'session': 1, 'resources': 0, 'settings': 2, 'privateEvidence': 1,
                       'AliceSecret': 3, 'C:\\Users\\alice\\secret': 4}))
        finally:
            release.set()
            worker.join(5)
        text = self.journal.path.read_text(encoding='utf-8')
        row = json.loads(text.splitlines()[-1])
        self.assertEqual(row['event'], 'qt-lifecycle')
        self.assertEqual(row['stage'], 'client-created')
        self.assertEqual(row['exitCode'], 7)
        self.assertEqual(row['sourceCommit'], 'a' * 40)
        self.assertEqual(row['buildFingerprint'], 'ABCD1234')
        self.assertEqual(row['pools'], dict(session=1, resources=0, settings=2, privateEvidence=1))
        self.assertEqual(row['writerActiveThreads'], [3, 4])
        self.assertEqual(row['closing'], True)
        self.assertEqual(row['pendingWrites'], True)
        self.assertNotIn('AliceSecret', text)
        self.assertNotIn('not-a-real-code-with-secret', text)
        self.assertNotIn('Users', text)
        self.assertTrue(any(item.get('thread_name_prefix') == 'MainThread' for item in row['pythonThreads']))
        self.assertTrue(all('name' not in item for item in row['pythonThreads']))
        self.assertEqual(self.journal.path.name, 'events-qt-lifecycle-ring.jsonl')

    def test_shutdown_stages_round_trip(self):
        stages = ('close-requested', 'close-draining', 'close-ready', 'about-to-quit',
                  'app-loop-return', 'shutdown-entered', 'resource-workers-drained', 'shutdown-completed')
        for stage in stages:
            self.journal.record_event(dict(stage=stage, exitCode=0))
        rows = [json.loads(line) for line in self.journal.path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['stage'] for row in rows], list(stages))
        self.assertTrue(all(row['exitCode'] == 0 for row in rows))

    def test_boundary_slot_names_do_not_collide(self):
        from diagnostic_storage import SLOT_NAMES
        names = list(SLOT_NAMES.values())
        previous = [Path(name).stem + '-previous' + Path(name).suffix for name in names]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(set(names + previous)), len(names) + len(previous))
        self.assertEqual(SLOT_NAMES['boundary'], 'events-qt-lifecycle-ring.jsonl')

    def test_historical_pid_files_stay_and_new_writes_use_two_slots(self):
        from unittest.mock import patch
        from client_lifecycle import FILE_LIMIT
        historical = self.live / 'events-qt-lifecycle-99.jsonl'
        backup = self.live / 'events-qt-lifecycle-99.jsonl.1'
        historical.write_bytes(b'historical-journal')
        backup.write_bytes(b'historical-backup')
        with patch('client_lifecycle.FILE_LIMIT', 4096):
            for index in range(40):
                self.journal.record_event(dict(stage='close-ready', exitCode=index))
        self.assertEqual(historical.read_bytes(), b'historical-journal')
        self.assertEqual(backup.read_bytes(), b'historical-backup')
        rings = list(self.live.glob('events-qt-lifecycle-ring*.jsonl'))
        self.assertTrue(rings)
        self.assertLessEqual(len(rings), 2)
        self.assertLessEqual(sum(path.stat().st_size for path in rings), 2 * 4096)
        for path in rings:
            self.assertLessEqual(path.stat().st_size, 4096)
            self.assertIn('qt-lifecycle', path.read_text(encoding='utf-8'))
        self.assertEqual(FILE_LIMIT, 1024 * 1024)
        names = {path.name for path in self.live.iterdir()}
        self.assertIn('events-qt-lifecycle-99.jsonl', names)
        self.assertIn('events-qt-lifecycle-99.jsonl.1', names)
        self.assertFalse(any(name.startswith('events-qt-lifecycle-') and name.endswith('.jsonl')
                             and 'ring' not in name and name != 'events-qt-lifecycle-99.jsonl'
                             for name in names))

    def test_linked_ring_does_not_replace_its_target(self):
        outside = self.root / 'outside.jsonl'
        outside.write_text('outside', encoding='utf-8')
        link = self.live / 'events-qt-lifecycle-ring.jsonl'
        link.symlink_to(outside)
        self.journal.record_event(dict(stage='client-created', exitCode=1))
        self.assertEqual(outside.read_text(encoding='utf-8'), 'outside')
        self.assertTrue(link.is_symlink())

    def test_unowned_ring_file_is_left_unchanged(self):
        foreign = self.live / 'events-qt-lifecycle-ring.jsonl'
        foreign.write_text('USER FILE', encoding='utf-8')
        before = {path: path.read_bytes() for path in self.live.iterdir()}
        self.journal.record_event(dict(stage='client-created', exitCode=1))
        self.assertEqual(foreign.read_text(encoding='utf-8'), 'USER FILE')
        self.assertEqual(before[foreign], foreign.read_bytes())
        self.assertFalse((self.live / 'events-qt-lifecycle-ring-previous.jsonl').exists())


if __name__ == '__main__':
    unittest.main()
