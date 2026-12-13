import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import kino_worker


class SubtitleRetryTest(unittest.TestCase):
    def test_retry_timeout_removes_partial_then_succeeds(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'sub.vtt')
            calls = []

            def run(cmd, **kwargs):
                calls.append(kwargs['timeout'])
                if len(calls) == 1:
                    with open(target, 'w', encoding='utf-8') as stream:
                        stream.write('partial')
                    raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
                self.assertFalse(os.path.exists(target))
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(kino_worker.subprocess, 'run', side_effect=run):
                result = kino_worker.extract_subtitle(['ffmpeg'], target, 600)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(calls, [600, 1200])

    def test_second_timeout_is_reported_and_partial_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'sub.vtt')
            def run(cmd, **kwargs):
                with open(target, 'w', encoding='utf-8') as stream:
                    stream.write('partial')
                raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
            with patch.object(kino_worker.subprocess, 'run', side_effect=run) as mock:
                with self.assertRaises(subprocess.TimeoutExpired):
                    kino_worker.extract_subtitle(['ffmpeg'], target, 600)
            self.assertEqual(mock.call_count, 2)
            self.assertFalse(os.path.exists(target))


if __name__ == '__main__':
    unittest.main()
