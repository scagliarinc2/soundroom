import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app


class AcrCloudTests(unittest.TestCase):
    def test_error_2004_passes_with_fingerprint_caveat_and_uses_trimmed_audio(self):
        response = Mock()
        response.json.return_value = {
            "status": {"code": 2004, "msg": "Can't generate fingerprint"}
        }

        def fake_ffmpeg(command, **kwargs):
            Path(command[-1]).write_bytes(b"normalized audio" * 4)
            return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

        with patch.dict(
            os.environ,
            {
                "ACRCLOUD_ACCESS_KEY": "test-key",
                "ACRCLOUD_ACCESS_SECRET": "test-secret",
                "ACRCLOUD_HOST": "identify.example.test",
            },
        ), patch.object(app.subprocess, "run", side_effect=fake_ffmpeg) as ffmpeg, patch.object(
            app.requests, "post", return_value=response
        ) as post:
            status, details = app.check_acrcloud(b"source audio", "mp3")

        self.assertEqual(status, 1)
        self.assertIn("No copyright match detected", details)
        self.assertIn("couldn't generate a fingerprint", details)
        self.assertIn("mostly silent", details)
        self.assertIn("not definitive copyright clearance", details)
        command = ffmpeg.call_args.args[0]
        self.assertIn("silenceremove=start_periods=1:start_duration=0.1:start_threshold=-60dB", command)
        self.assertNotIn("apad=pad_dur=15,atrim=duration=15", command)
        self.assertEqual(
            post.call_args.kwargs["files"]["sample"][1],
            b"normalized audio" * 4,
        )


if __name__ == "__main__":
    unittest.main()
