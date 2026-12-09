"""Client for the local pwngrid-peer service (127.0.0.1:8666).

Design notes (32.236):
  * every request goes through one helper, so success/failure bookkeeping,
    log rate-limiting and the self-healing restart logic live in one place;
  * a request that failed is told apart from an empty answer (``peers_checked``),
    so a short outage no longer makes every known peer look "lost";
  * ``session_id()`` changes whenever the peer comes back after an outage -- the
    caller uses it to re-send the advertisement, which pwngrid-peer keeps only
    in memory and forgets on every restart;
  * connectivity probing never blocks the caller (see ``is_connected_cached``).
"""
import logging
import os
import re
import socket
import subprocess
import threading
import time

import requests

import pwnagotchi

# pwngrid-peer runs on port 8666
API_ADDRESS = 'http://127.0.0.1:8666/api/v1'
SERVICE = 'pwngrid-peer'

# (connect, read) timeouts for the local API
_TIMEOUT = (2.0, 5.0)

# --- self-healing ------------------------------------------------------------
_RESTART_COOLDOWN = 180      # seconds between two restart attempts
_RESTART_AFTER_FAILS = 3     # consecutive refused connections before acting
MAINTENANCE_MARKER = '/run/pwnagotchi-automatic-updates-maintenance'

# Set by auto-update while it swaps the pwngrid binary, so we do not fight it.
EXPECTED_DOWNTIME = False

# --- connectivity probe ------------------------------------------------------
_CONNECTIVITY_HOST = 'api.opwngrid.xyz'
_CONNECTIVITY_URL = 'https://%s/api/v1/uptime' % _CONNECTIVITY_HOST
_CONNECTIVITY_DNS_TIMEOUT = 8.0
_CONNECTIVITY_HTTP_TIMEOUT = 8.0
_CONNECTIVITY_TTL_OK = 300       # re-check a working link every 5 minutes
_CONNECTIVITY_TTL_FAIL = 60      # ... but look again sooner when it is down

_lock = threading.Lock()
_up = None                # None = unknown, True/False = last request outcome
_session = 0              # bumped every time the peer comes back after an outage
_fail_streak = 0
_last_restart = 0.0
_restarting = False
_log_times = {}

_conn_lock = threading.Lock()
_conn_result = None
_conn_checked = 0.0
_conn_running = False

_uname = None


# --- small helpers -------------------------------------------------------------

def _log_limited(key, level, msg, *args, every=60):
    """Log at most once per ``every`` seconds per key (kills repeated spam)."""
    now = time.monotonic()
    with _lock:
        last = _log_times.get(key)
        if last is not None and now - last < every:
            logging.debug(msg, *args)
            return
        _log_times[key] = now
    logging.log(level, msg, *args)


def _default_for(path):
    base = path.split('?', 1)[0]
    if base in ('/mesh/peers', '/mesh/memory'):
        return []
    if base == '/inbox':
        return {'pages': 1, 'records': 0, 'messages': []}
    return {}


def is_up():
    """True when the last request to pwngrid-peer got an answer."""
    return _up is True


def session_id():
    """Changes every time pwngrid-peer becomes reachable again after an outage."""
    return _session


def _note(ok):
    global _up, _session, _fail_streak
    with _lock:
        if ok:
            if _up is False:
                _session += 1
                logging.info('[grid] pwngrid-peer is reachable again')
            _up = True
            _fail_streak = 0
            return 0
        _up = False
        _fail_streak += 1
        return _fail_streak


# --- self-healing --------------------------------------------------------------

def _systemctl(*args, timeout=30):
    cmd = ['systemctl'] + list(args)
    if os.geteuid() != 0:
        cmd.insert(0, 'sudo')
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=timeout)


def _monitor_iface_present():
    """pwngrid is started with -wait: it does not listen until the monitor
    interface exists, so restarting it while the interface is missing (USB
    adapter unplugged, driver reloading) would only reset that wait."""
    try:
        iface = pwnagotchi.config['main']['iface']
    except Exception:
        iface = 'wlan0mon'
    return os.path.exists('/sys/class/net/%s' % iface)


def _restart_allowed():
    global _last_restart
    if EXPECTED_DOWNTIME or os.path.exists(MAINTENANCE_MARKER):
        return False
    if not _monitor_iface_present():
        return False
    with _lock:
        now = time.time()
        if _restarting or now - _last_restart < _RESTART_COOLDOWN:
            return False
        _last_restart = now
    return True


def _restart_worker():
    global _restarting
    with _lock:
        _restarting = True
    try:
        state = _systemctl('is-active', SERVICE, timeout=5).stdout.strip()
        if state == 'activating':
            logging.debug('[grid] %s is still starting, not touching it', SERVICE)
            return
        logging.warning('[grid] pwngrid-peer is %s and not answering, restarting it ...', state or 'unknown')
        result = _systemctl('restart', SERVICE)
        if result.returncode == 0:
            logging.info('[grid] %s restart requested', SERVICE)
        else:
            logging.error('[grid] %s restart failed: %s', SERVICE, result.stderr.strip()[-200:])
    except Exception as e:
        logging.error('[grid] restart error: %s', e)
    finally:
        with _lock:
            _restarting = False


def _maybe_restart(streak):
    if streak >= _RESTART_AFTER_FAILS and _restart_allowed():
        threading.Thread(target=_restart_worker, name='grid-restart', daemon=True).start()


def _on_error(path, e):
    if isinstance(e, requests.exceptions.Timeout):
        # the service accepted the connection but is busy: not an outage
        _log_limited('timeout', logging.DEBUG, '[grid] %s timed out: %s', path, e)
    elif isinstance(e, requests.exceptions.ConnectionError):
        streak = _note(False)
        _log_limited('conn', logging.WARNING, '[grid] pwngrid-peer is not reachable (%s)', path)
        _maybe_restart(streak)
    else:
        _log_limited('comm', logging.ERROR, '[grid] communication error on %s: %s', path, e)


def _request(path, obj=None):
    """Returns (ok, payload). ``ok`` is False on any failure."""
    url = API_ADDRESS + path
    try:
        if obj is None:
            r = requests.get(url, timeout=_TIMEOUT)
        elif isinstance(obj, bytes):
            r = requests.post(url, data=obj, timeout=_TIMEOUT)
        else:
            r = requests.post(url, json=obj, timeout=_TIMEOUT)
    except requests.exceptions.RequestException as e:
        _on_error(path, e)
        return False, None

    _note(True)  # any HTTP answer proves the service is alive
    if r.status_code != 200:
        _log_limited('status:' + path.split('?', 1)[0], logging.ERROR,
                     '[grid] unexpected status %d for %s', r.status_code, path)
        return False, None
    try:
        return True, r.json()
    except ValueError:
        _log_limited('json:' + path.split('?', 1)[0], logging.ERROR, '[grid] invalid JSON from %s', path)
        return False, None


def call(path, obj=None):
    ok, payload = _request(path, obj)
    # pwngrid answers JSON null for an empty list
    if not ok or payload is None:
        return _default_for(path)
    return payload


# --- connectivity --------------------------------------------------------------

def _dns_ok(host, timeout):
    # socket timeouts do not apply to getaddrinfo(); without working DNS it can
    # block for 40+ seconds, so run it in a thread and give up waiting.
    result = []

    def work():
        try:
            socket.getaddrinfo(host, 443)
            result.append(True)
        except OSError:
            result.append(False)

    t = threading.Thread(target=work, name='grid-dns', daemon=True)
    t.start()
    t.join(timeout)
    return bool(result and result[0])


def is_connected():
    """Blocking, accurate probe (<= ~16s worst case). Prefer is_connected_cached()."""
    if not _dns_ok(_CONNECTIVITY_HOST, _CONNECTIVITY_DNS_TIMEOUT):
        logging.debug('[grid] is_connected: DNS lookup of %s failed', _CONNECTIVITY_HOST)
        return False
    try:
        requests.get(_CONNECTIVITY_URL, timeout=_CONNECTIVITY_HTTP_TIMEOUT)
        return True
    except Exception as e:
        logging.debug('[grid] is_connected: %s is unreachable (%s)', _CONNECTIVITY_URL, e)
        return False


def _refresh_connectivity():
    global _conn_result, _conn_checked, _conn_running
    try:
        result = is_connected()
    except Exception:
        result = False
    with _conn_lock:
        _conn_result = result
        _conn_checked = time.monotonic()
        _conn_running = False


def is_connected_cached(block_if_unknown=False):
    """Never blocks the caller (except once, when asked, while nothing is known).

    Returns the last probe result and refreshes it in a background thread when
    it is stale. Used by the main loop (once per epoch) and the web UI.
    """
    global _conn_running
    start = False
    with _conn_lock:
        ttl = _CONNECTIVITY_TTL_OK if _conn_result else _CONNECTIVITY_TTL_FAIL
        stale = _conn_result is None or time.monotonic() - _conn_checked > ttl
        if stale and not _conn_running:
            _conn_running = True
            start = True
        unknown = _conn_result is None
    if start:
        if unknown and block_if_unknown:
            _refresh_connectivity()
        else:
            threading.Thread(target=_refresh_connectivity, name='grid-connectivity', daemon=True).start()
    with _conn_lock:
        return bool(_conn_result)


# --- API -----------------------------------------------------------------------

def advertise(enabled=True):
    return call('/mesh/%s' % ('true' if enabled else 'false'))


def set_advertisement_data(data):
    return call('/mesh/data', obj=data)


def get_advertisement_data():
    return call('/mesh/data')


def memory():
    return call('/mesh/memory')


def peers():
    return call('/mesh/peers')


def peers_checked():
    """Like peers() but returns None when pwngrid-peer could not be queried,
    so callers can tell "nobody around" from "service unreachable"."""
    ok, payload = _request('/mesh/peers')
    if not ok:
        return None
    return payload if isinstance(payload, list) else []


def closest_peer():
    all_peers = peers()
    return all_peers[0] if len(all_peers) else None


def update_data(last_session):
    """Push the unit status to pwngrid-peer. Returns True on success."""
    global _uname
    brain = {}
    try:
        import json
        with open('/root/brain.json') as fp:
            brain = json.load(fp)
    except Exception:
        pass

    plugins_enabled = []
    language = 'en'
    try:
        cfg = pwnagotchi.config['main']
        plugins_enabled = [name for name, options in cfg.get('plugins', {}).items()
                           if options.get('enabled', False)]
        language = cfg.get('lang', 'en')
    except Exception:
        pass

    if _uname is None:
        _uname = subprocess.getoutput('uname -a')

    data = {
        'session': {
            'duration': getattr(last_session, 'duration', 0),
            'epochs': getattr(last_session, 'epochs', 0),
            'train_epochs': getattr(last_session, 'train_epochs', 0),
            'avg_reward': getattr(last_session, 'avg_reward', 0.0),
            'min_reward': getattr(last_session, 'min_reward', 0.0),
            'max_reward': getattr(last_session, 'max_reward', 0.0),
            'deauthed': getattr(last_session, 'deauthed', 0),
            'associated': getattr(last_session, 'associated', 0),
            'handshakes': getattr(last_session, 'handshakes', 0),
            'peers': getattr(last_session, 'peers', 0),
        },
        'uname': _uname,
        'brain': brain,
        'version': getattr(pwnagotchi, '__version__'),
        'build': 'pwnagotchi-ai32 by 3b1rd',
        'plugins': plugins_enabled,
        'language': language,
    }
    ok, _ = _request('/data', data)
    return ok


def report_ap(essid, bssid):
    """Report an AP to opwngrid. True only on success, so the caller never marks
    a handshake as reported while the peer is unreachable."""
    ok, _ = _request('/report/ap', {'essid': essid, 'bssid': bssid})
    return ok


def inbox(page=1, with_pager=False):
    obj = call('/inbox?p=%d' % int(page))
    if not isinstance(obj, dict):
        obj = {'pages': 1, 'records': 0, 'messages': []}
    obj.setdefault('pages', 1)
    if not isinstance(obj.get('messages'), list):
        obj['messages'] = []
    return obj['messages'] if not with_pager else obj


def inbox_message(id):
    return call('/inbox/%d' % int(id))


_MARKS = ('seen', 'unseen', 'deleted')


def mark_message(id, mark):
    mark = str(mark)
    if mark not in _MARKS:
        raise ValueError('invalid mark %r' % mark)
    return call('/inbox/%d/%s' % (int(id), mark))


def send_message(to, message):
    # the recipient is a fingerprint; never let it alter the API path
    if not re.fullmatch(r'[A-Za-z0-9]{1,128}', str(to)):
        raise ValueError('invalid recipient')
    return call('/unit/%s/inbox' % to, message.encode('utf-8'))
