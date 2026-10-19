"""Turbofan engine test cell telemetry for InfluxDB 3 (line protocol over HTTP).

At start, the engine model computes one complete test run (about 408 s): an automated start, four mission cycles
(takeoff, stepped max-continuous power, snap transients, flight idle), cooldown and shutdown, with a fan imbalance
that grows over the run. The run is then written to InfluxDB 3 in real time, stamped with the current time, in a loop:

  engine_perf  100 Hz  spool speeds, EGT, fuel flow, thrust, pressures, temperatures, oil, test phase
  engine_vib   5 kHz   4 case-mounted accelerometers [g], driven by the shaft speeds
  test_events  sparse  test phase changes, light-off, fuel cutoff, limit exceedances
"""
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request

import numpy as np

URL = os.environ.get('INFLUX_URL', 'http://localhost:8181')
DB = os.environ.get('INFLUX_DB', 'engine_testcell')
TOKEN = os.environ.get('INFLUX_TOKEN', '')
RETENTION = os.environ.get('RETENTION_PERIOD', '15m')  # data older than this is deleted by InfluxDB
FLUSH_S = float(os.environ.get('FLUSH_INTERVAL_S', '0.1'))
ENGINE = os.environ.get('ENGINE_ID', 'ESN-731042')
CELL = os.environ.get('TEST_CELL', 'TC-2')
SEED = 7

PERF_HZ = 100
VIB_HZ = 5000
VIB_PER_PERF = VIB_HZ // PERF_HZ
PERF_DT_NS = 1_000_000_000 // PERF_HZ
VIB_DT_NS = 1_000_000_000 // VIB_HZ

rng = np.random.default_rng(SEED)

TAGS = f'engine_id={ENGINE},test_cell={CELL}'

# Engine constants
N1_RPM_100 = 4800.0     # fan / LP spool at 100 %
N2_RPM_100 = 14500.0    # core / HP spool at 100 %
FAN_BLADES = 22
EGT_LIMIT_C = 920.0
VIB_LIMIT_G = 4.0
FAN_IMBALANCE_RATE = 0.002  # first fan vibration limit alarm about 278 s into the run

# Scripted test sequence: (phase name, duration s, power-lever angle target deg)
MISSION_CYCLE = [
    ('ACCEL_TO_TAKEOFF', 5, 75),
    ('TAKEOFF', 20, 75),
    ('MAX_CONTINUOUS', 30, 'steps'),      # stepped power settings
    ('TRANSIENT_CHECKS', 32, 'transients'),
    ('FLIGHT_IDLE', 4, 24),
]
SEQUENCE = [
    ('PRE_START', 2, 0),
    ('START', 22, None),          # starter, light-off
    ('GROUND_IDLE', 4, 18),
    *MISSION_CYCLE, *MISSION_CYCLE, *MISSION_CYCLE, *MISSION_CYCLE,
    ('COOLDOWN', 6, 18),
    ('SHUTDOWN', 10, 0),
]


def lp_escape(s):
    return s.replace(' ', '\\ ').replace(',', '\\,').replace('=', '\\=')


class Engine:
    def __init__(self):
        self.n1 = 0.0   # %
        self.n2 = 0.0   # %
        self.egt = 25.0
        self.t_oil = 30.0
        self.lit = False
        self.pla = 0.0
        self.phase_i = 0
        self.phase_t = 0.0
        self.finished = False
        self.imbalance = 0.15    # g at 1xN1 per 100 % N1
        self.ph1 = self.ph2 = 0.0  # shaft phases (rad)
        self.events = []
        self.limit_state = {}
        self.ambient_c = 15.0 + rng.normal(0, 2)

    @property
    def phase(self):
        return SEQUENCE[self.phase_i][0]

    def event(self, row, kind, msg, severity='info'):
        self.events.append((row, kind, msg, severity))

    def next_phase(self, row):
        self.phase_i = (self.phase_i + 1) % len(SEQUENCE)
        self.phase_t = 0.0
        if self.phase_i == 0:
            self.finished = True
            return
        self.event(row, 'phase', self.phase)

    def pla_target(self):
        name, dur, tgt = SEQUENCE[self.phase_i]
        if tgt == 'transients':
            # snap accel / decel pairs (bodie checks)
            k = int(self.phase_t // 8) % 4
            return [38, 75, 44, 72][k]
        if tgt == 'steps':
            k = int(self.phase_t // 6) % 5
            return [66, 58, 73, 54, 62][k]
        if name == 'START':
            return 18 if self.phase_t > 16 else 0
        return tgt

    def step(self, dt, row):
        self.phase_t += dt
        if self.phase_t >= SEQUENCE[self.phase_i][1]:
            self.next_phase(row)
            if self.finished:
                return

        # power lever: rate limited
        tgt = self.pla_target()
        self.pla += max(-60 * dt, min(60 * dt, tgt - self.pla))

        # core speed target from PLA (or starter during START)
        if self.phase == 'START':
            starter = min(1.0, self.phase_t / 4.0)
            n2_tgt = 25.0 * starter if self.phase_t < 9 else 61.0
            if not self.lit and self.phase_t >= 9:
                self.lit = True
                self.event(row, 'light_off', 'combustor light-off')
        elif self.phase in ('SHUTDOWN', 'PRE_START') or not self.lit:
            n2_tgt = 0.0
            if self.lit and self.phase == 'SHUTDOWN':
                self.lit = False
                self.event(row, 'fuel_cutoff', 'fuel shutoff valve closed')
        else:
            n2_tgt = 61.0 + (self.pla - 18) / (80 - 18) * (101.5 - 61.0)
        # spool dynamics: faster accel than decel, slower at low speed
        tau = (1.2 if n2_tgt > self.n2 else 1.8) * (1.0 + 2.0 * max(0.0, (60 - self.n2) / 60))
        if not self.lit:
            tau = 6.0 if self.phase != 'START' else 2.5
        self.n2 += (n2_tgt - self.n2) * min(1.0, dt / tau)
        # LP spool follows core with extra lag
        if self.n2 < 20:
            n1_tgt = 0.0
        elif self.n2 < 61:
            n1_tgt = 20.0 * (self.n2 - 20) / 41
        else:
            n1_tgt = 20.0 + 80.0 * ((self.n2 - 61) / 39) ** 1.4
        self.n1 += (n1_tgt - self.n1) * min(1.0, dt / 0.9)

        # EGT: light-off overshoot, follows core power
        if self.lit:
            egt_tgt = self.ambient_c + 380 + 3.55 * max(0, self.n2 - 60) ** 1.35
            if self.phase == 'START':
                egt_tgt += 420 * math.exp(-max(0, self.phase_t - 9) / 3.0)  # light-off peak
            accel = max(0.0, n2_tgt - self.n2)
            egt_tgt += 3.5 * accel
        else:
            egt_tgt = self.ambient_c + 40 * self.n2 / 25
        self.egt += (egt_tgt - self.egt) * min(1.0, dt / 2.2)
        oil_tgt = self.ambient_c + 20 + 0.75 * self.n2
        self.t_oil += (oil_tgt - self.t_oil) * min(1.0, dt / 40.0)

        # fan imbalance grows at high fan speed
        if self.n1 > 50:
            self.imbalance += FAN_IMBALANCE_RATE * dt * (self.n1 / 100) ** 2 * 10

        self.check_limits(row)

    def check_limits(self, row):
        def edge(key, cond, msg):
            if cond and not self.limit_state.get(key):
                self.event(row, 'limit_exceeded', msg, 'alarm')
            elif not cond and self.limit_state.get(key):
                self.event(row, 'limit_cleared', key, 'info')
            self.limit_state[key] = cond
        edge('EGT', self.egt > EGT_LIMIT_C, f'EGT above {EGT_LIMIT_C:.0f} C redline')
        edge('FAN_VIB', self.imbalance * (self.n1 / 100) ** 2 > VIB_LIMIT_G * 0.6, '1xN1 fan vibration above limit')

    def perf_fields(self):
        n1, n2 = self.n1, self.n2
        n = lambda s: rng.normal(0, s)
        thrust = 0.0 if not self.lit else 128.0 * (n1 / 100) ** 2.4                       # kN
        fuel = 0.0 if not self.lit else 260 + 7400 * (n2 / 100) ** 3.2                     # kg/h
        p3 = 101.3 * (1 + 29 * (n2 / 100) ** 3.0)                                          # kPa (HPC exit)
        t3 = self.ambient_c + 20 + 520 * (n2 / 100) ** 2.2                                 # C
        return {
            'pla_deg': self.pla,
            'n1_pct': n1 + n(0.03), 'n2_pct': n2 + n(0.03),
            'n1_rpm': n1 / 100 * N1_RPM_100, 'n2_rpm': n2 / 100 * N2_RPM_100,
            'egt_c': self.egt + n(0.8), 'egt_margin_c': EGT_LIMIT_C - self.egt,
            'fuel_flow_kgh': fuel * (1 + n(0.004)),
            'thrust_kn': thrust * (1 + n(0.003)),
            'p3_kpa': p3 + n(0.5), 't3_c': t3 + n(0.4),
            'oil_press_kpa': 40 + 4.2 * n2 + n(1.2), 'oil_temp_c': self.t_oil + n(0.1),
            'inlet_temp_c': self.ambient_c + n(0.05),
        }

    def vib_block(self, n, dt):
        """n samples of 4-channel vibration [g] with continuous shaft phase."""
        f1 = self.n1 / 100 * N1_RPM_100 / 60.0   # Hz
        f2 = self.n2 / 100 * N2_RPM_100 / 60.0
        k = np.arange(1, n + 1)
        ph1 = self.ph1 + 2 * np.pi * f1 * dt * k
        ph2 = self.ph2 + 2 * np.pi * f2 * dt * k
        self.ph1 = float(ph1[-1] % (2 * np.pi))
        self.ph2 = float(ph2[-1] % (2 * np.pi))
        s1, s2 = (self.n1 / 100) ** 2, (self.n2 / 100) ** 2
        nyq = 0.5 / dt
        fan_bp = FAN_BLADES * f1
        bp = 0.35 * s1 * np.sin(FAN_BLADES * ph1) if fan_bp < nyq * 0.95 else 0.0
        # broadband floor kept well below the shaft orders so they stand out as lines in a spectrogram
        combustion = rng.normal(0, 0.02 + 0.06 * s2, n)
        fan = (self.imbalance * s1 * np.sin(ph1) + 0.05 * s1 * np.sin(2 * ph1 + 0.7) + bp
               + 0.3 * combustion * 0.3 + rng.normal(0, 0.02, n))
        core = (0.25 * s2 * np.sin(ph2 + 0.3) + 0.08 * s2 * np.sin(2 * ph2) + 0.05 * s2 * np.sin(3 * ph2 + 1.0)
                + 0.03 * s2 * np.sin(4 * ph2 + 2.1) + 0.04 * s1 * np.sin(ph1) + 0.4 * bp
                + combustion * 0.6 + rng.normal(0, 0.01, n))
        agb = 0.12 * s2 * np.sin(ph2 * 1.37) + 0.06 * s2 * np.sin(ph2 * 3.1) + rng.normal(0, 0.03 + 0.05 * s2, n)
        trf = 0.18 * s1 * np.sin(ph1 + 1.1) + 0.15 * s2 * np.sin(ph2 + 2.0) + combustion
        return np.column_stack((fan, core, agb, trf))


def record_run():
    """Runs the engine model through one complete test run. Returns per-row perf lines, vibration and events."""
    eng = Engine()
    eng.event(0, 'phase', eng.phase)
    eng.event(0, 'fault_injected', 'fan imbalance growth', 'warning')
    perf, vib, events = [], [], {}
    dt = 1.0 / PERF_HZ
    row = 0
    while True:
        eng.step(dt, row)
        if eng.finished:
            break
        f = eng.perf_fields()
        vals = ','.join(f'{k}={v:.4f}' for k, v in f.items())
        perf.append(f'{vals},phase="{eng.phase}"')
        vib.append(eng.vib_block(VIB_PER_PERF, 1.0 / VIB_HZ))
        for r, kind, msg, sev in eng.events:
            while r in events:  # two events in the same 10 ms slot: use the next slot
                r += 1
            events[r] = f'kind={lp_escape(kind)},severity={sev} message="{msg}"'
        eng.events.clear()
        row += 1
    return perf, np.vstack(vib), events


def request(path, body, method='POST', content_type='application/json'):
    req = urllib.request.Request(URL + path, data=body, method=method, headers={'Content-Type': content_type})
    if TOKEN:
        req.add_header('Authorization', f'Bearer {TOKEN}')
    with urllib.request.urlopen(req, timeout=10) as r:
        r.read()


def wait_for_db():
    for _ in range(120):
        try:
            urllib.request.urlopen(f'{URL}/health', timeout=2).read()
            return
        except Exception:
            time.sleep(1)
    sys.exit('InfluxDB not reachable at ' + URL)


def configure_database():
    """Creates the database with a retention period, or applies it to an existing one."""
    body = json.dumps({'db': DB, 'retention_period': RETENTION}).encode()
    for method in ('POST', 'PUT'):  # POST creates; 409 = exists, then PUT updates the retention period
        try:
            request('/api/v3/configure/database', body, method)
            print(f'database {DB}: retention period {RETENTION}', flush=True)
            return
        except urllib.error.HTTPError as e:
            if not (method == 'POST' and e.code == 409):
                sys.exit(f'configuring database {DB} failed: HTTP {e.code} {e.read().decode()[:200]}')


def main():
    wait_for_db()
    configure_database()
    perf, vib, events = record_run()
    n = len(perf)
    print(f'recorded test run: {n / PERF_HZ:.1f} s, {n} performance rows, {len(vib)} vibration rows, '
          f'{len(events)} events', flush=True)

    vib_lines = [f'fan_case_g={a:.4f},core_case_g={b:.4f},agb_g={c:.4f},trf_g={d:.4f}' for a, b, c, d in vib.tolist()]
    t0 = time.time_ns() // PERF_DT_NS * PERF_DT_NS  # time of row 0 of the first run
    k = 0                                           # rows written since start, over all runs
    stats_t, stats_n = time.time(), 0
    print(f'streaming to {URL} db={DB}: engine_perf {PERF_HZ} Hz, engine_vib {VIB_HZ} Hz', flush=True)
    while True:
        now = time.time_ns()
        if now - (t0 + k * PERF_DT_NS) > 5_000_000_000:  # fell behind (InfluxDB was down): skip ahead
            k = (now - t0) // PERF_DT_NS
        lines = []
        while t0 + k * PERF_DT_NS <= now:
            t = t0 + k * PERF_DT_NS
            r = k % n
            lines.append(f'engine_perf,{TAGS} {perf[r]} {t}')
            base = t - PERF_DT_NS
            for j in range(VIB_PER_PERF):
                lines.append(f'engine_vib,{TAGS} {vib_lines[r * VIB_PER_PERF + j]} {base + (j + 1) * VIB_DT_NS}')
            if r in events:
                lines.append(f'test_events,{TAGS},{events[r]} {t}')
            k += 1
        if lines:
            try:
                request(f'/api/v3/write_lp?db={DB}&precision=nanosecond&no_sync=true', '\n'.join(lines).encode(),
                        content_type='text/plain; charset=utf-8')
                stats_n += len(lines)
            except (urllib.error.URLError, OSError) as e:
                print('write failed:', e, flush=True)
        if time.time() - stats_t >= 60:
            print(f'{stats_n / (time.time() - stats_t):,.0f} rows/s, run position {(k % n) / PERF_HZ:.1f} s',
                  flush=True)
            stats_t, stats_n = time.time(), 0
        time.sleep(max(0.0, FLUSH_S - (time.time_ns() - now) / 1e9))


if __name__ == '__main__':
    main()
