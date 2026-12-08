import logging
import threading

import requests

_DEFAULT_TIMEOUT = 8


def _get_config():
    try:
        import pwnagotchi
        return getattr(pwnagotchi, 'config', None) or {}
    except Exception:
        return {}


def _settings():
    config = _get_config()
    try:
        return (config.get('main', {}) or {}).get('notify', {}) or {}
    except Exception:
        return {}


def _dispatch(message, title):
    cfg = _settings()
    if not cfg.get('enabled', False):
        return

    timeout = cfg.get('timeout', _DEFAULT_TIMEOUT)

    webhook = cfg.get('webhook_url')
    if webhook:
        try:
            requests.post(webhook, json={'title': title, 'message': message}, timeout=timeout)
        except Exception as e:
            logging.debug("[notify] webhook failed: %s", e)

    ntfy_topic = cfg.get('ntfy_topic')
    if ntfy_topic:
        server = str(cfg.get('ntfy_server', 'https://ntfy.sh')).rstrip('/')
        try:
            headers = {'Title': title} if title else {}
            requests.post("%s/%s" % (server, ntfy_topic),
                           data=message.encode('utf-8'), headers=headers, timeout=timeout)
        except Exception as e:
            logging.debug("[notify] ntfy failed: %s", e)


def send(message, title="pwnagotchi"):
    """
    Best-effort, fire-and-forget notification for important lifecycle events
    (watchdog reboots, applied updates, critical battery, ...).

    Configure under [main.notify] in config.toml:
        enabled     = true
        webhook_url = "https://example.org/hook"   # POSTs {"title", "message"} as JSON
        ntfy_topic  = "my-pwnagotchi"               # plain POST to ntfy_server/ntfy_topic
        ntfy_server = "https://ntfy.sh"             # optional, defaults to ntfy.sh
        timeout     = 8

    Disabled (and a no-op) unless 'enabled' is set and at least one of
    webhook_url/ntfy_topic is configured. Runs the actual HTTP call on a
    background thread and never raises, so it is always safe to call from
    any hot path (including right before a reboot).
    """
    try:
        threading.Thread(target=_dispatch, args=(message, title), daemon=True).start()
    except Exception as e:
        logging.debug("[notify] could not dispatch: %s", e)
