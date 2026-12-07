"""Regression checks for rejecting unsafe or broken updates before the switch."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == 'posix', 'The updater is a Linux service')
class DownloaderUpdateTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'deploy' / 'update-yt-dlp.py'
        spec = importlib.util.spec_from_file_location('downloader_update', path)
        self.updater = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.updater)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.old = self.root / 'releases' / '2026.10.26'
        self.old.mkdir(parents=True)
        (self.old / 'yt-dlp').write_bytes(b'working version')
        self.current = self.root / 'current'
        self.current.symlink_to(Path('releases') / self.old.name)
        self.candidate = b'new release'
        self.tag = '2026.12.06'
        self.url = self.updater.RELEASES + self.tag + '/yt-dlp'
        self.release = {
            'tag_name': self.tag, 'draft': False, 'prerelease': False,
            'assets': [{'name': 'yt-dlp', 'browser_download_url': self.url,
                        'digest': 'sha256:' + hashlib.sha256(self.candidate).hexdigest()}],
        }

    def fetch(self, url, _limit):
        if url == self.updater.LATEST:
            return json.dumps(self.release).encode()
        self.assertEqual(url, self.url)
        return self.candidate

    def test_failed_short_or_clipped_probe_preserves_active_release(self):
        with (patch.object(self.updater, 'fetch', side_effect=self.fetch),
              patch.object(self.updater, 'run', return_value=self.tag.encode()),
              patch.object(self.updater, 'verify_source', side_effect=[None, RuntimeError('clip failed')])):
            with self.assertRaisesRegex(RuntimeError, 'clip failed'):
                self.updater.update(self.root, self.root)
        self.assertEqual(self.current.resolve(), self.old)
        self.assertEqual(list((self.root / 'releases').iterdir()), [self.old])

    def test_both_probes_pass_before_switch_and_previous_version_remains(self):
        def verify(binary, _scratch, _video, _clipped):
            self.assertEqual(self.current.resolve(), self.old)
            self.assertEqual(binary.read_bytes(), self.candidate)

        with (patch.object(self.updater, 'fetch', side_effect=self.fetch),
              patch.object(self.updater, 'run', return_value=self.tag.encode()),
              patch.object(self.updater, 'verify_source', side_effect=verify) as probe):
            self.updater.update(self.root, self.root)
            self.assertEqual([c.args[-1] for c in probe.call_args_list], [False, True])
        self.assertEqual((self.current / 'yt-dlp').read_bytes(), self.candidate)
        self.assertEqual((self.old / 'yt-dlp').read_bytes(), b'working version')

    def test_untrusted_download_is_rejected_before_candidate_execution(self):
        self.release['assets'][0]['digest'] = 'sha256:' + '0' * 64
        with (patch.object(self.updater, 'fetch', side_effect=self.fetch),
              patch.object(self.updater, 'run') as run):
            with self.assertRaisesRegex(ValueError, 'SHA-256 did not match'):
                self.updater.update(self.root, self.root)
            run.assert_not_called()
        self.assertEqual(self.current.resolve(), self.old)

    def test_same_release_skips_download_and_probes(self):
        self.current.unlink()
        installed = self.root / 'releases' / self.tag
        installed.mkdir()
        (installed / 'yt-dlp').write_bytes(self.candidate)
        self.current.symlink_to(Path('releases') / self.tag)
        with (patch.object(self.updater, 'fetch', side_effect=self.fetch) as fetch,
              patch.object(self.updater, 'verify_source') as probe):
            self.updater.update(self.root, self.root)
            fetch.assert_called_once()
            probe.assert_not_called()
