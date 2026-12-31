"""The sign-in helper, with a made-up Creality Cloud: nothing goes over the network.

    python tests/test_login.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bridge"))
import creality_login as cl

FIRST = [{"oldId": "11111", "deviceId": "aa-1", "aliasName": "Printer A", "model": "F005"},
         {"oldId": "22222", "deviceId": "aa-2", "aliasName": "Printer B", "model": "F005"}]
KEY = "eyJhbGciOi.eyJleHAiOjF9.c2ln"


class Login(unittest.TestCase):
    def go(self, first, second, answers, name="Sidewinder", key=""):
        """What importDevice got as key, the exit code and what was printed."""
        got, answers = [], list(answers)

        def api(base, path, payload, uid, token, duid):
            if path.endswith("getToken"):
                return {"keyFileToken": "eyJ%s.b.c" % payload["id"]}
            return {"list": first if path.endswith("getAvailableDevices") else second}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.json")
            with open(path, "w") as f:
                json.dump({"printer_name": name, "printer_model": "Ender-3 S1 Pro"}, f)
            out = io.StringIO()
            with mock.patch.object(cl, "_api", api), mock.patch.object(cl, "browser_login", lambda c, d: ("1", "t")), \
                    mock.patch.object(cl, "import_device", lambda jwt, mac, model: got.append(jwt) or "tb"), \
                    mock.patch.object(cl.getpass, "getpass", lambda p="": key.pop(0) if isinstance(key, list) else key), \
                    mock.patch("builtins.input", lambda p="": answers.pop(0)), contextlib.redirect_stdout(out), \
                    mock.patch.object(sys, "argv", ["x", "--config", path, "--mac", "AABBCCDDEEFF"]):
                code = cl.main()
            with open(path) as f:
                saved = json.load(f).get("tb_token")
        self.assertEqual(answers, [])
        self.assertEqual(saved, "tb" if got else None)
        return got, code, out.getvalue()

    SIGN = ["1", "http://localhost:18765/login?code=x"]

    def test_only_in_the_second_list(self):
        new = {"deviceId": "33333", "name": "sidewinder"}
        got, code, _ = self.go(FIRST, FIRST + [new], self.SIGN)
        self.assertEqual((got, code), (["eyJ33333.b.c"], 0))

    def test_the_same_printer_is_listed_once(self):
        got, _, out = self.go(FIRST, FIRST, self.SIGN + ["2"])
        self.assertEqual(got, ["eyJ22222.b.c"])
        self.assertEqual(out.count("Printer A"), 1)

    def test_not_in_the_list(self):
        got, code, out = self.go(FIRST, [], self.SIGN + ["0"], key=["half a key", " " + KEY + "\n"])
        self.assertEqual((got, code), ([KEY], 0))
        self.assertNotIn(KEY, out)
        self.assertEqual(self.go(FIRST, [], self.SIGN + ["0"])[:2], ([], 2))

    def test_one_other_printer_is_not_taken_by_itself(self):
        self.assertEqual(self.go(FIRST[:1], [], self.SIGN + ["0"], key=KEY)[0], [KEY])
        self.assertEqual(self.go(FIRST[:1], [], self.SIGN, name="")[0], ["eyJ11111.b.c"])

    def test_no_printers_and_no_sign_in(self):
        self.assertEqual(self.go([], [], self.SIGN, key=KEY)[0], [KEY])
        self.assertEqual(self.go([], [], ["3"], key=KEY)[0], [KEY])
        self.assertEqual(self.go([], [], ["3"])[:2], ([], 2))


if __name__ == "__main__":
    unittest.main()
