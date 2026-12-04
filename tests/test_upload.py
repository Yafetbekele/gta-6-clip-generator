"""Exercise the upload adapters with official API response shapes."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

import requests

from gta_clips.upload import youtube
from gta_clips.upload.common import Upload, UploadError


def response(status, body=None, **headers):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers)
    result._content = json.dumps(body or {}).encode()
    return result


class UploadTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        source = Path(directory.name) / "clip.mp4"
        source.write_bytes(b"example video")
        self.clip = Upload(
            {"id": "12-1", "title": "Clip", "description": "Streamer credit", "hashtags": "#Gaming",
             "visibility": "private", "made_for_kids": False}, source, "fixture-token", {}, {}, lambda _: None,
        )

    def test_youtube_saves_session_before_final_put_and_probes_after_timeout(self):
        endpoint = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture"
        with patch("gta_clips.upload.youtube.request", side_effect=[
            response(200, Location=endpoint), UploadError("Timed out", retry=True),
        ]):
            with self.assertRaises(UploadError):
                youtube.send(self.clip)
        self.assertEqual(self.clip.checkpoint, {"session": endpoint, "sent_final_chunk": True})
        with patch("gta_clips.upload.youtube.request", return_value=response(200, {"id": "abc"})) as request:
            result = youtube.send(self.clip)
        self.assertEqual(result.remote_id, "abc")
        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["headers"]["Content-Range"], "bytes */13")
