"""install_pad.py against a made-up pad, with the real bridge and the real packages. "ssh" runs the same commands here.
Nothing is sent to Creality: the sign-in is faked and the broker is this computer. The packages come from PyPI.

Run (Linux or WSL):  python3 tests/test_pad_install.py
"""
import ast
import builtins
import http.server
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout

if os.name == "nt":
    print("The pad installer test needs Linux or WSL, so it did not run.")
    sys.exit(0)
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import install_pad as ip


class Moon(http.server.BaseHTTPRequestHandler):
    state = "standby"

    def log_message(self, *a):
        pass

    def do_GET(self):
        r = {"status": {"print_stats": {"state": Moon.state}}} if "query" in self.path else {"config_file": "/mnt/UDISK/printer_config/printer.cfg"}
        body = json.dumps({"result": r}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.do_GET()


def serve():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moon)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_port


FILES = ip.parts()
real_bundle = ip.bundle


class Pad(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.sys = self.t + "/sys"
        os.makedirs(self.sys + "/mnt/UDISK/printer_config")
        os.makedirs(self.sys + "/etc/init.d")
        wrap = self.t + "/ssh.sh"
        with open(wrap, "w") as f:
            f.write('for line; do :; done\nexec sh -c "$line"\n')
        os.environ.update(BRIDGE_SYSROOT=self.sys, BRIDGE_SSH=json.dumps(["sh", wrap]))
        self.door = socket.create_server(("127.0.0.1", 0))
        self.port = serve()
        self.top = self.sys + "/mnt/UDISK/CrealityBridge"
        self.svc = self.sys + "/etc/init.d/S99creality_bridge"
        ip.MORE = "--wait 5 --settle 0.5 --pidfile %s/pid" % self.t
        ip.PORTS = (self.port,)
        ip.parts = lambda: FILES
        ip.bundle = real_bundle
        ip.sign_in = lambda c, mac: dict(c, tb_token="test-token", broker="127.0.0.1", mqtt_port=9, thumbnail_port=0)
        Moon.state = "standby"

    def tearDown(self):
        try:
            with open(self.t + "/pid") as f:
                os.kill(int(f.read()), signal.SIGTERM)
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
        self.door.close()
        shutil.rmtree(self.t, True)

    def go(self, *args, answers=(), host="127.0.0.1"):
        left, buf, real = list(answers), io.StringIO(), builtins.input

        def reply(q=""):
            print(q)
            if not left:
                raise EOFError
            return left.pop(0)
        builtins.input = reply
        try:
            with redirect_stdout(buf):
                code = ip.main([host, "--ssh-port", str(self.door.getsockname()[1])] + list(args))
        finally:
            builtins.input = real
        self.assertEqual(left, [], buf.getvalue())
        return code, buf.getvalue()

    def config(self):
        with open(self.top + "/bridge/config.json") as f:
            return json.load(f)

    def running(self):
        return subprocess.run(["pgrep", "-f", self.top + "/bridge/creality_master_bridge.py"], stdout=subprocess.DEVNULL).returncode == 0

    def test_whole_way(self):
        code, out = self.go(answers=["My Printer", "11"])
        self.assertEqual(code, 0, out)
        self.assertIn("Initializing Creality Klipper Bridge (My Printer as Ender-3 S1 Pro)", out)
        self.assertNotIn("test-token", out)
        self.assertTrue(self.running())
        self.assertTrue(os.path.exists(self.svc))
        self.assertEqual(os.stat(self.top + "/bridge/config.json").st_mode & 0o777, 0o600)
        self.assertEqual(self.config()["moonraker_url"], "http://127.0.0.1:%d" % self.port)
        self.assertFalse(os.path.exists(self.top + ".new") or os.path.exists(self.top + ".old"))
        code, out = self.go("--check")
        self.assertEqual(code, 0)
        for word in ("running:    yes", "signed in:  yes", "answers on port"):
            self.assertIn(word, out)
        # your own settings and the sign-in stay after an update
        c = dict(self.config(), led_on_gcode="LED ON")
        with open(self.top + "/bridge/config.json", "w") as f:
            json.dump(c, f)
        code, out = self.go(answers=["", "", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual((self.config()["led_on_gcode"], self.config()["tb_token"], self.config()["printer_model"]), ("LED ON", "test-token", "Ender-3 S1 Pro"))
        # a version that does not run: the one that was there comes back
        ip.bundle = lambda c, f: real_bundle(c, dict(f, **{"site/requests/__init__.py": f["site/requests/__init__.py"] + b"\nimport sys\nif 'creality_master' in sys.argv[0]: sys.exit(3)\n"}))
        code, out = self.go(answers=["", "", "y"])
        self.assertEqual(code, 1)
        self.assertIn("The one you had is back", out)
        time.sleep(2)
        self.assertTrue(self.running())
        code, out = self.go("--remove", answers=["y"])
        self.assertEqual(code, 0, out)
        self.assertFalse(self.running() or os.path.exists(self.top) or os.path.exists(self.svc))

    def test_nothing_changes(self):
        def same(word, *args, **kw):
            code, out = self.go(*args, **kw)
            self.assertEqual(code, 1, out)
            self.assertIn(word, out)
            self.assertFalse(os.path.exists(self.top) or os.path.exists(self.svc) or os.path.exists(self.top + ".new"))
        Moon.state = "printing"
        same("is printing")
        Moon.state = "standby"
        same("no bridge from this installer", "--check")
        same("not one of the numbers", answers=["x", "99"])
        real, ip.sign_in = ip.sign_in, lambda c, mac: c
        same("sign-in did not finish", answers=["x", "11"])
        ip.sign_in = real
        ip.bundle = lambda c, f: real_bundle(c, {k: v for k, v in f.items() if not k.startswith("site/paho")})
        if subprocess.run([sys.executable, "-c", "import paho.mqtt.client"], stderr=subprocess.DEVNULL).returncode:
            same("can't run the bridge", answers=["x", "11"])
        ip.PORTS = (1,)
        same("Moonraker does not answer")
        os.makedirs(self.sys + "/run/systemd/system")
        same("install.sh")

    def test_two_printers(self):
        ip.PORTS = (self.port, serve())
        code, out = self.go(answers=["2", "x", "11"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.config()["moonraker_url"], "http://127.0.0.1:%d" % ip.PORTS[1])

    def test_on_the_pad_itself(self):
        os.environ.update(BRIDGE_SSH=json.dumps(["false"]), SSH_CONNECTION="10.0.0.9 5000 127.0.0.1 22")
        try:
            code, out = self.go(answers=["x", "11"], host="here")
        finally:
            del os.environ["SSH_CONNECTION"]
        self.assertEqual(code, 0, out)
        self.assertIn("this pad itself, 127.0.0.1", out)
        self.assertTrue(self.running())

    def test_packages_are_tried_before_the_sign_in(self):
        broken = {k: v for k, v in FILES.items() if not k.startswith("site/idna")}
        broken["site/idna/__init__.py"] = b"import not_there_at_all"
        ip.parts = lambda: broken
        os.environ["SSH_CONNECTION"] = "10.0.0.9 5000 127.0.0.1 22"
        try:
            code, out = self.go(host="here")        # no answers: it must stop before the first question
        finally:
            del os.environ["SSH_CONNECTION"]
        self.assertEqual(code, 1, out)
        self.assertIn("not_there_at_all", out)
        self.assertFalse(os.path.exists(self.top))

    def test_python_37_has_everything(self):
        self.assertIn("site/typing_extensions.py", FILES)
        for name, data in FILES.items():
            if name.endswith(".py"):
                ast.parse(data, name, feature_version=(3, 7))

    def test_other_bridge_is_left_alone(self):
        os.makedirs(self.top)
        code, out = self.go()
        self.assertEqual(code, 1)
        self.assertIn("not from this installer", out)

    def test_procd_script(self):
        """There is no rc.common here, so a small one starts what the script asks for."""
        sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bridge"))
        import bridge_pad
        with open(self.t + "/svc", "w") as f:
            f.write(bridge_pad.PROCD % {"run": "echo started it"})
        with open(self.t + "/rc", "w") as f:
            f.write('procd_open_instance() { :; }\nprocd_close_instance() { :; }\n'
                    'procd_set_param() { if [ "$1" = command ]; then shift; "$@"; fi; }\n. "$1"\nstart_service\n')
        for sh in (["sh"], ["busybox", "ash"]):
            if shutil.which(sh[0]):
                self.assertEqual(subprocess.check_output(sh + [self.t + "/rc", self.t + "/svc"]).strip(), b"started it")
        open(self.sys + "/etc/rc.common", "w").close()
        self.assertEqual(ip.look(ip.Remote("h", "root", 22))["service"], "procd")


if __name__ == "__main__":
    unittest.main()
