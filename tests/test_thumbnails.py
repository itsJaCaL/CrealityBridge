"""Print previews (thumbnails) for the Creality app. No internet or printer needed: Moonraker and the cloud are faked.

Run:  python tests/test_thumbnails.py
"""
import hashlib
import json
import os
import tempfile
import time
import types
import unittest
from unittest import mock

from test_cfs_mapping import load_bridge

bridge = load_bridge()

PNG_BIG = bridge.PNG_SIGNATURE + b"big picture" * 20
PNG_SMALL = bridge.PNG_SIGNATURE + b"small"
OSS = "https://cxy-thumbs.oss-us-east-1.aliyuncs.com"
KEY = "thumbs/2026/abc.png"
META = {"modified": 1700000000.5, "size": 1234, "thumbnails": [
    {"width": 32, "height": 32, "relative_path": ".thumbs/cube-32x32.png"},
    {"width": 300, "height": 300, "relative_path": ".thumbs/cube-300x300.png"},
    {"width": 400, "height": 400, "relative_path": ".thumbs/cube-400x400.qoi"},
]}


class Reply:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code, self._body, self.content = status, body, content

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


class FakeWeb:
    """Moonraker + Creality Cloud + the picture store, recording what was asked."""

    def __init__(self, meta=META, cloud=None, oss_status=204):
        self.meta, self.oss_status = meta, oss_status
        self.cloud = cloud if cloud is not None else {"code": 0, "msg": "ok", "result": {"id": "x", "uploadPolicy": {
            "Host": OSS, "Key": KEY, "OSSAccessKeyId": "AKID", "Policy": "POLICY", "Signature": "SIG",
            "Callback": "CB", "ExpireAt": 1}}}
        self.cloud_calls, self.oss_calls, self.gets = [], [], []

    def get(self, url, params=None, timeout=None):
        self.gets.append(url)
        if url.endswith("/server/files/metadata"):
            return Reply(200, {"result": self.meta}) if self.meta is not None else Reply(404, {})
        if url.endswith("cube-300x300.png"):
            return Reply(200, content=PNG_BIG)
        if url.endswith("cube-32x32.png"):
            return Reply(200, content=PNG_SMALL)
        return Reply(404, {})

    def post(self, url, data=None, headers=None, timeout=None, files=None):
        if url == bridge.THUMB_API:
            self.cloud_calls.append((json.loads(data), headers))
            return Reply(200, self.cloud)
        if url == OSS:
            self.oss_calls.append((data, files))
            return Reply(self.oss_status, None)
        raise AssertionError("unexpected site " + url)


class Thumbnails(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        patches = [
            mock.patch.object(bridge, "THUMB_CACHE_PATH", os.path.join(self.dir.name, "thumb_cache.json")),
            mock.patch.object(bridge, "THUMBS", {"files": {}, "urls": {}}),
            mock.patch.object(bridge, "THUMB_STATE", {"loaded": True, "queue": None, "queued": set(),
                                                      "failed": {}, "paused_until": 0, "said": set()}),
            mock.patch.object(bridge, "ACTIVE_JWT_TOKEN", "JWT-SECRET"),
            mock.patch.object(bridge, "CLOUD_PREVIEWS", True),
            # Run the queued work straight away instead of in the background thread.
            mock.patch.object(bridge, "queue_thumbnail", self.run_now),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)
        self.logs = []
        log_patch = mock.patch.object(bridge, "log", self.logs.append)
        log_patch.start()
        self.addCleanup(log_patch.stop)
        self.web = FakeWeb()

    def run_now(self, path):
        if not bridge.thumb_due(path):
            return
        with mock.patch.object(bridge.requests, "get", self.web.get), \
                mock.patch.object(bridge.requests, "post", self.web.post):
            try:
                bridge.make_thumbnail(path)
            except bridge.ThumbnailsPaused:
                bridge.THUMB_STATE["failed"][path] = time.time()
            except bridge.ThumbnailError as e:
                bridge.THUMB_STATE["failed"][path] = time.time()
                bridge.log(f"[-] Print preview for '{path}' not uploaded: {e}. The print is not affected.")

    def test_picks_largest_png(self):
        self.assertEqual(bridge.pick_thumbnail(META), ".thumbs/cube-300x300.png")
        self.assertIsNone(bridge.pick_thumbnail({"thumbnails": []}))
        self.assertIsNone(bridge.pick_thumbnail({}))
        self.assertIsNone(bridge.pick_thumbnail(None))

    def test_uploads_and_returns_link(self):
        # First look: unknown, so it is uploaded (here at once); the next look gives the link.
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        url = bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.assertEqual(url, OSS + "/" + KEY)
        body, headers = self.web.cloud_calls[0]
        self.assertEqual(body["thumbnailMd5"], hashlib.md5(PNG_BIG).hexdigest())
        self.assertEqual(body["fileName"], "cube.gcode")
        self.assertEqual(body["type"], 1)
        self.assertEqual(len(body["localPrintId"]), 24)
        bridge.cloud_thumbnail("cube2.gcode", 5.0, 5)  # another file with the same picture: no new request
        self.web.meta = dict(META, thumbnails=[{"width": 9, "height": 9, "relative_path": ".thumbs/cube-32x32.png"}])
        bridge.cloud_thumbnail("cube3.gcode", 6.0, 6)
        self.assertNotEqual(self.web.cloud_calls[1][0]["localPrintId"], body["localPrintId"])  # never reused
        self.assertEqual(body["printer"], {"internalName": bridge.PRINTER_MODEL, "name": bridge.PRINTER_MODEL, "type": 1})
        self.assertEqual(headers["__CXY_JWTOKEN_"], "JWT-SECRET")
        fields, files = self.web.oss_calls[0]
        self.assertEqual(fields, {"key": KEY, "OSSAccessKeyId": "AKID", "policy": "POLICY",
                                  "Signature": "SIG", "callback": "CB"})
        self.assertEqual(files["file"], ("preview.png", PNG_BIG, "image/png"))
        with open(bridge.THUMB_CACHE_PATH) as f:
            self.assertIn(OSS + "/" + KEY, f.read())

    def test_picture_in_subfolder_is_read_from_that_folder(self):
        bridge.cloud_thumbnail("parts/cube.gcode", META["modified"], META["size"])
        self.assertTrue(any(u.endswith("/server/files/gcodes/parts/.thumbs/cube-300x300.png") for u in self.web.gets))

    def test_same_picture_is_uploaded_once(self):
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        bridge.cloud_thumbnail("copy of cube.gcode", META["modified"], META["size"])
        self.assertEqual(bridge.cloud_thumbnail("copy of cube.gcode", META["modified"], META["size"]), OSS + "/" + KEY)
        self.assertEqual(len(self.web.cloud_calls), 1)
        self.assertEqual(len(self.web.oss_calls), 1)

    def test_changed_file_is_checked_again(self):
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.web.meta = dict(META, modified=1800000000.0, thumbnails=[
            {"width": 32, "height": 32, "relative_path": ".thumbs/cube-32x32.png"}])
        self.assertEqual(bridge.cloud_thumbnail("cube.gcode", 1800000000.0, META["size"]), "")
        self.assertEqual(len(self.web.cloud_calls), 2)
        self.assertEqual(self.web.cloud_calls[1][0]["thumbnailMd5"], hashlib.md5(PNG_SMALL).hexdigest())

    def test_cache_survives_restart(self):
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        bridge.THUMBS.update(files={}, urls={})
        bridge.THUMB_STATE["loaded"] = False
        bridge.load_thumb_cache()
        self.assertEqual(bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"]), OSS + "/" + KEY)
        self.assertEqual(len(self.web.cloud_calls), 1)

    def test_file_without_picture(self):
        self.web.meta = {"modified": 1.0, "size": 5, "thumbnails": []}
        for _ in range(3):
            self.assertEqual(bridge.cloud_thumbnail("plain.gcode", 1.0, 5), "")
        self.assertEqual(self.web.cloud_calls, [])
        self.assertEqual(sum("no picture" in m for m in self.logs), 1)

    def test_refused_key_pauses_and_explains_once(self):
        self.web.cloud = {"code": 4, "msg": "Invalid Token"}
        self.assertEqual(bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"]), "")
        bridge.THUMB_STATE["failed"].clear()
        bridge.cloud_thumbnail("other.gcode", META["modified"], META["size"])
        self.assertEqual(len(self.web.cloud_calls), 1)  # paused after the first refusal
        self.assertEqual(sum("creality_login.py" in m for m in self.logs), 1)
        self.assertNotIn("JWT-SECRET", "\n".join(self.logs))

    def test_failed_upload_waits_before_retrying(self):
        self.web.oss_status = 403
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.assertEqual(len(self.web.oss_calls), 1)
        self.assertTrue(any("not uploaded" in m and "HTTP 403" in m for m in self.logs))
        bridge.THUMB_STATE["failed"]["cube.gcode"] -= bridge.THUMB_RETRY_SECONDS + 1
        self.web.oss_status = 200
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.assertEqual(bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"]), OSS + "/" + KEY)

    def test_strange_upload_site_is_refused(self):
        for host in ("http://cxy.oss.aliyuncs.com", "https://evil.example.com", "https://user@x.aliyuncs.com",
                     "https://x.aliyuncs.com/path", "https://x.aliyuncs.com?q=1", "https://x.aliyuncs.com:8443"):
            self.assertFalse(bridge.oss_host_ok(host), host)
        self.assertTrue(bridge.oss_host_ok(OSS))
        self.assertTrue(bridge.oss_host_ok(OSS + "/"))
        self.web.cloud["result"]["uploadPolicy"]["Host"] = "https://evil.example.com"
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.assertEqual(self.web.oss_calls, [])
        self.assertTrue(any("unexpected upload site" in m for m in self.logs))

    def test_bad_key_is_refused(self):
        for key in ("", "/abs.png", "../x.png", "a/../../x.png", "x.png?y"):
            self.web.cloud["result"]["uploadPolicy"]["Key"] = key
            bridge.THUMB_STATE["failed"].clear()
            bridge.cloud_thumbnail("k.gcode", 9.0, 9)
        self.assertEqual(self.web.oss_calls, [])

    def test_not_a_png_or_too_big(self):
        with mock.patch.object(bridge, "PNG_SIGNATURE", b"NOTPNG"):
            bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        with mock.patch.object(bridge, "THUMB_MAX_BYTES", 10):
            bridge.THUMB_STATE["failed"].clear()
            bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.assertEqual(self.web.cloud_calls, [])
        self.assertTrue(any("not a PNG" in m for m in self.logs))
        self.assertTrue(any("too big" in m for m in self.logs))

    def test_moonraker_down_never_raises(self):
        def broken(*a, **k):
            raise bridge.requests.exceptions.ConnectionError("refused")
        with mock.patch.object(bridge.requests, "get", broken):
            # The real worker catches everything; here make_thumbnail's error must be an ordinary exception.
            with self.assertRaises(bridge.requests.exceptions.RequestException):
                bridge.make_thumbnail("cube.gcode")

    def test_print_status_link_and_recheck_on_new_print(self):
        bridge.cloud_thumbnail("cube.gcode", META["modified"], META["size"])
        self.assertEqual(bridge.print_thumbnail("/gcodes/cube.gcode"), OSS + "/" + KEY)
        gets = len(self.web.gets)
        bridge.print_thumbnail("cube.gcode")  # same print: no new look
        self.assertEqual(len(self.web.gets), gets)
        self.assertEqual(len(self.web.cloud_calls), 1)  # rechecked once at print start, matched by MD5
        self.assertEqual(bridge.print_thumbnail(""), "")

    def test_file_list_carries_link(self):
        files = [{"path": "cube.gcode", "modified": META["modified"], "size": META["size"]}]
        with mock.patch.object(bridge, "get_clean_moonraker_files", return_value=files):
            bridge.get_web_file_array(1)
            row = bridge.get_web_file_array(1)[0]
        self.assertEqual(row["cxy_thumbnail"], OSS + "/" + KEY)
        self.assertEqual(row["thumbnail"], "/mnt/UDISK/creality/local_gcode/original/cube.gcode.png")
        self.assertEqual(row["preview"], row["thumbnail"])

    def test_file_list_without_picture(self):
        self.web.meta = {"modified": 1.0, "size": 5, "thumbnails": []}
        files = [{"path": "sub/plain.gcode", "modified": 1.0, "size": 5}]
        with mock.patch.object(bridge, "get_clean_moonraker_files", return_value=files):
            bridge.get_web_file_array(1)
            row = bridge.get_web_file_array(1)[0]
        self.assertEqual((row["thumbnail"], row["preview"]), ("", ""))
        self.assertNotIn("cxy_thumbnail", row)
        self.assertEqual(row["path"], "/local/sub/plain.gcode")


class SwitchedOff(unittest.TestCase):
    def test_on_by_default(self):
        self.assertTrue(bridge.CLOUD_PREVIEWS)  # empty config.json

    @mock.patch.object(bridge, "CLOUD_PREVIEWS", False)
    @mock.patch.object(bridge, "THUMB_PORT", 0)
    def test_switched_off_sends_and_uploads_nothing(self):
        files = [{"path": "cube.gcode", "modified": 1.0, "size": 5}]

        def no_web(*a, **k):
            raise AssertionError("no web request expected")
        with mock.patch.object(bridge, "get_clean_moonraker_files", return_value=files), \
                mock.patch.object(bridge.requests, "get", no_web), mock.patch.object(bridge.requests, "post", no_web), \
                mock.patch.object(bridge, "queue_thumbnail", no_web):
            row = bridge.get_web_file_array(1)[0]
            self.assertEqual(bridge.print_thumbnail("cube.gcode"), "")
        self.assertEqual((row["thumbnail"], row["preview"]), ("", ""))
        self.assertNotIn("cxy_thumbnail", row)


class PicturesWithoutCloud(Thumbnails):
    """cloud_previews off but the picture server on: pictures are still checked, nothing is uploaded."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(bridge, "CLOUD_PREVIEWS", False)
        p.start()
        self.addCleanup(p.stop)

    def test_rows_point_at_the_printer_only(self):
        files = [{"path": "cube.gcode", "modified": META["modified"], "size": META["size"]}]
        with mock.patch.object(bridge, "get_clean_moonraker_files", return_value=files):
            bridge.get_web_file_array(1)
            row = bridge.get_web_file_array(1)[0]
        self.assertEqual(row["thumbnail"], "/mnt/UDISK/creality/local_gcode/original/cube.gcode.png")
        self.assertNotIn("cxy_thumbnail", row)
        self.assertEqual(self.web.cloud_calls, [])
        self.assertEqual(self.web.oss_calls, [])

    # The inherited cloud tests don't apply here.
    test_uploads_and_returns_link = test_same_picture_is_uploaded_once = test_changed_file_is_checked_again = None
    test_cache_survives_restart = test_refused_key_pauses_and_explains_once = None
    test_failed_upload_waits_before_retrying = test_strange_upload_site_is_refused = None
    test_bad_key_is_refused = test_print_status_link_and_recheck_on_new_print = test_file_list_carries_link = None


FILES = [{"path": p, "modified": 1.0, "size": 5} for p in
         ("cube.gcode", "parts/arm v2.gcode", "BinGlow_Lid.gcode", "a.gcode", "b.gcode", "c.gcode", "d.gcode")]
STOCK = "/mnt/UDISK/creality/local_gcode/original/"


class PictureRequests(unittest.TestCase):
    """Which file a picture request from the app means. Anything not naming a listed G-code file is refused."""

    def ask(self, url, printing=""):
        with mock.patch.object(bridge, "get_clean_moonraker_files", return_value=FILES), \
                mock.patch.object(bridge, "current_print_file", return_value=printing):
            return bridge.picture_request_to_file(url)

    def test_names_the_bridge_advertises(self):
        self.assertEqual(self.ask("/downloads/thumbnail/" + STOCK + "cube.gcode.png"), "cube.gcode")
        # What the new workbench really sends: the name in one encoded piece.
        self.assertEqual(self.ask("/downloads/thumbnail/%2Fmnt%2FUDISK%2Fcreality%2Flocal_gcode%2Foriginal%2F"
                                  "parts%2Farm%20v2.gcode.png"), "parts/arm v2.gcode")
        self.assertEqual(self.ask("/downloads/humbnail/" + STOCK + "cube.gcode.png"), "cube.gcode")
        self.assertEqual(self.ask("/downloads/thumbnail/humbnail/" + STOCK + "cube.gcode.png"), "cube.gcode")
        self.assertEqual(self.ask("/humbnail/" + STOCK + "cube.gcode.png"), "cube.gcode")
        self.assertEqual(self.ask("/downloads/thumbnail/" + STOCK + "cube.gcode.png?x=1"), "cube.gcode")

    def test_older_names_without_gcode_ending(self):
        self.assertEqual(self.ask("/downloads/thumbnail/" + STOCK + "BinGlow_Lid.png"), "BinGlow_Lid.gcode")
        self.assertEqual(self.ask("/downloads/thumbnail/" + STOCK + "arm%20v2.png"), "parts/arm v2.gcode")

    def test_current_print(self):
        self.assertEqual(self.ask("/downloads/original/current_print_image.png", printing="cube.gcode"), "cube.gcode")
        self.assertIsNone(self.ask("/downloads/original/current_print_image.png", printing=""))

    def test_refused(self):
        for url in ("/downloads/thumbnail/" + STOCK + "../../../etc/passwd.png",
                    "/downloads/thumbnail/" + STOCK + "..%2F..%2Fprinter.cfg.png",
                    "/downloads/thumbnail/%2Fmnt%2FUDISK%2Fcreality%2Flocal_gcode%2Foriginal%2F..%2Fcube.gcode.png",
                    "/downloads/thumbnail/" + STOCK + "parts/../cube.gcode.png",
                    "/downloads/thumbnail/" + STOCK + "parts\\..\\cube.gcode.png",
                    "/downloads/thumbnail/" + STOCK + "cube.gcode%00.png",
                    "/downloads/thumbnail/" + STOCK + "notlisted.gcode.png",
                    "/downloads/thumbnail/" + STOCK + "cube.gcode",
                    "/downloads/thumbnail/" + STOCK + ".png",
                    "/downloads/thumbnail//etc/passwd.png",
                    "/downloads/thumbnail/cube.gcode.png",
                    "/downloads/video/cube.gcode.png",
                    "/server/files/gcodes/cube.gcode",
                    "/index.html", "/"):
            self.assertIsNone(self.ask(url), url)


class PictureServer(unittest.TestCase):
    """The real HTTP server on 127.0.0.1 (no internet): pictures, CORS, preflight and 404s."""

    @classmethod
    def setUpClass(cls):
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.patches = [mock.patch.object(bridge, "THUMB_PORT", port),
                       mock.patch.object(bridge, "get_clean_moonraker_files", return_value=FILES),
                       mock.patch.object(bridge, "read_picture",
                                         side_effect=lambda name: ({}, PNG_BIG if name == "cube.gcode" else None)),
                       mock.patch.object(bridge, "log", lambda m: None)]
        for p in cls.patches:
            p.start()
        cls.server = bridge.start_thumbnail_server()
        cls.port = port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        for p in cls.patches:
            p.stop()

    def call(self, method, path, headers=None):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            conn.close()

    def assert_cors(self, headers):
        self.assertEqual(headers["access-control-allow-origin"], "*")
        self.assertEqual(headers["access-control-allow-private-network"], "true")

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_picture(self):
        status, headers, body = self.call("GET", "/downloads/thumbnail/%2Fmnt%2FUDISK%2Fcreality%2Flocal_gcode"
                                                 "%2Foriginal%2Fcube.gcode.png")
        self.assertEqual((status, headers["content-type"], body), (200, "image/png", PNG_BIG))
        self.assert_cors(headers)
        status, headers, body = self.call("HEAD", "/downloads/humbnail/" + STOCK + "cube.gcode.png")
        self.assertEqual((status, headers["content-length"], body), (200, str(len(PNG_BIG)), b""))

    def test_preflight(self):
        status, headers, body = self.call("OPTIONS", "/downloads/thumbnail/" + STOCK + "cube.gcode.png", {
            "Origin": "https://www.crealitycloud.com", "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Private-Network": "true"})
        self.assertEqual((status, body), (204, b""))
        self.assert_cors(headers)
        self.assertIn("GET", headers["access-control-allow-methods"])

    def test_not_found(self):
        for path in ("/downloads/thumbnail/" + STOCK + "a.gcode.png",  # listed, but no picture inside
                     "/downloads/thumbnail/" + STOCK + "..%2F..%2F..%2Fetc%2Fpasswd.png",
                     "/downloads/thumbnail/" + STOCK + "missing.gcode.png", "/", "/index.html"):
            status, headers, body = self.call("GET", path)
            self.assertEqual(status, 404, path)
            self.assert_cors(headers)
            self.assertNotEqual(headers["content-type"], "image/png")

    def test_read_only(self):
        for method in ("POST", "PUT", "DELETE"):
            self.assertEqual(self.call(method, "/downloads/thumbnail/" + STOCK + "cube.gcode.png")[0], 501, method)

    def test_busy_port_is_explained_not_fatal(self):
        logs = []
        with mock.patch.object(bridge, "log", logs.append):
            self.assertIsNone(bridge.start_thumbnail_server())  # same port, already taken by setUpClass
        self.assertTrue(logs and "thumbnail_port" in logs[0])


class AppFileList(unittest.TestCase):
    """reqGcodeFile also gets retGcodeFileInfo2 rows with pictures, next to the old text answer."""

    def setUp(self):
        known = {"files": {f["path"]: {"modified": 1.0, "size": 5, "md5": "m" if f["path"] != "a.gcode" else ""}
                           for f in FILES}, "urls": {"m": OSS + "/" + KEY}}
        for p in (mock.patch.object(bridge, "THUMBS", known),
                  mock.patch.object(bridge, "THUMB_STATE", {"loaded": True, "queue": None, "queued": set(),
                                                            "failed": {}, "paused_until": 0, "said": set()}),
                  mock.patch.object(bridge, "CLOUD_PREVIEWS", True), mock.patch.object(bridge, "THUMB_PORT", 7128),
                  mock.patch.object(bridge, "get_clean_moonraker_files", return_value=FILES)):
            p.start()
            self.addCleanup(p.stop)

    def test_rows(self):
        rows = bridge.get_app_file_rows(0)
        self.assertEqual([r["name"] for r in rows], ["cube.gcode", "parts/arm v2.gcode", "BinGlow_Lid.gcode",
                                                     "a.gcode", "b.gcode"])
        self.assertEqual(rows[1], {"name": "parts/arm v2.gcode", "path": "/local/parts/arm v2.gcode", "file_size": 5,
                                   "file_create_time": 1, "create_time": 1, "custom_types": 1,
                                   "thumbnail": "humbnail/" + STOCK + "parts/arm v2.gcode.png",
                                   "preview": STOCK + "parts/arm v2.gcode.png", "cxy_thumbnail": OSS + "/" + KEY})
        self.assertEqual((rows[3]["thumbnail"], rows[3]["preview"]), ("", ""))  # a.gcode has no picture
        self.assertNotIn("cxy_thumbnail", rows[3])
        self.assertEqual([r["name"] for r in bridge.get_app_file_rows(1)], ["c.gcode", "d.gcode"])
        self.assertEqual(bridge.get_app_file_rows(5), [])
        self.assertTrue(bridge.get_app_file_rows(0, 1)[0]["path"].startswith("/usb/"))

    def test_rpc_reply(self):
        sent = []
        client = types.SimpleNamespace(publish=lambda topic, data: sent.append((topic, json.loads(data))))
        msg = types.SimpleNamespace(topic="v1/devices/me/rpc/request/42",
                                    payload=json.dumps({"method": "get", "params": {"reqGcodeFile": 1}}).encode())
        with mock.patch.object(bridge, "log", lambda m: None):
            bridge.on_message(client, None, msg)
        attrs = [d for t, d in sent if t == "v1/devices/me/attributes"][0]
        reply = [d for t, d in sent if t == "v1/devices/me/rpc/response/42"][0]
        self.assertEqual([r["name"] for r in attrs["retGcodeFileInfo2"]], ["c.gcode", "d.gcode"])
        self.assertIn("/local:c.gcode:5:1;", attrs["retGcodeFileInfo"]["fileinfo"])
        self.assertEqual(reply["retGcodeFileInfo2"], attrs["retGcodeFileInfo2"])
        self.assertEqual(reply["result"], reply["retGcodeFileInfo"])


class WorkerThread(unittest.TestCase):
    """The real background thread: a crash inside never escapes, and the file is tried again later."""

    def test_worker_survives_errors(self):
        state = {"loaded": True, "queue": None, "queued": set(), "failed": {}, "paused_until": 0, "said": set()}
        logs = []
        with mock.patch.object(bridge, "THUMB_STATE", state), mock.patch.object(bridge, "log", logs.append), \
                mock.patch.object(bridge, "make_thumbnail", side_effect=RuntimeError("boom /x?Signature=SECRET")):
            bridge.queue_thumbnail("cube.gcode")
            for _ in range(100):
                if "cube.gcode" in state["failed"] and not state["queued"]:
                    break
                time.sleep(0.02)
        self.assertIn("cube.gcode", state["failed"])
        self.assertTrue(logs and "not affected" in logs[0])
        self.assertNotIn("SECRET", logs[0])


if __name__ == "__main__":
    unittest.main()
