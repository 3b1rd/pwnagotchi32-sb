import logging
import os
import threading
import time
from datetime import datetime

import pwnagotchi
import pwnagotchi.plugins as plugins
from pwnagotchi import notify


class DailyDigest(plugins.Plugin):
    __author__ = "3b1rd"
    __version__ = "1.1.0"
    __license__ = "GPL3"
    __description__ = ("Sends a once-a-day summary (new handshakes, uptime, "
                        "watchdog resets) and, optionally, batched new-handshake "
                        "alerts through pwnagotchi.notify.")

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._last_sent_day = None
        self._handshake_dir = None
        self._hs_lock = threading.Lock()
        self._hs_pending = []
        self._hs_seen = set()
        self._hs_total = 0
        self._hs_last_sent = 0.0

    def on_loaded(self):
        self.hour = self._integer("hour", 9, 0, 23)
        self.minute = self._integer("minute", 0, 0, 59)
        # Optional: batched push alerts for new handshakes.
        self.handshake_alerts = self._boolean("handshake_alerts", False)
        self.send_digest = self._boolean("digest", True)
        self.alert_interval = self._integer("alert_interval", 300, 10, 86400)
        self.alert_max_names = self._integer("alert_max_names", 5, 1, 20)
        self.alert_include_ssid = self._boolean("alert_include_ssid", True)
        self.alert_unique_only = self._boolean("alert_unique_only", True)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="daily-digest")
        self._thread.start()
        logging.info("[daily-digest] loaded, digest %s, handshake alerts %s",
                     ("at %02d:%02d" % (self.hour, self.minute)) if self.send_digest else "off",
                     "on" if self.handshake_alerts else "off")

    def _integer(self, key, default, low, high):
        try:
            return max(low, min(high, int(self.options.get(key, default))))
        except (TypeError, ValueError):
            return default

    def _boolean(self, key, default):
        value = self.options.get(key, default)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "y", "on")
        return bool(value)

    def on_handshake(self, agent, filename, access_point, client_station):
        if not self.handshake_alerts:
            return
        try:
            bssid = str((access_point or {}).get("mac", "")).lower()
            ssid = str((access_point or {}).get("hostname", "") or "").strip()
        except Exception:
            bssid, ssid = "", ""
        with self._hs_lock:
            self._hs_total += 1
            if self.alert_unique_only and bssid and bssid in self._hs_seen:
                return
            if bssid:
                self._hs_seen.add(bssid)
            if self.alert_include_ssid and ssid and ssid != "<hidden>":
                label = ssid
            else:
                label = bssid or "unknown AP"
            self._hs_pending.append(label)

    def _flush_handshakes(self, force=False):
        with self._hs_lock:
            if not self._hs_pending:
                return
            if not force and time.time() - self._hs_last_sent < self.alert_interval:
                return
            batch, self._hs_pending = self._hs_pending, []
            self._hs_last_sent = time.time()
            total = self._hs_total
        shown = batch[:self.alert_max_names]
        names = ", ".join(shown)
        if len(batch) > len(shown):
            names += " +%d more" % (len(batch) - len(shown))
        message = "%d new handshake%s: %s (session total: %d)" % (
            len(batch), "" if len(batch) == 1 else "s", names, total)
        notify.send(message, title="handshake")
        logging.info("[daily-digest] alert sent: %s", message)

    def on_ready(self, agent):
        try:
            self._handshake_dir = agent._config['bettercap']['handshakes']
        except Exception:
            self._handshake_dir = None

    def on_unload(self, ui):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        if self.handshake_alerts:
            try:
                self._flush_handshakes(force=True)
            except Exception:
                logging.debug("[daily-digest] final alert flush failed", exc_info=True)
        logging.info("[daily-digest] unloaded")

    def _loop(self):
        # Give the agent a chance to be ready before the first check.
        self._stop.wait(30)
        while not self._stop.is_set():
            if self.handshake_alerts:
                try:
                    self._flush_handshakes()
                except Exception:
                    logging.exception("[daily-digest] failed to send handshake alert")
            now = datetime.now()
            if self.send_digest and (now.hour, now.minute) >= (self.hour, self.minute) \
                    and self._last_sent_day != now.date():
                self._last_sent_day = now.date()
                try:
                    self._send_digest()
                except Exception:
                    logging.exception("[daily-digest] failed to build/send digest")
            self._stop.wait(30)

    def _count_recent_handshakes(self):
        if not self._handshake_dir or not os.path.isdir(self._handshake_dir):
            return None
        cutoff = time.time() - 86400
        count = 0
        try:
            for name in os.listdir(self._handshake_dir):
                if not name.endswith(".pcap"):
                    continue
                path = os.path.join(self._handshake_dir, name)
                try:
                    if os.path.getmtime(path) >= cutoff:
                        count += 1
                except OSError:
                    continue
        except OSError:
            return None
        return count

    @staticmethod
    def _watchdog_resets():
        plugin = plugins.loaded.get("watchdog")
        if plugin is None:
            return None
        try:
            return plugin.get_status().get("resets")
        except Exception:
            return None

    def _send_digest(self):
        uptime_s = pwnagotchi.uptime()
        days, rem = divmod(uptime_s, 86400)
        hours = rem // 3600
        parts = ["uptime %dd%02dh" % (days, hours)]

        handshakes = self._count_recent_handshakes()
        if handshakes is not None:
            parts.append("%d new handshake%s (24h)" % (handshakes, "" if handshakes == 1 else "s"))

        resets = self._watchdog_resets()
        if resets is not None:
            parts.append("%d watchdog reset%s" % (resets, "" if resets == 1 else "s"))

        message = ", ".join(parts)
        notify.send(message, title="daily digest")
        logging.info("[daily-digest] sent: %s", message)
