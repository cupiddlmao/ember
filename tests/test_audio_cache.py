import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.audio_cache import AudioStore


class _SteppingClock:
    """A clock whose every reading is a distinct, later instant.

    Recency is stored as ``last_used_at``, so two operations that land in the
    same real clock tick tie, and a tie-break rather than recency decides what
    eviction removes. Stepping a stand-in clock keeps the test about ordering
    instead of about how fine-grained the host's clock happens to be.
    """

    def __init__(self, start=1_000.0):
        self.now = start

    def time(self):
        self.now += 1.0
        return self.now


TRACK = {
    'id': '0123456789abcdef',
    'name': 'Awake',
    'artists': ['Tycho'],
    'album': 'Awake',
    'duration_ms': 284000,
}


class AudioStoreTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.store = AudioStore(
            cache_root=self.root / 'cache',
            download_root=self.root / 'downloads',
            index_path=self.root / 'audio-index.sqlite3',
            limit=250,
        )
        self.fetches = 0
        self.addCleanup(self.folder.cleanup)

    def fake_download(self, track, folder):
        self.fetches += 1
        folder = Path(folder)
        path = folder / (track['id'] + '.flac')
        path.write_bytes(b'x' * 100)
        return {**track, 'name': track['name'] + ' (resolved)'}, path

    def download(self, track, **options):
        return self.store.download(track, fetch=self.fake_download, **options)

    def track(self, track_id, name='Track'):
        return {**TRACK, 'id': track_id, 'name': name}

    def test_explicit_download_is_private_persistent_and_removable(self):
        result = self.download(TRACK, pinned=True)
        self.assertTrue(result['pinned'])
        self.assertTrue(result['path'].is_relative_to(self.store.download_root))
        self.assertEqual(result['path'].stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.lookup(TRACK)['path'], result['path'])
        self.assertEqual(self.store.downloaded_tracks()[0]['name'], 'Awake (resolved)')
        self.assertEqual(self.store.stats()['pinned_count'], 1)

        self.store.clear_auto()
        self.assertIsNotNone(self.store.lookup(TRACK))
        self.assertTrue(self.store.remove(TRACK['id']))
        self.assertIsNone(self.store.lookup(TRACK))

    def test_automatic_cache_is_bounded_and_lru_evicts_oldest(self):
        first = self.track('aaaaaaaaaaaaaaaa', 'First')
        second = self.track('bbbbbbbbbbbbbbbb', 'Second')
        third = self.track('cccccccccccccccc', 'Third')
        with patch('core.audio_cache.time', _SteppingClock()):
            self.download(first)
            self.download(second)
            self.store.lookup(first)
            self.download(third)
            self.assertIsNotNone(self.store.lookup(first))
            self.assertIsNone(self.store.lookup(second))
            self.assertIsNotNone(self.store.lookup(third))
        self.assertLessEqual(self.store.stats()['auto_bytes'], 250)

    def test_automatic_copy_can_be_promoted_without_redownloading(self):
        cached = self.download(TRACK)
        self.assertFalse(cached['pinned'])
        self.assertTrue(cached['path'].is_relative_to(self.store.cache_root))
        pinned = self.store.pin(TRACK['id'])
        self.assertTrue(pinned['pinned'])
        self.assertTrue(pinned['path'].is_relative_to(self.store.download_root))
        self.store.clear_auto()
        self.assertEqual(self.store.lookup(TRACK)['path'], pinned['path'])
        self.assertEqual(self.fetches, 1)

    def test_clear_invalidates_running_and_queued_auto_downloads(self):
        epoch = self.store.generation

        def clear_during_download(track, folder):
            result = self.fake_download(track, folder)
            self.store.clear_auto()
            return result

        self.assertIsNone(
            self.store.download(TRACK, fetch=clear_during_download)
        )
        self.assertIsNone(self.store.entry(TRACK['id']))
        self.assertFalse(list(self.store.cache_root.rglob('*.flac')))
        self.assertIsNone(self.store.download(TRACK, expected_generation=epoch))
        self.assertTrue(
            self.download(TRACK, pinned=True, expected_generation=epoch)['pinned']
        )

    def test_missing_file_is_pruned(self):
        result = self.download(TRACK, pinned=True)
        result['path'].unlink()
        self.assertIsNone(self.store.entry(TRACK['id']))
        self.assertEqual(self.store.stats()['pinned_count'], 0)

    def test_cleanup_removes_abandoned_temporary_directories(self):
        temp = self.store.cache_root / 'tmp' / 'abandoned'
        temp.mkdir(parents=True)
        (temp / 'partial.part').write_bytes(b'partial')
        self.store.cleanup()
        self.assertFalse(temp.exists())

    def test_cleanup_keeps_valid_cached_rows(self):
        self.download(TRACK, pinned=True)
        self.store.cleanup()
        self.assertIsNotNone(self.store.lookup(TRACK))


if __name__ == '__main__':
    unittest.main()
