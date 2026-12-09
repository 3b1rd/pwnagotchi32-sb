"""battery-center: one plugin for every supported UPS / battery board.

Pick the hardware in config.toml:

    [main.plugins.battery-center]
    enabled = true
    ups = "pisugar"        # pisugar | ups_lite | ups_hat_c | auto

Replaces the separate pisugarx, ups_lite and ups_hat_c plugins. Their hardware
code lives on here as small drivers behind one common interface; a single
background thread polls the selected board, the UI only shows the cached value
(no I2C traffic on the render path). The battery percentage is drawn the same
way, at the same place, whatever board is used. The optional datetime element
of pisugarx is kept.

Origins of the driver code:
  * PiSugar 2 / 2 Plus / 3  - pisugarx by jayofelony & wsvdmeer (GPL3)
  * UPS Lite v1.3 (CW2015)  - upslite by marbasec, based on xenDE's v1.1 (GPL3)
  * Waveshare UPS HAT (C)   - ups_hat_c by HannaDiamond (MIT)
"""
import logging
import struct
import threading
import time
from collections import deque, namedtuple

import pwnagotchi
import pwnagotchi.plugins as plugins
import pwnagotchi.ui.fonts as fonts
from pwnagotchi import notify
from pwnagotchi.ui.components import LabeledValue
from pwnagotchi.ui.view import BLACK

TAG = '[battery-center]'

# What a driver reports. Unknown values are None.
Reading = namedtuple('Reading', 'percent voltage charging temp')


# --------------------------------------------------------------------------- #
# drivers
# --------------------------------------------------------------------------- #

class Driver:
    """A battery board on the I2C bus. probe() detects + initialises it,
    read() returns a Reading (and raises on I/O errors)."""
    key = '?'
    label = '?'
    model = None
    version = None

    def __init__(self, bus, options):
        self.bus = bus
        self.options = options

    def presence(self, addr, reg=0):
        """Read-only check that something answers at addr."""
        try:
            return self.bus.read_byte_data(addr, reg)
        except OSError:
            return None

    def probe(self):
        raise NotImplementedError

    def read(self):
        raise NotImplementedError

    def cutoff(self):
        """Optional: ask the board to cut the power after we shut down."""


# ----- PiSugar 2 / 2 Plus / 3 ---------------------------------------------- #

# Battery level curve for 5312 (PiSugar3 / PiSugar2Plus)
_CURVE_5312 = [(4.10, 100.0), (4.05, 95.0), (3.90, 88.0), (3.80, 77.0), (3.70, 65.0),
               (3.62, 55.0), (3.58, 49.0), (3.49, 25.6), (3.32, 4.5), (3.1, 0.0)]
# Battery level curve for 5209 (PiSugar2)
_CURVE_5209 = [(4.16, 100.0), (4.05, 95.0), (4.00, 80.0), (3.92, 65.0), (3.86, 40.0),
               (3.79, 25.5), (3.66, 10.0), (3.52, 6.5), (3.49, 3.2), (3.1, 0.0)]


def _volts_to_percent(curve, volts):
    for (v1, p1), (v2, p2) in zip(curve, curve[1:]):
        if v2 <= volts <= v1:
            return p2 + (p1 - p2) * (volts - v2) / (v1 - v2)
    return curve[-1][1] if volts < curve[-1][0] else curve[0][1]


class PiSugar(Driver):
    key = 'pisugar'
    label = 'PiSugar'
    MAX_PROTECTION_LEVEL = 80   # stop charging above this when protection is on

    def __init__(self, bus, options):
        super().__init__(bus, options)
        self.addr = 0
        self.history = deque(maxlen=10)

    # -- register helpers
    def _rb(self, reg):
        return self.bus.read_byte_data(self.addr, reg)

    def _wb(self, reg, val):
        self.bus.write_byte_data(self.addr, reg, val)

    def _modify(self, reg, keep=0xFF, setbits=0):
        self._wb(reg, (self._rb(reg) & keep) | setbits)

    # -- detection / init
    def probe(self):
        if self.presence(0x75) is not None:
            self.addr = 0x75
            self.model = 'PiSugar2Plus' if self.presence(0x75, 0xC2) != 0 else 'PiSugar2'
        elif self.presence(0x57) is not None:
            self.addr = 0x57
            self.model = 'PiSugar3'
        else:
            return False

        if self.model == 'PiSugar2Plus':
            for reg, keep, setbits in ((0x52, 0xFF, 0b10), (0x54, 0xFF, 0b10), (0x52, 0xFF, 0b100),
                                       (0x29, 0b10111111, 0), (0x52, 0b10011111, 0b01000000),
                                       (0xC2, 0xFF, 0b00010000), (0x30, 0b11000000, 0x3F)):
                self._modify(reg, keep, setbits)
        elif self.model == 'PiSugar2':
            for reg, keep, setbits in ((0x51, 0b11110011, 0b100), (0x53, 0xFF, 0b10),
                                       (0x51, 0b11001111, 0b00010000), (0x26, 0b10110000, 0),
                                       (0x52, 0b11110011, 0b100), (0x53, 0b11101111, 0b00010000)):
                self._modify(reg, keep, setbits)
        else:
            try:
                self.version = bytes(self.bus.read_i2c_block_data(self.addr, 0xE2, 12)).decode('ascii').strip('\x00')
            except Exception:
                self.version = None
            self._apply_protection3()
        return True

    # -- charge control
    def _protect(self):
        return bool(self.options.get('max_charge_voltage_protection', False))

    def _apply_protection3(self):
        """PiSugar3 charge protection is one bit; only touch it when it differs."""
        want = 0b10000000 if self._protect() else 0
        if (self._rb(0x20) & 0b10000000) == want:
            return
        self._wb(0x0B, 0x29)                         # unlock
        self._modify(0x20, 0b01111111, want)
        self._wb(0x0B, 0x00)                         # lock

    def _set_charging(self, allow):
        if self.model == 'PiSugar2':
            a, b = 0x54, 0x55
        elif self.model == 'PiSugar2Plus':
            a, b = 0x56, 0x58
        else:
            return
        self._modify(a, 0b11111011)
        if allow:
            self._modify(b, 0b11111011)
        else:
            self._modify(b, 0xFF, 0b100)
        self._modify(a, 0xFF, 0b100)

    def _smoothed_percent(self, volts):
        self.history.append(volts)
        samples = sorted(self.history)
        if len(samples) >= 5:
            samples = samples[2:-2]
        avg = sum(samples) / len(samples)
        return _volts_to_percent(_CURVE_5312 if self.model == 'PiSugar2Plus' else _CURVE_5209, avg)

    # -- measurement
    def read(self):
        temp = None
        if self.model == 'PiSugar3':
            volts = ((self._rb(0x22) << 8) + self._rb(0x23)) / 1000.0
            temp = self._rb(0x04) - 40
            plugged = bool(self._rb(0x02) & (1 << 7))
            percent = float(self._rb(0x2A))
            self._apply_protection3()
        else:
            # the board reports the plug state reliably only with charging paused
            self._set_charging(False)
            time.sleep(0.05)
            if self.model == 'PiSugar2':
                high, low = self._rb(0xA3), self._rb(0xA2)
                if high & 0x20:
                    volts = (2600.0 - (((high | 0b11000000) << 8) + low) * 0.26855) / 1000.0
                else:
                    volts = (2600.0 + (((high & 0x1F) << 8) + low) * 0.26855) / 1000.0
                plugged = bool(self._rb(0x55) & 0b00010000)
            else:
                low, high = self._rb(0xD0), self._rb(0xD1)
                volts = ((((high & 0b00111111) << 8) + low) * 0.26855 + 2600.0) / 1000.0
                plugged = self._rb(0xDD) == 0x1F
            percent = self._smoothed_percent(volts)
            self._set_charging(not (self._protect() and percent > self.MAX_PROTECTION_LEVEL))
        return Reading(percent, volts, plugged, temp)

    def cutoff(self):
        if self.model != 'PiSugar3':
            return
        delay = int(self.options.get('shutdown_delay', 45))
        self._wb(0x0B, 0x29)
        self._wb(0x09, delay)
        self._modify(0x02, 0b11011111)
        self._wb(0x0B, 0x00)
        logging.info('%s PiSugar hardware cutoff scheduled in %ss', TAG, delay)


# ----- UPS Lite v1.3 (CW2015) ---------------------------------------------- #

class UPSLite(Driver):
    key = 'ups_lite'
    label = 'UPS Lite'
    ADDR = 0x62
    REG_VCELL = 0x02
    REG_SOC = 0x04
    CHARGE_PIN = 4          # BCM pin: high while the charger is plugged

    def __init__(self, bus, options):
        super().__init__(bus, options)
        self._gpio = None

    def _word(self, reg):
        raw = self.bus.read_word_data(self.ADDR, reg)
        return struct.unpack('<H', struct.pack('>H', raw))[0]   # chip sends big endian

    def probe(self):
        try:
            self._word(self.REG_VCELL)
        except OSError:
            return False
        self.model = 'UPS Lite v1.3'
        try:
            import RPi.GPIO as GPIO
            GPIO.setmode(GPIO.BCM)
            GPIO.setup(self.CHARGE_PIN, GPIO.IN)
            self._gpio = GPIO
        except Exception as e:
            logging.info('%s UPS Lite: charge pin unavailable (%s), charging state unknown', TAG, e)
        return True

    def read(self):
        volts = self._word(self.REG_VCELL) * 1.25 / 1000 / 16
        percent = self._word(self.REG_SOC) / 256
        charging = None
        if self._gpio is not None:
            charging = self._gpio.input(self.CHARGE_PIN) == self._gpio.HIGH
        if volts < 2.5:       # no battery / chip asleep: do not pretend it is 0 %
            return Reading(None, None, charging, None)
        return Reading(max(0.0, min(100.0, percent)), volts, charging, None)


# ----- Waveshare UPS HAT (C), INA219 ----------------------------------------- #

class UPSHatC(Driver):
    key = 'ups_hat_c'
    label = 'UPS HAT (C)'
    ADDR = 0x43
    REG_CONFIG, REG_BUSVOLTAGE, REG_CURRENT, REG_CALIBRATION = 0x00, 0x02, 0x04, 0x05
    CAL_VALUE = 4096        # 32V / 2A, 0.1 ohm shunt (current LSB 100uA, power LSB 2mW)

    def _read(self, reg):
        data = self.bus.read_i2c_block_data(self.ADDR, reg, 2)
        return (data[0] << 8) | data[1]

    def _write(self, reg, value):
        self.bus.write_i2c_block_data(self.ADDR, reg, [(value >> 8) & 0xFF, value & 0xFF])

    def probe(self):
        try:
            self._read(self.REG_CONFIG)           # read-only presence check first
        except OSError:
            return False
        self.model = 'UPS HAT (C)'
        self._write(self.REG_CALIBRATION, self.CAL_VALUE)
        # bus range 32V, gain /8, 12 bit adc (0x0D), continuous shunt+bus
        self._write(self.REG_CONFIG, (0x01 << 13) | (0x03 << 11) | (0x0D << 7) | (0x0D << 3) | 0x07)
        return True

    def read(self):
        self._write(self.REG_CALIBRATION, self.CAL_VALUE)
        volts = (self._read(self.REG_BUSVOLTAGE) >> 3) * 0.004
        current = self._read(self.REG_CURRENT)
        if current > 32767:
            current -= 65536
        charging = current >= 0
        if volts < 1.0:
            return Reading(None, None, charging, None)
        percent = max(0.0, min(100.0, (volts - 3.0) / 1.2 * 100))
        return Reading(percent, volts, charging, None)


DRIVERS = {d.key: d for d in (PiSugar, UPSLite, UPSHatC)}
AUTO_ORDER = ('pisugar', 'ups_lite', 'ups_hat_c')


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class BatteryCenter(plugins.Plugin):
    __author__ = '3b1rd'
    __version__ = '1.0.0'
    __license__ = 'GPL3'
    __description__ = 'Battery center: PiSugar 2/3, UPS Lite and UPS HAT (C) behind one setting, with an optional clock.'

    DEFAULT_DATETIME_POSITION = (0, 92)
    DEFAULT_DATETIME_FORMAT = '%H:%M %d-%m'
    ROTATION_SECONDS = 5
    LOW_SAMPLES = 3          # consecutive low readings before shutting down

    def __init__(self):
        self.driver = None
        self.reading = None
        self._stop = threading.Event()
        self._thread = None
        self._shutting_down = False
        self._low = 0
        self._ui = None
        self._rot = 0
        self._next_rot = 0
        self._warned = set()

    # -- options -------------------------------------------------------------
    def _opt(self, name, default):
        return self.options.get(name, default)

    def on_loaded(self):
        ups = str(self._opt('ups', 'pisugar')).strip().lower()
        if ups not in DRIVERS and ups != 'auto':
            logging.warning("%s unknown ups %r, using 'auto' (choose: pisugar, ups_lite, ups_hat_c, auto)", TAG, ups)
            ups = 'auto'
        self.ups = ups
        self.interval = max(2, min(60, int(self._opt('interval', 5))))
        self.rotation = bool(self._opt('rotation', False))
        self.default_display = str(self._opt('default_display', 'percentage')).lower()
        if self.default_display == 'percent':
            self.default_display = 'percentage'
        if self.default_display not in ('percentage', 'voltage', 'temp'):
            self.default_display = 'percentage'
        self.lowpower_shutdown = bool(self._opt('lowpower_shutdown', True))
        self.lowpower_level = float(self._opt('lowpower_shutdown_level', 10))

        self.datetime_enabled = bool(self._opt('datetime_enabled', False))
        pos = self._opt('datetime_position', self.DEFAULT_DATETIME_POSITION)
        self.datetime_position = tuple(pos) if isinstance(pos, (list, tuple)) and len(pos) == 2 \
            else self.DEFAULT_DATETIME_POSITION
        fmt = self._opt('datetime_format', self.DEFAULT_DATETIME_FORMAT)
        self.datetime_format = fmt if isinstance(fmt, str) and fmt else self.DEFAULT_DATETIME_FORMAT

        self._stop.clear()
        self._thread = threading.Thread(target=self._poll, name='battery-center', daemon=True)
        self._thread.start()
        logging.info('%s loaded (ups=%s)', TAG, ups)

    def on_unload(self, ui):
        self._stop.set()
        with ui._lock:
            for key in ('bat', 'datetime'):
                if key in ui._state._state:
                    ui.remove_element(key)

    # -- polling thread ---------------------------------------------------------
    def _connect(self):
        """Open the bus and find the board. Returns a ready Driver or None."""
        try:
            import smbus
            bus = smbus.SMBus(int(self._opt('i2c_bus', 1)))
        except Exception as e:
            self._warn_once('bus', '%s cannot open the I2C bus (%s). Enable I2C in raspi-config and install python3-smbus.', TAG, e)
            return None
        for key in (AUTO_ORDER if self.ups == 'auto' else (self.ups,)):
            drv = DRIVERS[key](bus, self.options)
            try:
                if drv.probe():
                    return drv
            except Exception as e:
                logging.debug('%s probe %s failed: %s', TAG, key, e)
        self._warn_once('absent', '%s no %s found on the I2C bus, will keep looking', TAG,
                        'battery board' if self.ups == 'auto' else DRIVERS[self.ups].label)
        return None

    def _warn_once(self, key, msg, *args):
        if key in self._warned:
            logging.debug(msg, *args)
        else:
            self._warned.add(key)
            logging.warning(msg, *args)

    def _poll(self):
        backoff = 5
        fails = 0
        while not self._stop.is_set():
            wait = self.interval
            try:
                if self.driver is None:
                    self.driver = self._connect()
                    if self.driver is None:
                        wait = backoff
                        backoff = min(backoff * 2, 60)
                    else:
                        backoff = 5
                        self._warned.clear()
                        logging.info('%s %s ready%s', TAG, self.driver.model or self.driver.label,
                                     (' fw ' + self.driver.version) if self.driver.version else '')
                if self.driver is not None:
                    self.reading = self.driver.read()
                    if fails:
                        logging.info('%s reading restored', TAG)
                    fails = 0
                    self._check_low(self.reading)
            except Exception as e:
                fails += 1
                if fails == 1:
                    logging.warning('%s read error: %s', TAG, e)
                else:
                    logging.debug('%s read error: %s', TAG, e)
                if fails >= 3:
                    self.reading = None            # show "--" instead of a stale value
                if fails >= 5:
                    self.driver = None             # re-detect (board re-plugged, bus glitch)
            self._stop.wait(wait)

    def _check_low(self, r):
        if not self.lowpower_shutdown or r.percent is None or r.charging or self._shutting_down:
            self._low = 0
            return
        self._low = self._low + 1 if r.percent < self.lowpower_level else 0
        if self._low < self.LOW_SAMPLES:
            return
        self._shutting_down = True
        logging.warning('%s battery at %.0f%% (limit %.0f%%), shutting down', TAG, r.percent, self.lowpower_level)
        notify.send('Battery at %.0f%%, shutting down (threshold %.0f%%).' % (r.percent, self.lowpower_level),
                    title='battery-center')
        try:
            self.driver.cutoff()
        except Exception as e:
            logging.warning('%s hardware cutoff failed: %s', TAG, e)
        pwnagotchi.shutdown()

    # -- UI --------------------------------------------------------------------------
    def on_ui_setup(self, ui):
        self._ui = ui
        fg = getattr(ui, '_fg_color', BLACK)         # follows ui.invert
        pos = self._opt('position', None)
        if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
            pos = (ui.width() / 2 + 15, 0)           # same spot for every board
        ui.add_element('bat', LabeledValue(color=fg, label='BAT', value='--%', position=tuple(pos),
                                           label_font=fonts.Bold, text_font=fonts.Medium))
        if self.datetime_enabled:
            ui.add_element('datetime', LabeledValue(color=fg, label='', value='--:--',
                                                    position=self.datetime_position,
                                                    label_font=fonts.Small, text_font=fonts.Small))

    @staticmethod
    def _fmt(kind, r):
        if kind == 'voltage':
            return '--V' if r is None or r.voltage is None else '%.2fV' % r.voltage
        if kind == 'temp':
            return '--°C' if r is None or r.temp is None else '%d°C' % r.temp
        return '--%' if r is None or r.percent is None else '%d%%' % round(r.percent)

    def _kinds(self, r):
        kinds = ['percentage']
        if r is not None and r.voltage is not None:
            kinds.append('voltage')
        if r is not None and r.temp is not None:
            kinds.append('temp')
        return kinds

    def on_ui_update(self, ui):
        r = self.reading
        if 'bat' in ui._state._state:
            ui._state._state['bat'].label = 'CHG' if (r is not None and r.charging) else 'BAT'
            if self.rotation:
                now = time.time()
                if now > self._next_rot:
                    self._rot += 1
                    self._next_rot = now + self.ROTATION_SECONDS
                kinds = self._kinds(r)
                kind = kinds[self._rot % len(kinds)]
            else:
                kind = self.default_display
            ui.set('bat', self._fmt(kind, r))

        if self.datetime_enabled and 'datetime' in ui._state._state:
            try:
                text = time.strftime(self.datetime_format)
            except (ValueError, TypeError):
                logging.warning('%s invalid datetime_format %r, using the default', TAG, self.datetime_format)
                self.datetime_format = self.DEFAULT_DATETIME_FORMAT
                text = time.strftime(self.datetime_format)
            ui.set('datetime', text)

    # -- web ---------------------------------------------------------------------------
    def on_webhook(self, path, request):
        from flask import abort, render_template_string
        if request.method != 'GET' or (path and path != '/'):
            abort(404)
        drv, r = self.driver, self.reading
        rows = [('Board', (drv.model or drv.label) if drv else 'not found (%s)' % self.ups),
                ('Firmware', (drv.version if drv and drv.version else '-')),
                ('Battery', self._fmt('percentage', r)),
                ('Voltage', self._fmt('voltage', r)),
                ('Temperature', self._fmt('temp', r)),
                ('Charging', '-' if r is None or r.charging is None else ('yes' if r.charging else 'no'))]
        return render_template_string(
            '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Battery center</title><style>'
            'body{font-family:sans-serif;margin:20px}table{border-collapse:collapse;min-width:280px}'
            'th,td{border:1px solid #888;padding:8px;text-align:left}</style></head><body>'
            '<h1>Battery center</h1><table>'
            '{% for k, v in rows %}<tr><th>{{ k }}</th><td>{{ v }}</td></tr>{% endfor %}'
            '</table></body></html>', rows=rows)
