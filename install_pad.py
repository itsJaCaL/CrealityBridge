#!/usr/bin/env python3
"""Puts CrealityBridge on a ROOTED Creality pad that still runs Creality's own system (Sonic Pad, Nebula Pad), where
install.sh can't work: there is no systemd, apt or sudo there. Run it on your PC, on the same network:

    python install_pad.py 192.168.1.50             install, or update what is there
    python install_pad.py 192.168.1.50 --check     looks only, changes nothing
    python install_pad.py 192.168.1.50 --remove    takes it off again

Or run it on the pad itself, with the word here in place of the address:  python3 install_pad.py here

You need Python 3.8 or newer and ssh on the PC (Windows 11 has ssh). First switch root on, on the pad's screen:
Configure > Other settings > Root account. Your PC's own ssh asks for the password it shows.

The sign-in to Creality Cloud happens where you run this. Only the tokens go to the pad. No video: use a remote video relay for that.
A pad with Debian on it uses install.sh instead.

STATUS: tested on a PC only, not on a real pad yet.
"""
import argparse
import hashlib
import io
import json
import os
import random
import re
import shutil
import socket
import string
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.abspath(__file__))
SEND = ('creality_master_bridge.py', 'creality_login.py', 'bridge_pad.py')
PORTS = (7125, 7126, 7127, 7128)                # a Sonic Pad can run up to four printers
PYPI = 'https://files.pythonhosted.org/packages/'
# The last versions that also run on the older Python of these pads. Pure Python, so nothing is compiled.
# Only used when the checksum is the one written here.
PARTS = (
    ('70/8e/0e2d847013cb52cd35b38c009bb167a1a26b2ce6cd6965bf26b47bc0bf44/requests-2.31.0-py3-none-any.whl',
     '58cd2187c01e70e6e26505bca751777aa9f2ee0b7f4300988b709f44e013003f'),
    ('33/cf/8435d5a7159e2a9c83a95896ed596f68cf798005fe107cc655b5c5c14704/urllib3-1.26.20-py2.py3-none-any.whl',
     '0ed14ccfbf1c30a9072c7ca157e4319b70d65f623e91e7b32fadb2853431016e'),
    ('e5/3e/741d8c82801c347547f8a2a06aa57dbb1992be9e948df2ea0eda2c8b79e8/idna-3.7-py3-none-any.whl',
     '82fee1fc78add43492d3a1898bfa6d8a904cc97d8427f683ed8e798d07761aa0'),
    ('12/90/3c9ff0512038035f59d279fddeb79f5f1eccd8859f06d6163c58798b9487/certifi-2024.8.30-py3-none-any.whl',
     '922820b53db7a7257ffbda3f597266d435245903d80737e34f8a45ff3e3230d8'),
    ('28/76/e6222113b83e3622caa4bb41032d0b1bf785250607392e1b778aca0b8a7d/charset_normalizer-3.3.2-py3-none-any.whl',
     '3e4d1f6587322d2788836a99c69062fbb091331ec940e02d12d179c1d53e25fc'),
    ('c4/cb/00451c3cf31790287768bb12c6bec834f5d292eaf3022afc88e14b8afc94/paho_mqtt-2.1.0-py3-none-any.whl',
     '6db9ba9b34ed5bc6b6e3812718c7e06e2fd7444540df2455d2c51bd58808feee'),
    # paho needs this one on Python 3.7 only, which is what a Sonic Pad has
    ('ec/6b/63cc3df74987c36fe26157ee12e09e8f9db4de771e0f3404263117e75b95/typing_extensions-4.7.1-py3-none-any.whl',
     '440d5dd3af93b060174bf433bccd69b0babc3b15b1a8dca43789fd7f61514b36'),
)
MORE = ''                                       # only for the tests: more options for bridge_pad.py
MODELS = ('K2 Plus', 'K2 Pro', 'K2', 'Creality Hi', 'SPARKX i7', 'K1 Max', 'K1C', 'K1', 'Ender-3 V3 KE', 'Ender-3 V3', 'Ender-3 S1 Pro')
# What is on the pad. Its config comes along, so an update keeps the settings and the sign-in.
LOOK = r'''
S="${BRIDGE_SYSROOT:-}"
f() { echo "PADFACT $1=$2"; }
f user "$(id -u)"
if [ -d "$S/run/systemd/system" ]; then f service systemd
elif [ -f "$S/etc/rc.common" ]; then f service procd
elif [ -d "$S/etc/init.d" ]; then f service initd; fi
for d in /mnt/UDISK /usr/data; do if [ -d "$S$d" ]; then
    f home "$S$d"
    f free "$(df -k "$S$d" | awk 'NR>1 && $(NF-2) ~ /^[0-9]+$/ {print int($(NF-2)/1024)}' | tail -n 1)"
    [ -d "$S$d/CrealityBridge" ] && f there 1
    [ -f "$S$d/CrealityBridge/bridge/bridge_pad.py" ] && f ours 1
    if [ -f "$S$d/CrealityBridge/bridge/config.json" ]; then f config "$(tr -d '\r\n' < "$S$d/CrealityBridge/bridge/config.json")"; fi
    break
fi; done
f python "$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)"
f mac "$(python3 -c 'import uuid; print(uuid.UUID(int=uuid.getnode()).hex[-12:].upper())' 2>/dev/null)"
f end 1
'''


class Stop(Exception):
    pass


def say(msg=''):
    print(msg)
    sys.stdout.flush()


def ask(text, default=''):
    return input('%s%s ' % (text, ' [%s]' % default if default else '')).strip() or default


def yes(text):
    return ask(text + ' (y/n)').lower() in ('y', 'yes')


def quote(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def port_open(host, port):
    try:
        with socket.create_connection((host, port), 3):
            return True
    except OSError:
        return False


def moonraker(host, port, path):
    try:
        with urllib.request.urlopen('http://%s:%d%s' % (host, port, path), timeout=5) as f:
            return json.loads(f.read().decode('utf-8'))['result']
    except (OSError, ValueError, KeyError, TypeError):
        return None


def own_address():
    """This pad's address on the network, for "here": what ssh came in on, or else what it would go out with."""
    came = (os.environ.get('SSH_CONNECTION') or '').split()
    if len(came) == 4:
        return came[2].replace('::ffff:', '')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(('192.0.2.1', 9))         # sends nothing
            return s.getsockname()[0]
        except OSError:
            return '127.0.0.1'


class Remote:
    def __init__(self, host, user, port):
        self.host, self.user, self.port, self.old_keys, self.here = host, user, port, False, False

    def run(self, line, give=b''):
        test = os.environ.get('BRIDGE_SSH')             # only for the tests
        cmd = json.loads(test) if test else ['ssh', '-p', str(self.port), '-o', 'ConnectTimeout=10']
        if self.old_keys and not test:
            cmd += ['-o', 'HostKeyAlgorithms=+ssh-rsa']
        cmd += ['%s@%s' % (self.user, self.host), line]
        if self.here:
            cmd = ['sh', '-c', line]
        with tempfile.TemporaryFile() as f:
            f.write(give)
            f.seek(0)
            r = subprocess.run(cmd, stdin=f, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, bad = r.stdout.decode('utf-8', 'replace'), r.stderr.decode('utf-8', 'replace').strip()
        if r.returncode == 255 and 'no matching host key type' in bad and not self.old_keys:
            say('This pad only speaks an older kind of ssh key. Using that, for this pad only.')
            self.old_keys = True
            return self.run(line, give)
        if r.returncode == 255:
            if 'IDENTIFICATION HAS CHANGED' in bad:
                raise Stop('ssh says this is not the machine it knew at this address. Normal after a factory reset, or when a new pad '
                           'got an old address. If that is what happened, run:  ssh-keygen -R %s' % self.host)
            raise Stop('ssh did not get in: %s' % (bad.splitlines() or ['no reason given'])[-1])
        return r.returncode, out, bad


def look(remote):
    _, out, bad = remote.run('sh -s', LOOK.encode())
    facts = dict(m.groups() for m in re.finditer(r'^PADFACT (\w+)=(.*)$', out.replace('\r', ''), re.M))
    if 'end' not in facts:
        raise Stop('could not look at the pad: %s' % ((bad or out).strip()[-300:] or 'no answer'))
    return facts


def fits(facts):
    if facts.get('service') == 'systemd':
        raise Stop('this one has systemd (Debian?), so use install.sh on it, as its normal user. See the README.')
    if facts.get('service') not in ('procd', 'initd') or not facts.get('home'):
        raise Stop('this does not look like a Creality pad: no /mnt/UDISK or /usr/data, or no service system.')
    if facts.get('user') != '0':
        raise Stop('log in as root (--user root).')
    v = facts.get('python') or ''
    if not v or tuple(int(x) for x in v.split('.')) < (3, 7):
        raise Stop('the bridge needs Python 3.7 or newer on the pad, and this one has %s.' % (v or 'none'))


def pick_port(host, given):
    """Which printer on the pad. Several can run next to each other, each with its own Moonraker."""
    found = []
    for p in (given,) if given else PORTS:
        info = moonraker(host, p, '/server/info')
        if info is not None:
            found.append((p, (moonraker(host, p, '/printer/info') or {}).get('config_file') or '?'))
    if not found:
        raise Stop('Moonraker does not answer on %s (tried port %s). Is the printer added on the pad, and Klipper running?'
                   % (host, given or ', '.join(map(str, PORTS))))
    if len(found) == 1:
        say('Printer: %s (Moonraker port %d)' % (found[0][1], found[0][0]))
        return found[0][0]
    say('More than one printer on this pad:')
    for i, (p, f) in enumerate(found, 1):
        say('  [%d] port %d  %s' % (i, p, f))
    n = ask('Which one goes to Creality Cloud? Number:')
    if not n.isdigit() or not 1 <= int(n) <= len(found):
        raise Stop('nothing was changed.')
    return found[int(n) - 1][0]


def not_printing(host, port):
    got = moonraker(host, port, '/printer/objects/query?print_stats')
    try:
        state = got['status']['print_stats']['state']
    except (TypeError, KeyError):
        state = ''
    if state in ('printing', 'paused'):
        raise Stop('the printer is %s. Run this again when the print is done.' % state)
    if not state and not yes("I can't see if it is printing. Is it idle?"):
        raise Stop('nothing was changed.')


def parts():
    files = {}
    for url, sha in PARTS:
        name = url.rsplit('/', 1)[1]
        data = None
        for n in range(3):
            try:
                with urllib.request.urlopen(PYPI + url, timeout=60) as f:
                    data = f.read()
                break
            except OSError as e:
                if n == 2:
                    raise Stop('could not get %s (%s). Nothing was changed.' % (name, e))
                time.sleep(2)
        if hashlib.sha256(data).hexdigest() != sha:
            raise Stop('%s is not the file it should be, so it was not used. Nothing was changed.' % name)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            files.update(('site/' + i.filename, z.read(i)) for i in z.infolist() if not i.is_dir())
    return files


def try_out(files):
    """On the pad itself: do the packages work with its Python? Better to know that before the sign-in."""
    folder = tempfile.mkdtemp(prefix='bridge-')
    try:
        for name, data in files.items():
            path = os.path.join(folder, name)
            if not os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep):
                raise Stop('a package has a strange file name in it, so nothing was used.')
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as f:
                f.write(data)
        r = subprocess.run([sys.executable, '-c', 'import ssl, ctypes.util, requests, urllib3, certifi, paho.mqtt.client'], cwd=folder,
                           env=dict(os.environ, PYTHONPATH=os.path.join(folder, 'site')), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    finally:
        shutil.rmtree(folder, True)
    if r.returncode:
        raise Stop("this pad's Python can't run the bridge: %s. Nothing was changed."
                   % (r.stdout.decode('utf-8', 'replace').strip().splitlines() or ['?'])[-1])


def bundle(config, files):
    files = dict(files)
    for n in SEND:
        with open(os.path.join(REPO, 'bridge', n), 'rb') as f:
            files['bridge/' + n] = f.read().replace(b'\r\n', b'\n')
    files['bridge/config.json'] = json.dumps(config, indent=4).encode()
    if any(k.startswith('/') or '..' in k.split('/') for k in files):
        raise Stop('a package has a strange file name in it, so nothing was used.')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz', format=tarfile.GNU_FORMAT) as t:
        for k in sorted(files):
            info = tarfile.TarInfo(k)
            info.size, info.mtime, info.mode = len(files[k]), int(time.time()), 0o600 if k.endswith('config.json') else 0o644
            t.addfile(info, io.BytesIO(files[k]))
    return buf.getvalue()


def signed_in(config):
    token = str(config.get('tb_token') or '')
    return bool(token) and not token.startswith('CC_')


def settings(old, port):
    """Everything config.json needs. Your own settings in it stay."""
    c = dict(old)
    c['printer_name'] = ask('Name of the printer, as in the Creality Cloud app:', old.get('printer_name') or 'Klipper-Printer')
    say('Printer model for the cloud. It keeps the model from the FIRST time a device is registered.')
    say('  [0]  another name, exactly as Creality Cloud spells it')
    for i, m in enumerate(MODELS, 1):
        say('  [%d]%s %s' % (i, ' ' * (i < 10), m))
    n = ask('Number:', '' if not old.get('printer_model') else 'keep ' + old['printer_model'])
    if n == '0':
        c['printer_model'] = ask('Model:')
    elif n.isdigit() and int(n) <= len(MODELS):
        c['printer_model'] = MODELS[int(n) - 1]
    elif not (old.get('printer_model') and n.startswith('keep ')):
        raise Stop('that is not one of the numbers. Nothing was changed.')
    if not c.get('printer_model'):
        raise Stop('no model. Nothing was changed.')
    c['moonraker_url'] = 'http://127.0.0.1:%d' % port
    for k, v in (('broker', 'mqtt.crealitycloud.com'), ('video_enabled', False), ('led_on_gcode', ''), ('led_off_gcode', ''),
                 ('auto_clear_seconds', 8), ('auto_clear_errors', False)):
        c.setdefault(k, v)
    if not c.get('tb_token'):
        c['tb_token'] = 'CC_' + ''.join(random.SystemRandom().choice(string.ascii_letters + string.digits) for _ in range(20))
    return c


def sign_in(config, mac):
    """creality_login.py, here on the PC. The pad may have no certificates for it, and pasting a link is easier here."""
    folder = tempfile.mkdtemp(prefix='bridge-')
    path = os.path.join(folder, 'config.json')
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            json.dump(config, f)
        cmd = [sys.executable, os.path.join(REPO, 'bridge', 'creality_login.py'), '--config', path, '--no-restart-hint']
        subprocess.call(cmd + (['--mac', mac] if mac else []))
        with open(path) as f:
            return json.load(f)
    finally:
        shutil.rmtree(folder, True)


def go(a):
    if not re.match(r'^[A-Za-z0-9][A-Za-z0-9.:_-]*$', a.host):
        raise Stop('that is not an address.')
    here = a.host == 'here'
    if here:
        a.host = own_address()
        say('Working on this pad itself, %s.' % a.host)
    elif not shutil.which('ssh') and not os.environ.get('BRIDGE_SSH'):
        raise Stop('this PC has no ssh. Windows: Settings > System > Optional features > OpenSSH Client.')
    if not here and not port_open(a.host, a.ssh_port):
        raise Stop("ssh is closed on %s. Switch root on, on the pad's screen: Configure > Other settings > Root account "
                   '(or under Advanced options there). Then run this again.' % a.host)
    if not here:
        say('Log in as "%s" with the password from the pad\'s screen. ssh asks for it once for each step.' % a.user)
    remote = Remote(a.host, a.user, a.ssh_port)
    remote.here = here
    facts = look(remote)
    fits(facts)
    where = facts['home'] + '/CrealityBridge'
    if a.check or a.remove:
        if not facts.get('ours'):
            raise Stop('there is no bridge from this installer on the pad.')
        if a.remove and not yes('Take the bridge and its sign-in off the pad?'):
            raise Stop('nothing was changed.')
        code, out, bad = remote.run('cd / && python3 %s/bridge/bridge_pad.py %s --service %s' % (quote(where), 'check' if a.check else 'remove', facts['service']) + (' ' + MORE if MORE else ''))
        say(out.rstrip() or bad)
        return code
    if facts.get('there') and not facts.get('ours'):
        raise Stop('%s is on the pad already, but not from this installer. Move it away first.' % where)
    if facts.get('free', '').isdigit() and int(facts['free']) < 150:
        raise Stop('only %s MB is free on the pad. Delete old G-code files first.' % facts['free'])
    port = pick_port(a.host, a.port)
    not_printing(a.host, port)
    try:
        old = json.loads(facts.get('config') or '{}')
    except ValueError:
        raise Stop('the config.json on the pad is damaged. Fix it, or use --remove first.')
    say('Getting the Python packages...')
    files = parts()
    if here:
        try_out(files)
    config = settings(old, port)
    if not (signed_in(config) and yes('It is signed in to Creality Cloud already. Keep that?')):
        say()
        say('In the Creality Cloud app: Workbench > + > Raspberry Pi, if the printer is not in there yet.')
        config = sign_in(config, facts.get('mac'))
        if not signed_in(config):
            raise Stop('the sign-in did not finish. Nothing was changed on the pad.')
    data = bundle(config, files)
    say('Sending it to %s (%d KB) and starting it...' % (where, len(data) // 1024))
    code, out, bad = remote.run(
        'umask 077; d=%s; rm -rf "$d" && mkdir -p "$d" && cd "$d" && gzip -dc | tar xf - && cd / && '
        'python3 "$d/bridge/bridge_pad.py" install --port %d --service %s %s; r=$?; rm -rf "$d"; exit $r' % (quote(where + '.new'), port, facts['service'], MORE), data)
    say(out.rstrip())
    if code:
        raise Stop('that did not work. %s' % bad[-300:])
    say('Now look in the Creality Cloud app: the printer should be online within a minute.')
    say('A firmware update of the pad can remove the bridge. Run this again if so.')
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('host', help="the pad's address, on its network screen, or the word here when you run this on the pad itself")
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--remove', action='store_true')
    ap.add_argument('--port', type=int, default=0, help="the printer's Moonraker port, if it finds the wrong one")
    ap.add_argument('--user', default='root')
    ap.add_argument('--ssh-port', type=int, default=22)
    try:
        return go(ap.parse_args(argv))
    except Stop as e:
        say('STOPPED - %s' % e)
    except (KeyboardInterrupt, EOFError):
        say()
        say('STOPPED - you ended it.')
    return 1


if __name__ == '__main__':
    sys.exit(main())
