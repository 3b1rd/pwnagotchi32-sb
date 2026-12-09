import os
import logging
import time
import glob
import re
import threading

import pwnagotchi.grid as grid
import pwnagotchi.plugins as plugins
from pwnagotchi.utils import StatusFile, WifiInfo, extract_from_pcap
from threading import Lock


def parse_pcap(filename):
    logging.debug("[grid] parsing %s ...", filename)

    net_id = os.path.basename(filename).replace('.pcap', '')

    if '_' in net_id:
        # /root/handshakes/ESSID_BSSID.pcap -- the ESSID itself may contain '_'
        essid, bssid = net_id.rsplit('_', 1)
    else:
        # /root/handshakes/BSSID.pcap
        essid, bssid = '', net_id

    if not re.fullmatch('[0-9a-fA-F]{12}', bssid):
        return '', ''

    it = iter(bssid)
    bssid = ':'.join([a + b for a, b in zip(it, it)])

    info = {
        WifiInfo.ESSID: essid,
        WifiInfo.BSSID: bssid,
    }

    try:
        info.update(extract_from_pcap(filename, [WifiInfo.BSSID, WifiInfo.ESSID]))
    except Exception as e:
        logging.debug("[grid] %s: %s (using the name of the file)", filename, e)

    return info[WifiInfo.ESSID], info[WifiInfo.BSSID]


class Grid(plugins.Plugin):
    __author__ = 'evilsocket@gmail.com'
    __editor__ = '3b1rd'
    __version__ = '1.2.0'
    __license__ = 'GPL3'
    __description__ = 'Plugin to report unit status and detected networks to opwngrid.xyz'

    def __init__(self):
        self.options = dict()
        self.report = StatusFile('/root/.api-report.json', data_format='json')

        self.unread_messages = 0
        self.total_messages = 0
        self.lock = Lock()

    def is_excluded(self, what, agent):
        config = agent.config()
        for skip in config['main']['whitelist']:
            skip = skip.lower()
            what = what.lower()
            if skip in what or skip.replace(':', '') in what:
                return True
        return False

    def on_loaded(self):
        logging.info("[grid] Plugin loaded.")

    def on_webhook(self, path, request):
        from flask import make_response, redirect
        response = make_response(redirect("https://opwngrid.xyz", code=302))
        return response

    def set_reported(self, reported, net_id):
        if net_id not in reported:
            reported.append(net_id)
        self.report.update(data={'reported': reported})

    def check_inbox(self, agent):
        messages = grid.inbox()
        self.total_messages = len(messages)
        self.unread_messages = len([m for m in messages if m.get('seen_at') is None])

        if self.unread_messages:
            plugins.on('unread_inbox', self.unread_messages)
            logging.debug("[grid] unread:%d total:%d" % (self.unread_messages, self.total_messages))
            agent.view().on_unread_messages(self.unread_messages, self.total_messages)

    def check_handshakes(self, agent):
        if not self.options.get('report', False):
            return

        config = agent.config()
        pcap_files = glob.glob(os.path.join(config['bettercap']['handshakes'], "*.pcap"))
        reported = self.report.data_field_or('reported', default=[])
        known = set(reported)
        # compare by name, not by count: deleted pcaps stay in the list and
        # would otherwise hide genuinely new ones
        pending = [f for f in pcap_files if os.path.basename(f)[:-5] not in known]
        if not pending:
            return

        logging.info("[grid] %d new networks to report", len(pending))
        for pcap_file in pending:
            net_id = os.path.basename(pcap_file)[:-5]
            if self.is_excluded(net_id, agent):
                self.set_reported(reported, net_id)
                continue

            essid, bssid = parse_pcap(pcap_file)
            if not bssid:
                logging.warning("[grid] no bssid found in %s, skipping", pcap_file)
                self.set_reported(reported, net_id)
                continue

            if self.is_excluded(essid, agent) or self.is_excluded(bssid, agent):
                self.set_reported(reported, net_id)
            elif grid.report_ap(essid, bssid):
                self.set_reported(reported, net_id)
            else:
                # peer unreachable: stop here, the next cycle retries everything
                logging.debug("[grid] report failed, will retry next cycle")
                break

    def on_internet_available(self, agent):
        # Run the whole report cycle in a daemon thread and return
        # immediately. plugins.on('internet_available', ...) is invoked
        # synchronously from bin/pwnagotchi right after next_epoch(), so
        # anything slow here (a hung opwngrid.xyz response, a long queue
        # of pending pcaps, DNS resolution stalls) shows up directly as
        # dead air between epochs -- observed on-device as consistent
        # 50-60s gaps in the epoch log. The self.lock guard is kept so a
        # slow report can't pile up behind itself on the next epoch.
        t = threading.Thread(
            target=self._on_internet_available_worker,
            args=(agent,),
            name="grid-internet-worker",
            daemon=True,
        )
        t.start()

    def _on_internet_available_worker(self, agent):
        logging.debug("[grid] internet available")

        if self.lock.locked():
            logging.debug("[grid] previous report still in progress, skipping")
            return

        with self.lock:
            try:
                if not grid.update_data(agent.last_session):
                    logging.debug("[grid] pwngrid-peer did not accept the status, skipping this cycle")
                    return
            except Exception as e:
                logging.error("[grid] error connecting to the pwngrid-peer service: %s" % e)
                logging.debug(e, exc_info=True)
                return

            try:
                self.check_inbox(agent)
            except Exception as e:
                logging.error("[grid] error while checking inbox: %s" % e)
                logging.debug(e, exc_info=True)

            try:
                self.check_handshakes(agent)
            except Exception as e:
                logging.error("[grid] error while checking pcaps: %s" % e)
                logging.debug(e, exc_info=True)
