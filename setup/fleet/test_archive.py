"""Verify the offline report through the same HTTP interface Lichtblick uses."""
import hashlib
from http.client import HTTPConnection
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import archive


class OfflineArchiveTests(unittest.TestCase):
    def test_shipped_layout_and_indexed_report(self):
        server = archive.start_archive(0)
        self.assertIsNotNone(server, "The operator checkout needs the small report and the v6 layout.")
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = urlsplit(server.url)
        options = parse_qs(url.query)
        self.assertEqual(options["ds"], ["remote-file"])
        self.assertEqual(urlsplit(options["layoutUrl"][0]).path, "/" + archive.LAYOUT)
        report_url = urlsplit(options["ds.url"][0])
        self.assertEqual(report_url.netloc, url.netloc)
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", report_url.path)
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(hashlib.sha256(response.read()).hexdigest(),
                         "b2f32117d45fbb7175c4a808b7f4bbb28edacd7c0c1147079a306047d37750c3")
        for span in ("bytes=0-7", "bytes=-8"):
            conn.request("GET", report_url.path, headers={"Range": span})
            response = conn.getresponse()
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b"\x89MCAP0\r\n")
        conn.request("GET", "/bridge")
        response = conn.getresponse()
        self.assertEqual(response.status, 404)
        response.read()

    def test_missing_or_unhydrated_report_does_not_break_dashboard(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(archive, "ROOT", Path(folder)):
            self.assertIsNone(archive.start_archive(0))
            for name in (archive.REPORT, archive.LAYOUT, "navigation.html"):
                (Path(folder) / name).write_bytes(b"version https://git-lfs.github.com/spec/v1\n")
            self.assertIsNone(archive.start_archive(0))


if __name__ == "__main__":
    unittest.main()
