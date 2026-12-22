"""Cloud download safety checks. No internet or printer needed: web replies and DNS are faked.

Run:  python tests/test_safe_download.py
"""
import gzip
import io
import json
import os
import socket
import tempfile
import threading
import types
import unittest
from unittest import mock

import requests
import urllib3

from test_cfs_mapping import load_bridge

bridge = load_bridge()

LINK = "https://file2-cdn.creality.com/x/part.gcode.gz?Signature=TOPSECRET"
GCODE = b"; model_name = test cube\nG28\n" + b"G1 X10 Y10 E1\n" * 5000
PUBLIC, PRIVATE = "93.184.216.34", "192.168.1.50"
GB = 1024 ** 3


class Site(requests.adapters.BaseAdapter):
    """Stands in for the web: {link without query: (status, headers, body)}."""

    def __init__(self, pages):
        super().__init__()
        self.pages, self.asked = pages, []

    def send(self, request, **kwargs):
        self.asked.append(request.url)
        status, headers, body = self.pages[request.url.split("?")[0]]
        r = requests.Response()
        r.status_code, r.url, r.request = status, request.url, request
        r.headers = requests.structures.CaseInsensitiveDict(headers)
        r.raw = urllib3.HTTPResponse(io.BytesIO(body), headers=headers, status=status, preload_content=False)
        return r

    def close(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.logs, self.tmp = [], []
        self.dns = {"evil.example": [PRIVATE], "mixed.example": [PUBLIC, "127.0.0.1"]}
        self.site = Site({})
        self.patch("BASE_DIR", self.dir.name)
        self.patch("STATE_CACHE_PATH", os.path.join(self.dir.name, "state_cache.json"))
        self.patch("log", self.logs.append)
        self.patch("free_space_mb", lambda: 50000.0)
        self.patch("PublicOnlyAdapter", lambda: self.site)
        self.start(mock.patch.object(socket, "getaddrinfo", self.lookup))
        self.disk_free = 50 * GB
        self.start(mock.patch.object(bridge.shutil, "disk_usage",
                                     lambda p: types.SimpleNamespace(free=self.disk_free)))

    def start(self, p):
        p.start()
        self.addCleanup(p.stop)

    def patch(self, name, value):
        self.start(mock.patch.object(bridge, name, value))

    def lookup(self, host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in self.dns.get(host, [PUBLIC])]

    def serve(self, body, link=LINK, status=200, **headers):
        self.site.pages[link.split("?")[0]] = (status, {k.replace("_", "-"): v for k, v in headers.items()}, body)

    def get(self, link=LINK, **kwargs):
        path, name = bridge.download_cloud_gcode(link, self.tmp, **kwargs)
        with open(path, "rb") as f:
            return f.read(), name

    def refused(self, words, link=LINK, **kwargs):
        with self.assertRaises(bridge.DownloadError) as c:
            self.get(link, **kwargs)
        self.assertIn(words, str(c.exception))
        self.assertNotIn("TOPSECRET", str(c.exception) + "".join(self.logs))

    @staticmethod
    def crc(data):
        return str(bridge.python_crc64()(data, 0))

    def leftovers(self):
        return [n for n in os.listdir(self.dir.name) if n.startswith(bridge.TEMP_PREFIX)]


class Download(Base):
    def test_gzipped_file(self):
        body = gzip.compress(GCODE)
        self.serve(body, x_oss_hash_crc64ecma=self.crc(body),
                   Content_Disposition="attachment; filename=\"a.gcode\"; filename*=UTF-8''My%20part.gcode")
        self.assertEqual(self.get(), (GCODE, "My_part.gcode"))
        self.assertIn("[+] Download checksum OK.", self.logs)
        self.assertEqual(len(self.leftovers()), 1)  # only the unzipped file is kept

    def test_plain_file(self):
        self.serve(GCODE, x_oss_hash_crc64ecma=self.crc(GCODE), Content_Length=str(len(GCODE)))
        self.assertEqual(self.get(), (GCODE, "test_cube.gcode"))

    def test_gzip_content_encoding_is_checked_as_sent_and_unzipped_once(self):
        body = gzip.compress(GCODE)
        self.serve(body, x_oss_hash_crc64ecma=self.crc(body), Content_Encoding="gzip")
        self.assertEqual(self.get()[0], GCODE)

    def test_gz_file_gzipped_again_for_transfer(self):
        self.serve(gzip.compress(gzip.compress(GCODE)), Content_Encoding="gzip")
        self.assertEqual(self.get()[0], GCODE)

    def test_http_refused(self):
        self.refused("not https", "http://file2-cdn.creality.com/x/part.gcode.gz?Signature=TOPSECRET")
        self.assertEqual(self.site.asked, [])

    def test_private_addresses_refused(self):
        for host in ("evil.example", "mixed.example"):
            self.refused("private or local", f"https://{host}/a.gcode?k=TOPSECRET")
        self.assertEqual(self.site.asked, [])

    def test_address_ranges(self):
        for a in ("10.0.0.1", "172.16.0.1", PRIVATE, "127.0.0.1", "169.254.169.254", "0.0.0.0", "100.64.0.1",
                  "224.0.0.1", "::1", "fe80::1%eth0", "fd00::1", "fec0::1", "::ffff:192.168.1.5",
                  "64:ff9b::c0a8:105", "2002:c0a8:105::1", "nonsense"):
            self.assertFalse(bridge.is_public_ip(a), a)
        for a in (PUBLIC, "8.8.8.8", "2606:4700::1111", "64:ff9b::808:808"):
            self.assertTrue(bridge.is_public_ip(a), a)

    def test_connected_address_is_checked_too(self):
        """DNS said public, but the connection landed on a local address: nothing may be sent."""
        got = []
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)

            def accept():
                conn, _ = server.accept()
                with conn:
                    conn.settimeout(5)
                    got.append(conn.recv(100))
            t = threading.Thread(target=accept, daemon=True)
            t.start()
            conn = bridge.PublicOnlyConnection("127.0.0.1", server.getsockname()[1], timeout=5)
            with mock.patch.object(socket, "getaddrinfo", lambda h, p, *a, **k: [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]):
                with self.assertRaises(bridge.DownloadError):
                    conn.connect()
            t.join(5)
        self.assertEqual(got, [b""])

    def test_redirects(self):
        self.serve(GCODE, "https://other.crealitycloud.com/b.gcode")
        self.serve(b"", status=302, Location="https://other.crealitycloud.com/b.gcode?k=TOPSECRET")
        self.assertEqual(self.get()[0], GCODE)
        self.assertNotIn("TOPSECRET", "".join(self.logs))

    def test_redirect_to_private_address_refused(self):
        self.serve(b"", status=302, Location="https://evil.example/b.gcode")
        self.refused("private or local")
        self.assertEqual(len(self.site.asked), 1)

    def test_redirect_to_http_refused(self):
        self.serve(b"", status=302, Location="http://other.crealitycloud.com/b.gcode")
        self.refused("not https")

    def test_endless_redirect_refused(self):
        self.serve(b"", status=302, Location=LINK)
        self.refused("too many times")

    def test_download_too_big_whatever_content_length_says(self):
        self.patch("MAX_DOWNLOAD_BYTES", 10000)
        self.serve(GCODE, Content_Length="10")
        self.refused("download is bigger")

    def test_unzipped_too_big(self):
        self.patch("MAX_UNZIPPED_BYTES", 3 * bridge.MB)
        self.serve(gzip.compress(b"\0" * (20 * bridge.MB)))
        self.refused("unzipped file is bigger")
        self.assertLessEqual(max(os.path.getsize(p) for p in self.tmp), 3 * bridge.MB)

    def test_storage_never_fills(self):
        self.serve(GCODE)
        self.disk_free = bridge.MIN_FREE_BYTES + 1000
        self.refused("enough free space")

    def test_no_room_for_moonrakers_copy(self):
        self.serve(GCODE)
        self.patch("free_space_mb", lambda: 100.0)
        self.refused("enough free space")

    def test_two_downloads_cannot_both_claim_the_same_space(self):
        self.serve(GCODE)
        self.patch("free_space_mb", lambda: 100.1)  # room for one copy above the 100 MB kept free
        self.get()
        self.refused("enough free space")
        os.remove(self.tmp[0])  # the first one is finished
        self.get()

    def test_wrong_checksum(self):
        body = gzip.compress(GCODE)
        self.serve(body, x_oss_hash_crc64ecma=self.crc(body + b"x"))
        with mock.patch.object(bridge, "unzipped_chunks") as unzip:
            self.refused("checksum")
        unzip.assert_not_called()

    def test_missing_checksum(self):
        self.serve(gzip.compress(GCODE))
        self.assertEqual(self.get()[0], GCODE)
        self.assertTrue(any("no usable checksum" in m for m in self.logs))

    def test_crc64_known_answer(self):
        for update in filter(None, (bridge.python_crc64(), bridge.fast_crc64())):
            self.assertEqual(update(b"6789", update(b"12345", 0)), 11051210869376104954)

    def test_damaged_zip_cut_short_and_empty(self):
        self.serve(gzip.compress(GCODE)[:-20])
        self.refused("damaged or incomplete")
        self.serve(GCODE, Content_Length=str(len(GCODE) + 1))
        self.refused("cut short")
        self.serve(b"")
        self.refused("cut short")

    def test_http_error(self):
        self.serve(b"denied", status=403)
        self.refused("HTTP 403")

    def test_unknown_site_only_logged(self):
        self.serve(GCODE, "https://files.example.org/a.gcode")
        self.assertEqual(self.get("https://files.example.org/a.gcode?k=TOPSECRET")[0], GCODE)
        self.assertTrue(any("'files.example.org' is not on the bridge's known list" in m for m in self.logs))
        self.assertNotIn("TOPSECRET", "".join(self.logs))

    def test_allowed_sites_setting(self):
        self.assertEqual(bridge.site_list("https://Creality.com/, *.b.com"), ["creality.com", "b.com"])
        self.assertEqual(bridge.site_list(None), [])
        self.patch("ALLOWED_DOWNLOAD_SITES", ["creality.com"])
        self.serve(GCODE)
        self.assertEqual(self.get()[0], GCODE)
        self.refused("allowed_download_sites", "https://notcreality.com/a.gcode")

    def test_startup_removes_old_temp_files(self):
        for name in (".cc_dl_old", "config.json"):
            open(os.path.join(self.dir.name, name), "w").close()
        bridge.remove_old_temp_files()
        self.assertEqual(os.listdir(self.dir.name), ["config.json"])


class Commands(Base):
    """The whole way from the cloud's message to Moonraker (faked)."""

    def setUp(self):
        super().setUp()
        self.uploads = []
        self.client = mock.Mock()
        self.patch("print_state", lambda: "standby")
        self.patch("send_gcode", lambda cmd: None)
        self.patch("moonraker_post", lambda *a, **k: None)
        self.start(mock.patch.object(bridge.time, "sleep", lambda s: None))
        self.start(mock.patch.object(bridge.requests, "post", self.upload))
        self.start(mock.patch.object(bridge.threading, "Thread", self.run_now))
        bridge.SEND_JOBS.clear()
        bridge.IS_DOWNLOADING = False

    @staticmethod
    def run_now(target, args=(), **kwargs):
        return types.SimpleNamespace(start=lambda: target(*args))

    def upload(self, url, data=None, **kwargs):
        self.uploads.append(b"".join(data))
        return mock.Mock(status_code=200)

    def send(self, **params):
        payload = json.dumps({"method": "set", "params": params}).encode()
        bridge.on_message(self.client, None, types.SimpleNamespace(
            topic="v1/devices/me/rpc/request/1", payload=payload))
        return json.loads(self.client.publish.call_args[0][1])

    def nothing_started(self, words):
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.leftovers(), [])
        self.assertIsNone(bridge.START_JOB)
        self.assertFalse(bridge.IS_DOWNLOADING)
        self.assertTrue(any(words in m for m in self.logs), self.logs)
        self.assertNotIn("TOPSECRET", "".join(self.logs))

    def test_good_print(self):
        self.serve(gzip.compress(GCODE))
        self.send(printId="p1", print=LINK)
        self.assertEqual(len(self.uploads), 1)
        self.assertIn(b'name="print"\r\n\r\ntrue', self.uploads[0])
        self.assertIn(GCODE, self.uploads[0])
        self.assertTrue(bridge.IS_DOWNLOADING)  # until Klipper reports "printing"
        self.assertEqual(self.leftovers(), [])

    def test_http_print_refused(self):
        for link in (LINK.replace("https", "http"), LINK.replace("https", "HTTP")):
            self.assertEqual(self.send(printId="p1", print=link)["error"], "download link is not https")
            self.nothing_started("not https")
        self.assertEqual(self.site.asked, [])

    def test_http_print_keeps_the_running_prints_details(self):
        bridge.CURRENT_PRINT_ID, bridge.PRINT_START_TIME = "running", 123
        self.send(printId="p2", print=LINK.replace("https", "http"))
        self.assertEqual((bridge.CURRENT_PRINT_ID, bridge.PRINT_START_TIME), ("running", 123))

    def test_failed_print_cleans_up(self):
        body = gzip.compress(GCODE)
        self.serve(body, x_oss_hash_crc64ecma="1")
        self.send(printId="p1", print=LINK)
        self.nothing_started("The print was not started: the downloaded file is damaged")
        sent = [c[0][1] for c in self.client.publish.call_args_list if c[0][0].endswith("telemetry")]
        self.assertEqual(json.loads(sent[-1]), {"dProgress": 0})

    def test_stop_halfway_through_download(self):
        body = os.urandom(1024 * 1024)
        self.serve(body)
        real, written = bridge.write_limited, []

        def stop_halfway(chunks, *args):
            def watched():
                for i, chunk in enumerate(chunks):
                    if i == 2:
                        self.send(stop=1)
                    written.append(len(chunk))
                    yield chunk
            return real(watched(), *args)
        self.patch("write_limited", stop_halfway)
        self.send(printId="p1", print=LINK)
        self.nothing_started("Print cancelled before it started")
        self.assertLess(sum(written), len(body))

    def test_send_only(self):
        self.serve(GCODE)
        self.send(isOnlySend=1, parseGCode=LINK)
        self.assertIn(b'name="print"\r\n\r\nfalse', self.uploads[0])
        self.assertEqual(bridge.SEND_JOBS[bridge.safe_url(LINK)]["state"], 2)

    def test_send_only_refused(self):
        reply = self.send(isOnlySend=1, parseGCode=LINK.replace("https", "http"))
        self.assertEqual(reply["state"], 3)
        self.nothing_started("without an https link")
        self.send(isOnlySend=1, parseGCode="https://evil.example/a.gcode?k=TOPSECRET")
        self.nothing_started("The file was not saved to the printer")
        self.assertEqual(bridge.SEND_JOBS["https://evil.example/a.gcode"]["state"], 3)


if __name__ == "__main__":
    unittest.main()
