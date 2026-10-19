# InfluxDB 3 real-time dashboard for an engine test cell

A Dashtera example: a jet engine test cell monitored live from InfluxDB 3. A simulated turbofan runs an automated test
program around the clock and streams about 5,100 rows per second into InfluxDB 3: 100 Hz performance data (spool
speeds, EGT, thrust, fuel flow, pressures, oil), 5 kHz vibration from four case-mounted accelerometers, and test
events. The run carries a growing fan imbalance, so fan vibration climbs until the limit alarm fires.

https://github.com/user-attachments/assets/812883dc-7969-4578-b2ad-cf32a4063132

This repository runs InfluxDB 3 Core and the data player on your own machine with Docker Compose, and connects them to
[Dashtera](https://dashtera.com/) through the Dashtera gateway. Then build your own dashboard from it. Below is the
one we built.

## Requirements

- A Dashtera account. You can use the free trial for this: [start at dashtera.com](https://dashtera.com/).
- Docker (Docker Desktop on Windows and macOS, Docker Engine on Linux).

## Get the data into Dashtera

1. **Clone this repository:**

   ```sh
   git clone https://github.com/dashtera/dashtera-example-influxdb3-automation.git
   cd dashtera-example-influxdb3-automation
   ```

2. **Create a gateway** as described in the [Dashtera documentation](https://docs.dashtera.com/), and put its
   Gateway ID and Secret Key in `gateway/config/config.toml`.
3. **Start everything:**

   ```sh
   docker compose up -d
   ```

   The player starts writing the test run into InfluxDB 3 within a few seconds. The gateway connects to Dashtera, and
   a connection named **Engine test cell (InfluxDB 3)** appears under your gateway.

InfluxDB 3 is only reachable inside Docker, because the token in this repository is public.

To stop: `docker compose down`. To delete the stored data too: `docker compose down -v`.

## The data

**The test run.** About 408 s, played in a loop: an automated start (starter, light-off, ground idle), four mission
cycles (takeoff, stepped max-continuous power, snap accelerations and decelerations, flight idle), then cooldown and
shutdown. The fan imbalance grows over the run: the first fan vibration limit alarm comes at about 278 s, and there are
6 per run. The engine model is physically coupled: spool dynamics, EGT, fuel flow and thrust, with shaft-order
vibration synthesised from the actual shaft speeds.

The data is stamped with the current time as it's written. InfluxDB 3 keeps the last 15 minutes.

All rows have the tags `engine_id="ESN-731042"` and `test_cell="TC-2"`. Both are made up.

**`engine_perf`**, 100 Hz:

| Column | Unit | What |
|---|---|---|
| `n1_pct`, `n2_pct` | % | Fan (LP) and core (HP) spool speed |
| `n1_rpm`, `n2_rpm` | rpm | The same in rpm (100 % = 4,800 and 14,500 rpm) |
| `egt_c` | °C | Exhaust gas temperature (redline 920 °C) |
| `egt_margin_c` | °C | Margin to the EGT redline |
| `thrust_kn` | kN | Thrust |
| `fuel_flow_kgh` | kg/h | Fuel flow |
| `p3_kpa`, `t3_c` | kPa, °C | Compressor exit pressure and temperature |
| `oil_press_kpa`, `oil_temp_c` | kPa, °C | Oil pressure and temperature |
| `inlet_temp_c` | °C | Inlet air temperature |
| `pla_deg` | ° | Power lever angle |
| `phase` | text | Test phase: `PRE_START`, `START`, `GROUND_IDLE`, `ACCEL_TO_TAKEOFF`, `TAKEOFF`, `MAX_CONTINUOUS`, `TRANSIENT_CHECKS`, `FLIGHT_IDLE`, `COOLDOWN`, `SHUTDOWN` |

**`engine_vib`**, 5 kHz: `fan_case_g`, `core_case_g`, `agb_g` (accessory gearbox) and `trf_g` (turbine rear frame),
acceleration in g.

**`test_events`**, when something happens: tags `kind` (`phase`, `fault_injected`, `light_off`, `fuel_cutoff`,
`limit_exceeded`, `limit_cleared`) and `severity` (`info`, `warning`, `alarm`), and the text field `message`.

## Starter queries

Add a dataset from the **Engine test cell (InfluxDB 3)** connection with query type **Real-time monitoring**. In a
chart, map X to `time`.

Spool speeds and EGT, last 60 s:

```sql
SELECT time, n1_pct, n2_pct, egt_c FROM engine_perf WHERE time > now() - INTERVAL '60 seconds' ORDER BY time
```

Raw vibration, last 5 s:

```sql
SELECT time, fan_case_g, core_case_g, agb_g, trf_g FROM engine_vib WHERE time > now() - INTERVAL '5 seconds' ORDER BY time
```

Test events, last 10 minutes:

```sql
SELECT time, kind, severity, message FROM test_events WHERE time > now() - INTERVAL '10 minutes' ORDER BY time
```

## How we built ours

**Real-time datasets.** The InfluxDB 3 connector runs a real-time dataset's query once for the chart's time window,
then keeps polling with an added `time > <last row received>`. So every query only has to describe the window; the
connector fetches the new rows.

**A first load that is never empty.** Our time-series queries add one empty row dated inside the window to the real
data, inside a subquery with an outer `WHERE time <= now()`. The poll filter then applies to both parts, so a chart has
a time range from the first load, and polls stay incremental.

**Complete bins only.** Binned queries (RMS, averages) leave out the newest 1.5 s, so a bin is shown only once all of
its samples have arrived.

**Our datasets.** Seven real-time SQL queries:

Status bar: the newest row, for the gauges.

```sql
SELECT time, engine_id, phase, n1_pct, n2_pct, egt_c, egt_margin_c, thrust_kn, fuel_flow_kgh, oil_press_kpa, oil_temp_c FROM (SELECT CAST(now() - INTERVAL '14 seconds' AS TIMESTAMP) AS time, CAST(NULL AS VARCHAR) AS engine_id, CAST(NULL AS VARCHAR) AS phase, CAST(NULL AS DOUBLE) AS n1_pct, CAST(NULL AS DOUBLE) AS n2_pct, CAST(NULL AS DOUBLE) AS egt_c, CAST(NULL AS DOUBLE) AS egt_margin_c, CAST(NULL AS DOUBLE) AS thrust_kn, CAST(NULL AS DOUBLE) AS fuel_flow_kgh, CAST(NULL AS DOUBLE) AS oil_press_kpa, CAST(NULL AS DOUBLE) AS oil_temp_c UNION ALL SELECT time, engine_id, phase, n1_pct, n2_pct, egt_c, egt_margin_c, thrust_kn, fuel_flow_kgh, oil_press_kpa, oil_temp_c FROM engine_perf WHERE time > now() - INTERVAL '15 seconds') AS perf WHERE time <= now() ORDER BY time DESC LIMIT 1
```

Performance lanes: 100 Hz performance data for 60 s, with the test phase as a number for a step chart.

```sql
SELECT time, n1_pct, n2_pct, egt_c, egt_margin_c, thrust_kn, fuel_flow_kgh, p3_kpa, oil_press_kpa, oil_temp_c, phase, phase_no FROM (SELECT CAST(now() - INTERVAL '59 seconds' AS TIMESTAMP) AS time, CAST(NULL AS DOUBLE) AS n1_pct, CAST(NULL AS DOUBLE) AS n2_pct, CAST(NULL AS DOUBLE) AS egt_c, CAST(NULL AS DOUBLE) AS egt_margin_c, CAST(NULL AS DOUBLE) AS thrust_kn, CAST(NULL AS DOUBLE) AS fuel_flow_kgh, CAST(NULL AS DOUBLE) AS p3_kpa, CAST(NULL AS DOUBLE) AS oil_press_kpa, CAST(NULL AS DOUBLE) AS oil_temp_c, CAST(NULL AS VARCHAR) AS phase, CAST(NULL AS BIGINT) AS phase_no UNION ALL SELECT time, n1_pct, n2_pct, egt_c, egt_margin_c, thrust_kn, fuel_flow_kgh, p3_kpa, oil_press_kpa, oil_temp_c, phase, CASE phase WHEN 'PRE_START' THEN 0 WHEN 'START' THEN 1 WHEN 'GROUND_IDLE' THEN 2 WHEN 'ACCEL_TO_TAKEOFF' THEN 3 WHEN 'TAKEOFF' THEN 4 WHEN 'MAX_CONTINUOUS' THEN 5 WHEN 'TRANSIENT_CHECKS' THEN 6 WHEN 'FLIGHT_IDLE' THEN 7 WHEN 'COOLDOWN' THEN 8 WHEN 'SHUTDOWN' THEN 9 END AS phase_no FROM engine_perf WHERE time > now() - INTERVAL '60 seconds') AS perf WHERE time <= now() ORDER BY time
```

Raw vibration: 5 kHz for 5 s, for the raw lanes and the spectrogram.

```sql
SELECT time, fan_case_g, core_case_g, agb_g, trf_g FROM (SELECT CAST(now() - INTERVAL '4500 milliseconds' AS TIMESTAMP) AS time, CAST(NULL AS DOUBLE) AS fan_case_g, CAST(NULL AS DOUBLE) AS core_case_g, CAST(NULL AS DOUBLE) AS agb_g, CAST(NULL AS DOUBLE) AS trf_g UNION ALL SELECT time, fan_case_g, core_case_g, agb_g, trf_g FROM engine_vib WHERE time > now() - INTERVAL '5 seconds') AS vib WHERE time <= now() ORDER BY time
```

Vibration RMS: 100 ms RMS per sensor for 60 s. Each bin is labelled with its end time.

```sql
SELECT time, fan_rms_g, core_rms_g, agb_rms_g, trf_rms_g FROM (SELECT date_bin(INTERVAL '100 milliseconds', time) + INTERVAL '100 milliseconds' AS time, sqrt(avg(fan_case_g * fan_case_g)) AS fan_rms_g, sqrt(avg(core_case_g * core_case_g)) AS core_rms_g, sqrt(avg(agb_g * agb_g)) AS agb_rms_g, sqrt(avg(trf_g * trf_g)) AS trf_rms_g FROM (SELECT time, fan_case_g, core_case_g, agb_g, trf_g FROM engine_vib WHERE time > now() - INTERVAL '60 seconds' AND time < date_bin(INTERVAL '100 milliseconds', now() - INTERVAL '1500 milliseconds') ORDER BY time) AS raw GROUP BY 1 UNION ALL SELECT CAST(now() - INTERVAL '59 seconds' AS TIMESTAMP) AS time, CAST(NULL AS DOUBLE) AS fan_rms_g, CAST(NULL AS DOUBLE) AS core_rms_g, CAST(NULL AS DOUBLE) AS agb_rms_g, CAST(NULL AS DOUBLE) AS trf_rms_g WHERE NOT EXISTS (SELECT 1 FROM engine_vib WHERE time > now() - INTERVAL '60 seconds')) AS rms ORDER BY time
```

Event log: the test events, with the severity as a number for the Y axis.

```sql
SELECT time, severity_level, kind, severity, message FROM (SELECT CAST(now() - INTERVAL '59 seconds' AS TIMESTAMP) AS time, CAST(NULL AS BIGINT) AS severity_level, CAST(NULL AS VARCHAR) AS kind, CAST(NULL AS VARCHAR) AS severity, CAST(NULL AS VARCHAR) AS message UNION ALL SELECT time, CASE severity WHEN 'info' THEN 1 WHEN 'warning' THEN 2 WHEN 'alarm' THEN 3 END AS severity_level, kind, severity, message FROM test_events WHERE time > now() - INTERVAL '10 minutes') AS events WHERE time <= now() ORDER BY time
```

Operating map run: 250 ms averages of N1 and EGT with the test phase, over the last 4 minutes. `sample_time` is when
the sample was taken; `time` is when it was added, so the connector's polls keep picking up new bins.

```sql
SELECT * FROM (SELECT greatest(date_bin(INTERVAL '1 second', sample_time) + INTERVAL '1 second', CAST(now() - INTERVAL '10 seconds' AS TIMESTAMP)) AS time, sample_time, n1_pct, egt_c, phase_no, phase FROM (SELECT date_bin(INTERVAL '250 milliseconds', time) AS sample_time, avg(n1_pct) AS n1_pct, avg(egt_c) AS egt_c, max(CASE phase WHEN 'PRE_START' THEN 0 WHEN 'START' THEN 1 WHEN 'GROUND_IDLE' THEN 2 WHEN 'ACCEL_TO_TAKEOFF' THEN 3 WHEN 'TAKEOFF' THEN 4 WHEN 'MAX_CONTINUOUS' THEN 5 WHEN 'TRANSIENT_CHECKS' THEN 6 WHEN 'FLIGHT_IDLE' THEN 7 WHEN 'COOLDOWN' THEN 8 WHEN 'SHUTDOWN' THEN 9 END) AS phase_no, max(phase) AS phase FROM engine_perf WHERE time > now() - INTERVAL '240 seconds' AND time < date_bin(INTERVAL '1 second', now() - INTERVAL '1500 milliseconds') GROUP BY 1 UNION ALL SELECT CAST(now() - INTERVAL '10 seconds' AS TIMESTAMP) AS sample_time, CAST(NULL AS DOUBLE) AS n1_pct, CAST(NULL AS DOUBLE) AS egt_c, CAST(NULL AS BIGINT) AS phase_no, CAST(NULL AS VARCHAR) AS phase WHERE NOT EXISTS (SELECT 1 FROM engine_perf WHERE time > now() - INTERVAL '240 seconds')) AS bins) AS run WHERE time <= now() ORDER BY sample_time
```

Operating map trail: the last 20 s at 200 ms, recomputed once per second.

```sql
SELECT * FROM (SELECT date_bin(INTERVAL '1 second', now()) AS time, date_bin(INTERVAL '200 milliseconds', time) AS sample_time, avg(n1_pct) AS n1_pct, avg(egt_c) AS egt_c, avg(thrust_kn) AS thrust_kn FROM engine_perf WHERE time > now() - INTERVAL '20 seconds' AND time < date_bin(INTERVAL '200 milliseconds', now() - INTERVAL '1500 milliseconds') GROUP BY 2 UNION ALL SELECT date_bin(INTERVAL '1 second', now()) AS time, CAST(now() AS TIMESTAMP) AS sample_time, CAST(NULL AS DOUBLE) AS n1_pct, CAST(NULL AS DOUBLE) AS egt_c, CAST(NULL AS DOUBLE) AS thrust_kn WHERE NOT EXISTS (SELECT 1 FROM engine_perf WHERE time > now() - INTERVAL '20 seconds')) AS trail WHERE time <= now() ORDER BY sample_time
```

**Panels:**

- **Gauges** for N1, N2 and EGT, and **linear gauges** with coloured zones for thrust, fuel flow and EGT margin, all
  from the Status bar dataset.
- **Vibration spectrogram:** Dashtera's FFT function on the core-case vibration (1024 points, 5000 Hz sampling rate,
  Hann window, dB output) into a scrolling heatmap. The horizontal lines are shaft orders, and they move with engine
  speed.
- **Raw vibration:** the four accelerometers in stacked lanes, 5 s window.
- **Vibration RMS:** one line per sensor. The fan RMS climbs over the run until the limit alarm fires.
- **Spool speeds N1 / N2**, **EGT**, and **thrust and fuel flow** on separate left and right Y axes, 60 s windows.
- **Test phase + events:** a step series of the phase number, with event points by severity. Hovering a point shows its
  message.
- **Operating map: EGT vs N1 by test phase:** a point series coloured by phase number from a value lookup table, plus
  a point-line series for the 20 s trail.

**Synced cursors.** Hovering one time chart lines up the cursors on the others. The operating map syncs on each point's
`sample_time`, so hovering a point on the map moves the time charts to that moment.

## Ideas for your own version

**A 3D spectrogram.** Feed the same FFT into a scrolling 3D surface instead of a heatmap: frequency, time and amplitude
as a landscape.

**Fan vibration spectrum.** Run the FFT on `fan_case_g` instead of the core case. The 1× N1 line is the fan imbalance,
and you can watch it grow over the run.

**3D operating trajectory.** N1, N2 and EGT in a 3D point-line chart: every mission cycle draws the same loop.

**Peak values per test phase.** A grouped bar chart from one SQL query:

```sql
SELECT now() AS time, phase, max(n1_pct) AS n1_max, max(egt_c) AS egt_max, min(egt_margin_c) AS egt_margin_min, max(thrust_kn) AS thrust_max FROM engine_perf WHERE time > now() - INTERVAL '4 minutes' GROUP BY phase ORDER BY egt_max DESC
```

**Functions instead of SQL.** Dashtera's functions work on any dataset:

- **Diff** on N1 and N2 gives the spool acceleration rates of the snap transients.
- **Correlation** between N1 and thrust, or N2 and fuel flow.
- **Simple Moving Average** or **Exponential Moving Average** on the RMS lines, for a trend to set alarms against.
- **Percentile** and **Standard Deviation** of the vibration in numeric panels.

**Statistical charts.** The distribution of EGT or fan RMS over the last minutes.

**A live text panel.** Text panels take data mappings, so a status line can show the current phase and the latest
event message.

## Troubleshooting

- **The connection doesn't appear.** Check the gateway log with `docker compose logs gateway`, and see the gateway
  troubleshooting in the [Dashtera documentation](https://docs.dashtera.com/).
- **Charts stay empty.** Check that the player is writing: `docker compose logs player` prints the rows per second
  once a minute.

## Licence

MIT (`LICENSE`). The data is generated by the engine model in `player/`; the engine ID and test cell name are made up
and don't refer to a real engine, manufacturer or test facility.
