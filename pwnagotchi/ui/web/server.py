import _thread
import secrets
import logging
import os

# https://stackoverflow.com/questions/14888799/disable-console-messages-in-flask-server
logging.getLogger('werkzeug').setLevel(logging.ERROR)
os.environ['WERKZEUG_RUN_MAIN'] = 'false'

from flask import Flask
from flask_cors import CORS
from flask_wtf.csrf import CSRFProtect

from pwnagotchi.ui.web.handler import Handler

class Server:
    def __init__(self, agent, config):
        self._config = config['web']
        # follow the e-ink/OLED setting: ui.invert = true  ->  dark web UI as well
        self._dark = bool(config.get('invert', False))
        self._enabled = self._config['enabled']
        self._port = self._config['port']
        self._address = self._config['address']
        self._origin = None
        self._agent = agent
        if 'origin' in self._config:
            self._origin = self._config['origin']

        if self._enabled:
            _thread.start_new_thread(self._http_serve, ())

    def _setup_dark_theme(self, app):
        dark = self._dark
        app.jinja_env.globals['dark_theme'] = dark
        if not dark:
            return

        link = '<link rel="stylesheet" type="text/css" href="/css/dark.css"><meta name="color-scheme" content="dark">'

        @app.after_request
        def _dark_for_plugin_pages(resp):
            # Pages built by plugins (webgpsmap, session-stats, ...) do not extend
            # base.html; give them the dark stylesheet too.
            try:
                if resp.status_code != 200 or resp.direct_passthrough or resp.mimetype != 'text/html':
                    return resp
                body = resp.get_data(as_text=True)
                if '/css/dark.css' in body or '<html' not in body.lower():
                    return resp
                lower = body.lower()
                idx = lower.find('</head>')
                if idx < 0:
                    return resp
                resp.set_data(body[:idx] + link + body[idx:])
            except Exception as e:
                logging.debug('[web] dark theme injection skipped: %s', e)
            return resp

    def _http_serve(self):
        if self._address is not None:
            web_path = os.path.dirname(os.path.realpath(__file__))

            app = Flask(__name__,
                        static_url_path='',
                        static_folder=os.path.join(web_path, 'static'),
                        template_folder=os.path.join(web_path, 'templates'))

            app.secret_key = secrets.token_urlsafe(256)

            if self._origin:
                CORS(app, resources={r"*": {"origins": self._origin}})

            CSRFProtect(app)
            self._setup_dark_theme(app)
            Handler(self._config, self._agent, app)

            formatServerIpAddress = '[::]' if self._address == '::' else self._address
            logging.info("web ui available at http://%s:%d/" % (formatServerIpAddress, self._port))

            app.run(host=self._address, port=self._port)
        else:
            logging.info("could not get ip of usb0, video server not starting")
