"""Real WorkerR2Uploader against a local fake Worker HTTP server.

The fake implements the same init/part/complete/status protocol as the
Workaway Worker (with a tiny server-chosen part size) so slicing,
streaming, headers, and error mapping are exercised over real HTTP.
"""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from runner.config import RunnerConfig
from runner.uploader import UploadError, WorkerR2Uploader


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self):
        server = self.server
        if server.reject_lease:
            self._send(409, {"ok": False, "error": "lease_lost"})
            return False
        if self.headers.get("Authorization") != "Bearer s3cret":
            self._send(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        if not self.path.startswith("/runner/jobs/job-1/upload/status"):
            self._send(404, {"ok": False})
            return
        if not self._check_auth():
            return
        if self.headers.get("x-lease-token") != "lease-1":
            self._send(409, {"ok": False, "error": "lease_lost"})
            return
        self._send(200, {"exists": False})

    def do_POST(self):
        parsed = urlparse(self.path)
        server = self.server
        if parsed.path == "/runner/jobs/job-1/upload/init":
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            server.init_payload = payload
            server.init_auth = self.headers.get("Authorization")
            self._send(200, {"uploadId": "up-test", "partSize": 8})
            return
        if parsed.path == "/runner/jobs/job-1/upload/part":
            if not self._check_auth():
                return
            if server.unknown_upload:
                self._send(409, {"ok": False, "error": "unknown_upload"})
                return
            number = int(parse_qs(parsed.query)["partNumber"][0])
            length = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(length)
            server.parts[number] = data
            server.part_headers = {
                "authorization": self.headers.get("Authorization"),
                "lease": self.headers.get("x-lease-token"),
                "upload": self.headers.get("x-upload-id"),
            }
            self._send(200, {"etag": f"etag-{number}", "partNumber": number})
            return
        if parsed.path == "/runner/jobs/job-1/upload/complete":
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or 0)
            server.complete_payload = json.loads(self.rfile.read(length) or b"{}")
            total = sum(len(v) for v in server.parts.values())
            self._send(200, {"ok": True, "size": total, "key": "jobs/job-1/video.mp4"})
            return
        self._send(404, {"ok": False})


class WorkerUploaderTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.parts = {}
        self.server.reject_lease = False
        self.server.unknown_upload = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        def _stop_server():
            self.server.shutdown()
            self.server.server_close()

        self.addCleanup(_stop_server)
        port = self.server.server_address[1]
        self.config = RunnerConfig(
            worker_base_url=f"http://127.0.0.1:{port}",
            runner_secret="s3cret",
        )
        self.uploader = WorkerR2Uploader(self.config)

    def test_multipart_upload_slices_file_and_completes(self):
        data = b"0123456789ABCDEFtail"  # 20 bytes, parts of 8 -> 8/8/4
        with tempfile.NamedTemporaryFile("wb", suffix=".mp4", delete=False) as handle:
            handle.write(data)
            path = handle.name
        self.addCleanup(os.unlink, path)

        self.assertIsNone(self.uploader.head("job-1", "lease-1"))
        upload_id, part_size = self.uploader.init_upload("job-1", "lease-1", len(data))
        self.assertEqual((upload_id, part_size), ("up-test", 8))
        self.assertEqual(self.server.init_payload["leaseToken"], "lease-1")
        self.assertEqual(self.server.init_payload["size"], len(data))

        parts = []
        offset = 0
        number = 1
        while offset < len(data):
            length = min(part_size, len(data) - offset)
            etag = self.uploader.upload_part(
                "job-1", "lease-1", upload_id, number, path, offset, length
            )
            parts.append({"partNumber": number, "etag": etag})
            offset += length
            number += 1

        joined = b"".join(self.server.parts[n] for n in sorted(self.server.parts))
        self.assertEqual(joined, data)
        self.assertEqual(
            self.server.part_headers,
            {
                "authorization": "Bearer s3cret",
                "lease": "lease-1",
                "upload": "up-test",
            },
        )
        size = self.uploader.complete_upload("job-1", "lease-1", upload_id, parts)
        self.assertEqual(size, len(data))
        self.assertEqual(self.server.complete_payload["parts"], parts)

    def test_lease_lost_maps_to_upload_error_flag(self):
        self.server.reject_lease = True
        with self.assertRaises(UploadError) as caught:
            self.uploader.head("job-1", "lease-1")
        self.assertTrue(caught.exception.lease_lost)

    def test_unknown_upload_maps_to_code(self):
        self.server.unknown_upload = True
        with tempfile.NamedTemporaryFile("wb", suffix=".mp4", delete=False) as handle:
            handle.write(b"12345678")
            path = handle.name
        self.addCleanup(os.unlink, path)
        with self.assertRaises(UploadError) as caught:
            self.uploader.upload_part("job-1", "lease-1", "up-test", 1, path, 0, 8)
        self.assertEqual(caught.exception.code, "unknown_upload")
        self.assertFalse(caught.exception.lease_lost)


if __name__ == "__main__":
    unittest.main()
