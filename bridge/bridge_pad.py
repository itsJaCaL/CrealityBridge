#!/usr/bin/env python3
"""The bridge as a service on a rooted Creality pad or printer without systemd. install_pad.py (on your PC) sends this over
and runs it. Nothing is compiled or downloaded on the pad.

    python3 bridge_pad.py install --port 7125 --service procd     from a folder called CrealityBridge.new
    python3 bridge_pad.py check   --service procd                 changes nothing
    python3 bridge_pad.py remove  --service procd                 also deletes the sign-in
    python3 bridge_pad.py run                                     what the service does

STATUS: tested on a PC only, not on a real pad yet.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))       # .../CrealityBridge/bridge
TOP = os.path.dirname(HERE)
SYS = os.environ.get('BRIDGE_SYSROOT', '')              # only for the tests: a folder that plays the pad's /
KEEP = ('config.json', 'state_cache.json', 'thumb_cache.json')
LOG = 'bridge.log'
LOG_MAX = 512 * 1024
PROCD = '''#!/bin/sh /etc/rc.common
# CrealityBridge, put here by install_pad.py. Take it out with: python install_pad.py THIS-PADS-IP --remove
START=99
STOP=10
USE_PROCD=1
start_service() {
    procd_open_instance
    procd_set_param command %(run)s
    procd_set_param respawn 3600 10 0
    procd_close_instance
}
'''
INITD = '''#!/bin/sh
# CrealityBridge, put here by install_pad.py. Take it out with: python install_pad.py THIS-PADS-IP --remove
PIDFILE=%(pid)s
running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }
case "$1" in
    start)
        if running; then echo "creality_bridge is already running"; exit 0; fi
        %(run)s </dev/null >/dev/null 2>&1 &
        echo $! > "$PIDFILE" ;;
    stop) if running; then kill "$(cat "$PIDFILE")"; fi; rm -f "$PIDFILE" ;;
    restart|reload) "$0" stop; sleep 3; "$0" start ;;
    *) echo "Usage: $0 {start|stop|restart}"; exit 1 ;;
esac
'''
SERVICES = {'procd': ('/etc/init.d/creality_bridge', PROCD), 'initd': ('/etc/init.d/S99creality_bridge', INITD)}


class Stop(Exception):
    pass


def say(msg):
    print(msg)
    sys.stdout.flush()


def env_for(top):
    env = dict(os.environ, PYTHONPATH=os.path.join(top, 'site'), PYTHONUNBUFFERED='1', PYTHONIOENCODING='utf-8')
    env.pop('PYTHONHOME', None)
    return env


def run():
    """Keeps the bridge going and its log small."""
    child, going = [None], [True]

    def end(*_):
        going[0] = False
        if child[0] and child[0].poll() is None:
            child[0].terminate()

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    path = os.path.join(TOP, LOG)

    def write(line):
        try:
            if os.path.exists(path) and os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + '.1')
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'ab') as f:
                f.write(line)
        except OSError:
            pass                                        # a full disk must not stop the bridge

    while going[0]:
        t = time.time()
        write(('--- started %s\n' % time.strftime('%Y-%m-%d %H:%M:%S')).encode())
        child[0] = subprocess.Popen([sys.executable, os.path.join(HERE, 'creality_master_bridge.py')], cwd=HERE, env=env_for(TOP),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if not going[0]:                                # told to stop just before it was there
            child[0].terminate()
        for line in child[0].stdout:
            write(line)
        write(('--- ended with code %s\n' % child[0].wait()).encode())
        for _ in range(0 if time.time() - t > 60 else 20):
            if going[0]:
                time.sleep(0.5)
    return 0


def service(kind, what):
    if kind == 'initd' and what in ('enable', 'disable'):
        return                                          # S99 in the name is enough there
    path = SYS + SERVICES[kind][0]
    if os.path.exists(path):
        subprocess.call([path, what], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def tail(top, count):
    try:
        with open(os.path.join(top, LOG), encoding='utf-8', errors='replace') as f:
            return f.read().splitlines()[-count:]
    except OSError:
        return []


def moonraker(port):
    try:
        with urllib.request.urlopen('http://127.0.0.1:%d/server/info' % port, timeout=5) as f:
            return 'result' in json.loads(f.read().decode('utf-8'))
    except (OSError, ValueError):
        return False


def install(a):
    new, top = TOP, TOP[:-4]
    old = top + '.old'
    path, text = SYS + SERVICES[a.service][0], SERVICES[a.service][1]
    if not new.endswith('/CrealityBridge.new'):
        raise Stop('this has to run from a folder called CrealityBridge.new.')
    if ' ' in top:
        raise Stop('a folder name with a space in it does not work here.')
    if os.path.isdir(top) and not os.path.isfile(top + '/bridge/bridge_pad.py'):
        raise Stop('%s is there already and was not made by this installer. Move it away first.' % top)
    if not moonraker(a.port):
        raise Stop('Moonraker does not answer on 127.0.0.1:%d.' % a.port)
    r = subprocess.run([sys.executable, '-c', 'import sys, ssl; assert sys.version_info >= (3, 7), "Python is older than 3.7"\n'
                        'import ctypes.util, requests, urllib3, certifi, paho.mqtt.client'],
                       env=env_for(new), cwd=new, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode:
        raise Stop("this pad's Python can't run the bridge: %s" % (r.stdout.decode('utf-8', 'replace').strip().splitlines() or ['?'])[-1])
    # the new copy goes in place of the old one, and back again when it does not run
    had = os.path.isdir(top)
    before = None
    if os.path.exists(path):
        with open(path) as f:
            before = f.read()
    shutil.rmtree(old, True)
    service(a.service, 'stop')
    if had:
        time.sleep(a.settle)
        for n in KEEP[1:]:
            if os.path.isfile(os.path.join(top, 'bridge', n)):
                shutil.copy2(os.path.join(top, 'bridge', n), os.path.join(new, 'bridge', n))
        os.rename(top, old)
    why = 'it was stopped'
    try:
        os.rename(new, top)
        os.chmod(top + '/bridge/config.json', 0o600)
        with open(path, 'w') as f:
            f.write(text % {'run': '%s %s/bridge/bridge_pad.py run' % (sys.executable, top), 'pid': a.pidfile})
        os.chmod(path, 0o755)
        service(a.service, 'start')
        end = time.time() + a.wait
        why = 'the bridge did not start'
        while time.time() < end:
            time.sleep(1)
            log = tail(top, 40)
            if any('--- ended' in x for x in log):
                why = 'the bridge stopped right away'
                break
            if any('Initializing Creality Klipper Bridge' in x for x in log):
                why = ''
        if not why:
            service(a.service, 'enable')
    except OSError as e:
        why = str(e)
    finally:
        if why:
            log = [x for x in tail(top, 40) if x.strip()][-6:]
            service(a.service, 'stop')
            service(a.service, 'disable')
            if os.path.exists(path):
                os.remove(path)
            time.sleep(a.settle)
            shutil.rmtree(top, True)
            if had:
                os.rename(old, top)
            if before is not None:
                with open(path, 'w') as f:
                    f.write(before)
                os.chmod(path, 0o755)
                service(a.service, 'enable')
                service(a.service, 'start')
    if why:
        raise Stop('%s. %s\n%s' % (why, 'The one you had is back.' if had else 'It is taken out again.', '\n'.join('    ' + x for x in log)))
    shutil.rmtree(old, True)
    say('The bridge runs, and starts with the pad.')
    show(top)


def show(top):
    for line in tail(top, 12):
        say('    ' + line)


def check(a):
    path = SYS + SERVICES[a.service][0]
    say('service:    %s' % ('there' if os.path.exists(path) else 'not installed'))
    with_run = 0
    for d in os.listdir('/proc') if os.path.isdir('/proc') else []:
        try:
            with open('/proc/%s/cmdline' % d, 'rb') as f:
                with_run += (HERE + '/creality_master_bridge.py').encode() in f.read().split(b'\0')
        except OSError:
            pass
    say('running:    %s' % ('yes' if with_run else 'no'))
    try:
        with open(HERE + '/config.json') as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    token = str(cfg.get('tb_token') or '')
    say('signed in:  %s' % ('yes' if token and not token.startswith('CC_') else 'no'))
    port = str(cfg.get('moonraker_url') or '').rsplit(':', 1)[-1]
    say('Moonraker:  %s' % ('answers on port %s' % port if port.isdigit() and moonraker(int(port)) else 'DOES NOT ANSWER on port %s' % port))
    say('last lines of the log:')
    show(TOP)


def remove(a):
    path = SYS + SERVICES[a.service][0]
    if os.path.basename(TOP) != 'CrealityBridge':
        raise Stop('this has to run from the CrealityBridge folder.')
    service(a.service, 'stop')
    service(a.service, 'disable')
    if os.path.exists(path):
        os.remove(path)
    time.sleep(a.settle)
    shutil.rmtree(TOP, True)
    say('The bridge is off the pad, with its sign-in. Klipper and Moonraker were not touched.')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('what', choices=('install', 'check', 'remove', 'run'))
    ap.add_argument('--port', type=int, default=7125)
    ap.add_argument('--service', default='procd', choices=sorted(SERVICES))
    ap.add_argument('--pidfile', default='/var/run/creality_bridge.pid')
    ap.add_argument('--wait', type=int, default=15)
    ap.add_argument('--settle', type=float, default=2)
    a = ap.parse_args()
    if a.what == 'run':
        return run()
    try:
        {'install': install, 'check': check, 'remove': remove}[a.what](a)
        return 0
    except Stop as e:
        say('STOPPED - %s' % e)
        return 1


if __name__ == '__main__':
    sys.exit(main())
