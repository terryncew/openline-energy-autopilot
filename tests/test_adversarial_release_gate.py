"""Independent release-gate adversarial tests for the public-source release.

These cover the founder-ordered attack surface beyond the bundled suite:
authorization double-gate through the real CLI and real HTTP transport,
protective OFF under an exhausted ON budget, real transport timeouts and
redirect refusal, restart recovery from a crafted pending effect, freshness
re-checks (SOC / tariff / owner policy) before a command, minimum-dwell
blocking of a non-exempt re-toggle, meter rollback, and unplug behaviour.

No test here touches real hardware. The CLI tests use a local fake
Home Assistant HTTP server on 127.0.0.1 and a fake token.
"""
import json, os, subprocess, sys, tempfile, threading, time, unittest
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from autopilot.core import Autopilot, Store, load_config
from autopilot.hass import HomeAssistant, HassError
from autopilot.planning import TariffSlot

T0 = datetime(2026, 11, 4, 17, 0, tzinfo=timezone.utc)


def tariff():
    return [TariffSlot(T0 + timedelta(minutes=15 * i), T0 + timedelta(minutes=15 * (i + 1)),
                       0.50 if i < 8 else .10) for i in range(24)]


def write_tariff(path, slots):
    with open(path, 'w') as f:
        f.write('start,end,usd_per_kwh\n')
        for s in slots:
            f.write(f'{s.start.isoformat()},{s.end.isoformat()},{s.usd_kwh}\n')


class FakeHass:
    def __init__(self):
        self.values = {'switch.ev_charger': 'off', 'binary_sensor.ev_plugged': 'on',
                       'sensor.ev_soc': '20', 'sensor.ev_meter': '100',
                       'input_boolean.ev_pause': 'off'}
        self.commands = []

    def state(self, eid):
        if eid not in self.values:
            raise HassError('missing state')
        return {'entity_id': eid, 'state': self.values[eid]}

    def switch(self, eid, on):
        self.values[eid] = 'on' if on else 'off'
        self.commands.append((eid, on))


def config():
    return {'home_assistant_url': 'http://localhost:8123', 'charger_switch': 'switch.ev_charger',
            'plugged_sensor': 'binary_sensor.ev_plugged', 'soc_sensor': 'sensor.ev_soc',
            'energy_meter_sensor': 'sensor.ev_meter', 'pause_entity': 'input_boolean.ev_pause',
            'battery_kwh': 20, 'charge_power_kw': 4, 'target_soc_percent': 50,
            'efficiency': .9, 'minimum_dwell_minutes': 0, 'max_actions_per_day': 24,
            'owner_authorized': True, 'departure_local': '23:00', 'timezone': 'UTC',
            'tariff_csv': 'path.csv'}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.h = FakeHass()
        self.cfg = config()
        self.store = Store(Path(self.tmp.name) / 'state.json')
        self.cfg['tariff_csv'] = str(Path(self.tmp.name) / 'tariff.csv')
        write_tariff(self.cfg['tariff_csv'], tariff())
        self.a = Autopilot(self.cfg, self.h, self.store)


class ProtectiveOffTests(Base):
    def test_off_permitted_when_on_budget_exhausted(self):
        self.a.tick(T0, live=False)  # creates session, switch already off
        data = self.store.load()
        data['actions_today'] = {'2026-11-04': 24}
        self.store.save(data)
        self.h.values['switch.ev_charger'] = 'on'
        self.h.values['sensor.ev_soc'] = '50'  # target met -> desired off
        x = self.a.tick(T0 + timedelta(minutes=5), live=True)
        self.assertEqual(x['action'], 'charger_off')
        self.assertEqual(self.h.commands, [('switch.ev_charger', False)])

    def test_unplug_idles_and_clears_last_command(self):
        self.a.tick(T0 + timedelta(hours=2), live=True)
        self.assertEqual(self.h.commands, [('switch.ev_charger', True)])
        self.h.values['binary_sensor.ev_plugged'] = 'off'
        x = self.a.tick(T0 + timedelta(hours=2, minutes=5), live=True)
        self.assertEqual(x['status'], 'IDLE')
        self.assertEqual(len(self.h.commands), 1)
        self.assertIsNone(self.store.load()['last_command'])

    def test_meter_rollback_holds_without_command(self):
        self.a.tick(T0, live=False)
        self.h.values['sensor.ev_meter'] = '90'
        x = self.a.tick(T0 + timedelta(minutes=5), live=True)
        self.assertEqual(x['status'], 'HOLD')
        self.assertEqual(x['reason'], 'energy_meter_rolled_back')
        self.assertEqual(self.h.commands, [])

    def test_dwell_blocks_non_exempt_retoggle(self):
        self.cfg['minimum_dwell_minutes'] = 10
        self.a.tick(T0 + timedelta(hours=2), live=True)
        self.assertEqual(self.h.commands, [('switch.ev_charger', True)])
        moved = [TariffSlot(s.start, s.end, .90 if s.start == T0 + timedelta(hours=2) else s.usd_kwh)
                 for s in tariff()]
        write_tariff(self.cfg['tariff_csv'], moved)
        x = self.a.tick(T0 + timedelta(hours=2, minutes=5), live=True)
        self.assertEqual(x['status'], 'DWELL')
        self.assertEqual(len(self.h.commands), 1)
        self.assertEqual(self.h.values['switch.ev_charger'], 'on')

    def test_pause_while_on_stops_automation_but_leaves_switch(self):
        # Documented semantic under test: pause stops automation decisions; it
        # does NOT itself switch the charger off. Manual stop via HA remains
        # available. Asserted here so the behaviour cannot change silently.
        self.a.tick(T0 + timedelta(hours=2), live=True)
        self.h.values['input_boolean.ev_pause'] = 'on'
        x = self.a.tick(T0 + timedelta(hours=2, minutes=5), live=True)
        self.assertEqual(x['status'], 'PAUSED')
        self.assertEqual(len(self.h.commands), 1)
        self.assertEqual(self.h.values['switch.ev_charger'], 'on')


class RestartRecoveryTests(Base):
    def _craft_pending(self, switch_state, desired):
        data = {'session': None, 'last_command': None, 'actions_today': {},
                'paused': False, 'prev_receipt': '', 'receipt_anchor': '',
                'receipt_archives': [],
                'pending_effect': {'at': '2026-11-04T19:00:00+00:00', 'desired': desired,
                                   'session_start': '2026-11-04T17:00:00+00:00'}}
        self.store.save(data)
        self.h.values['switch.ev_charger'] = switch_state

    def test_restart_recovers_matching_pending_without_new_command(self):
        self._craft_pending('on', True)
        restarted = Autopilot(self.cfg, self.h, self.store)
        x = restarted.tick(T0 + timedelta(hours=2, minutes=5), live=True)
        self.assertEqual(x['status'], 'RECOVERED')
        self.assertEqual(self.h.commands, [])

    def test_restart_holds_on_mismatched_pending_without_retry(self):
        self._craft_pending('off', True)
        restarted = Autopilot(self.cfg, self.h, self.store)
        x = restarted.tick(T0 + timedelta(hours=2, minutes=5), live=True)
        self.assertEqual(x['status'], 'HOLD')
        self.assertEqual(x['reason'], 'unresolved_pending_hardware_effect')
        self.assertEqual(self.h.commands, [])


class FreshnessTests(Base):
    def _price_fake(self):
        h = FakeHass()
        h.values['sensor.ev_price'] = '0'
        h.reads = [0]

        def state(eid):
            if eid == 'sensor.ev_price':
                h.reads[0] += 1
                prices = tariff() if h.reads[0] == 1 else [
                    TariffSlot(s.start, s.end, .99) for s in tariff()]
                return {'entity_id': eid, 'state': '0',
                        'attributes': {'prices': [{'start': s.start.isoformat(),
                                                   'end': s.end.isoformat(),
                                                   'usd_per_kwh': s.usd_kwh}
                                                  for s in prices]}}
            return FakeHass.state(h, eid)
        h.state = state
        return h

    def test_tariff_change_before_command_holds(self):
        h = self._price_fake()
        cfg = config()
        cfg['price_forecast_entity'] = 'sensor.ev_price'
        cfg.pop('tariff_csv')
        a = Autopilot(cfg, h, self.store)
        x = a.tick(T0 + timedelta(hours=2), live=True)
        self.assertEqual(x['status'], 'HOLD')
        self.assertEqual(h.commands, [])

    def test_soc_change_before_command_holds(self):
        h = FakeHass()
        h.soc_reads = [0]

        def state(eid):
            if eid == 'sensor.ev_soc':
                h.soc_reads[0] += 1
                return {'entity_id': eid,
                        'state': '20' if h.soc_reads[0] == 1 else '21'}
            return FakeHass.state(h, eid)
        h.state = state
        a = Autopilot(self.cfg, h, self.store)
        x = a.tick(T0 + timedelta(hours=2), live=True)
        self.assertEqual(x['status'], 'HOLD')
        self.assertEqual(h.commands, [])

    def test_owner_revocation_between_plan_and_command_holds(self):
        cfg_path = Path(self.tmp.name) / 'config.json'
        raw = config()
        raw['tariff_csv'] = self.cfg['tariff_csv']
        cfg_path.write_text(json.dumps(raw))
        cfg = load_config(cfg_path)
        a = Autopilot(cfg, self.h, self.store, policy_source=str(cfg_path))
        raw['owner_authorized'] = False  # owner revokes before the command
        cfg_path.write_text(json.dumps(raw))
        x = a.tick(T0 + timedelta(hours=2), live=True)
        self.assertEqual(x['status'], 'HOLD')
        self.assertEqual(self.h.commands, [])


class TransportTests(unittest.TestCase):
    def test_dead_port_and_slow_server_raise_hass_error(self):
        with self.assertRaises(HassError):
            HomeAssistant('http://127.0.0.1:9', 'faketoken123', timeout=1).state('sensor.x')

        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(2)
                self.send_response(200)
                self.end_headers()
            def log_message(self, *args):
                pass
        srv = ThreadingHTTPServer(('127.0.0.1', 0), Slow)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(HassError):
                HomeAssistant(f'http://127.0.0.1:{srv.server_address[1]}',
                              'faketoken123', timeout=0.5).state('sensor.x')
        finally:
            srv.shutdown()
            srv.server_close()

    def test_redirect_refused_and_target_never_requested(self):
        seen = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(unquote(self.path))
                if self.path.endswith('sensor.ev_soc'):
                    self.send_response(302)
                    self.send_header('Location', '/api/states/switch.evil')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"entity_id":"switch.evil","state":"on"}')
            def log_message(self, *args):
                pass
        srv = ThreadingHTTPServer(('127.0.0.1', 0), Redirect)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(HassError):
                HomeAssistant(f'http://127.0.0.1:{srv.server_address[1]}',
                              'faketoken123').state('sensor.ev_soc')
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertNotIn('/api/states/switch.evil', seen)


class FakeHAServer:
    """Minimal local HA-compatible HTTP server; records POST service calls."""

    def __init__(self):
        self.states = {'switch.ev_charger': 'off', 'binary_sensor.ev_plugged': 'on',
                       'sensor.ev_soc': '20', 'sensor.ev_meter': '100',
                       'input_boolean.ev_pause': 'off'}
        self.posts = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                eid = unquote(self.path.rsplit('/api/states/', 1)[-1])
                if eid in outer.states:
                    body = json.dumps({'entity_id': eid, 'state': outer.states[eid]}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                payload = json.loads(self.rfile.read(length) or b'{}')
                outer.posts.append((self.path, payload))
                if 'turn_on' in self.path:
                    outer.states['switch.ev_charger'] = 'on'
                elif 'turn_off' in self.path:
                    outer.states['switch.ev_charger'] = 'off'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *args):
                pass
        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.srv.server_address[1]

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class CliGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.srv = FakeHAServer()
        self.addCleanup(self.srv.stop)
        self.root = Path(__file__).resolve().parents[1]
        self.dir = Path(self.tmp.name)
        write_tariff(self.dir / 'tariff.csv', tariff())
        self.cfg_path = self.dir / 'config.json'
        self.state_path = self.dir / 'state.json'
        self.env = dict(os.environ, HA_TOKEN='faketoken123')

    def _write_config(self, authorized):
        cfg = {'home_assistant_url': f'http://127.0.0.1:{self.srv.port}',
               'charger_switch': 'switch.ev_charger',
               'plugged_sensor': 'binary_sensor.ev_plugged',
               'soc_sensor': 'sensor.ev_soc',
               'energy_meter_sensor': 'sensor.ev_meter',
               'pause_entity': 'input_boolean.ev_pause',
               'battery_kwh': 250, 'charge_power_kw': 0.2, 'target_soc_percent': 95,
               'efficiency': .9, 'minimum_dwell_minutes': 0, 'max_actions_per_day': 24,
               'owner_authorized': authorized, 'departure_local': '23:00',
               'timezone': 'UTC', 'tariff_csv': str(self.dir / 'tariff.csv')}
        self.cfg_path.write_text(json.dumps(cfg))

    def _run(self, *args):
        return subprocess.run([sys.executable, 'run.py', *args,
                               '--config', str(self.cfg_path),
                               '--state', str(self.state_path)],
                              cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_default_cli_never_posts_even_when_authorized(self):
        self._write_config(True)
        r = self._run('once')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.posts, [])

    def test_live_without_authorization_never_posts(self):
        self._write_config(False)
        r = self._run('once', '--live')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.posts, [])

    def test_live_with_authorization_posts_exactly_one_command(self):
        self._write_config(True)
        r = self._run('once', '--live')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.srv.posts), 1)
        self.assertEqual(self.srv.posts[0][0], '/api/services/switch/turn_on')
        self.assertEqual(self.srv.posts[0][1], {'entity_id': 'switch.ev_charger'})

    def test_cli_pause_blocks_later_live_tick(self):
        self._write_config(True)
        r = self._run('pause')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run('once', '--live')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('PAUSED', r.stdout)
        self.assertEqual(self.srv.posts, [])


if __name__ == '__main__':
    unittest.main()
