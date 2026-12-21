# WalkPad 🚶

A gamified dashboard for the **KingSmith WalkingPad Z1** under-desk treadmill, on macOS.
It reads steps, distance and speed from the treadmill over Bluetooth, keeps your
history locally and shows it in a web dashboard with daily goals, streaks, levels,
achievements and a virtual Camino de Santiago. It also works as a remote control for
the treadmill.

Everything runs on your Mac: no accounts, no cloud, no official app.

## Features

- **Live data:** speed, steps, distance, calories and session time, updated every second.
- **Remote control:** start, pause, stop, speed up or down (0.5 km/h steps, 1–6 km/h)
  and turn the treadmill fully off or on from the browser.
- **Daily step goal** (8,000 by default) with **streaks** of days you hit it.
- **Levels and XP:** from *Stroller* to *Legend*.
- **Achievements:** 10K in a day, first kilometre, a full hour, early bird, a marathon
  in total…
- **Camino de Santiago:** your total kilometres move you along the Camino Francés
  (770 km), from Saint-Jean-Pied-de-Port to Santiago.
- **History:** last 7 days, today by hour, today's sessions, and a month/year calendar.
- **Reminder:** one macOS notification in the evening if you haven't hit your goal yet,
  only when you're actually at the Mac.
- **Opens by itself:** when the treadmill connects or you start walking, the dashboard
  opens in your browser unless it's already open.
- **English or Spanish:** follows your macOS language.

## Compatible treadmills

WalkPad talks to the treadmill using **Bluetooth FTMS** (Fitness Machine Service) plus
KingSmith's own unlock handshake. Your treadmill's **Bluetooth name** tells you which
protocol it uses: look it up with any Bluetooth LE scanner app (e.g. LightBlue) while
the treadmill is on.

| Model | Bluetooth name | Status |
|---|---|---|
| WalkingPad Z1 (KS-Z1E) | `KS-HD-Z1E` | ✅ Tested daily: data, remote control and power on/off |
| WalkingPad Z1 (KS-Z1D) | `KS-HD-Z1D` | 🟡 Should work: same family and protocol, confirmed working with this protocol by [other projects](https://github.com/mcdax/hass-walkingpad). Not tested with WalkPad |
| Other `KS-HD-*` models | `KS-HD-…` | 🟡 Likely: same family |
| Other KingSmith FTMS models (R3 `KS-AP-…`, MC21 `KS-MC21-…`, `KS-SMC21C-…`, `ZP-ZEALR1-…`) | — | 🟠 Untested. Live data will probably work; the remote may not |
| Non-KingSmith FTMS treadmills | — | 🟠 Untested. Speed, distance, time and calories may work; steps (a KingSmith extension) and the remote won't |
| WalkingPad A1, A1 Pro, C1, C2, R1, R1 Pro, P1 | usually `WalkingPad` | ❌ Not supported: they use KingSmith's older WiLink protocol. See [ph4-walkingpad](https://github.com/ph4r05/ph4-walkingpad) |

If you try it on a model that isn't listed as tested, please open an issue saying how
it went.

## Requirements

- macOS with Bluetooth.
- [uv](https://docs.astral.sh/uv/) (`brew install uv`). On first run it installs Python
  and the dependencies ([bleak](https://github.com/hbldh/bleak) and
  [aiohttp](https://docs.aiohttp.org/)).
- A compatible treadmill (see above). Close the KS Fit app first: the treadmill only
  accepts one Bluetooth controller at a time.

## Quick start

```sh
git clone https://github.com/mutonby/walkpad.git
cd walkpad
uv run server.py
```

Open <http://localhost:8766> and switch the treadmill on. It connects by itself within a
few seconds. The first time, macOS will ask for Bluetooth permission for your terminal.

### Options

| Variable | Default | What it does |
|---|---|---|
| `WALKPAD_LANG` | macOS language | `en` or `es` |
| `WALKPAD_PORT` | `8766` | Dashboard port |

```sh
WALKPAD_LANG=en uv run server.py
```

## Keep it always running

To run it in the background without a terminal window:

```sh
./make-app.sh
open WalkPad.app
```

`make-app.sh` builds `WalkPad.app`, a windowless app (no Dock icon) that starts the
server and relaunches it if it crashes. Open it once, allow Bluetooth access, and add
it to **System Settings → General → Login Items** so it starts with your Mac. If you
move the folder, run `./make-app.sh` again.

Logs go to `walkpad.log`.

## How it works

```
Treadmill (BLE)  ⇄  server.py  ⇄  walkpad.db (SQLite)
                        │
                        └── http://localhost:8766  →  index.html (dashboard)
```

**`server.py`** is a single Python file (asyncio) doing three things at once:

1. **Bluetooth** (`ble_loop`). It looks for the treadmill by name (`KS-HD-…`) or by the
   FTMS service, connects, and subscribes to:
   - *Treadmill Data* (`0x2ACD`): speed, distance, calories and time. Steps come in
     flag bit 13, a KingSmith extension that isn't part of the standard.
   - *Fitness Machine Control Point* (`0x2AD9`): start, stop and speed commands.
   - **KingSmith's own channel** (UUID `24e2521c-…`). Without an unlock handshake on
     this channel the treadmill rejects all FTMS control. The handshake code is the
     last four characters of the treadmill's Bluetooth name, plus one. This channel is
     also used to read and change the mode (manual or standby), which is how WalkPad
     turns the treadmill off and on.
2. **Storage.** The treadmill sends cumulative session counters. The server works out
   the difference from the previous sample and adds it to the `minutes` table (one row
   per minute). If the counters go down, the treadmill has reset and a new row starts
   in `sessions`. If the server restarts mid-session it picks up where it left off (for
   up to 12 hours). Achievements and settings live in `achievements` and `meta`.
3. **Web server** (aiohttp, `127.0.0.1` only). It serves the dashboard and an API:

   | Route | What it does |
   |---|---|
   | `GET /api/state` | Full state: today, week, history, level, achievements… |
   | `GET /api/stream` | The same as Server-Sent Events, every second |
   | `POST /api/goal` | Changes the daily goal (`{"goal": 10000}`) |
   | `POST /api/reminder` | Sets the reminder (`{"enabled": true, "hour": 18}`) |
   | `POST /api/control` | Remote: `start`, `pause`, `stop`, `speed`, `up`, `down`, `sleep`, `wake` |
   | `POST /api/service` | Turns Bluetooth on or off (`{"on": false}`) |

   `/api/control` and `/api/service` only accept JSON requests from the dashboard
   itself (they check the `Origin` header), so no other website open in your browser
   can move the treadmill.

**`index.html`** is the dashboard: plain HTML, CSS and JavaScript, with no dependencies
and no build step. It subscribes to `/api/stream` and redraws on every update.

### macOS details and workarounds

- **Truly off.** Connecting over Bluetooth wakes the treadmill up with a beep. If you
  turned it off from the dashboard, the server won't reconnect while you're away from
  the Mac, and if a connection wakes it up, it turns it off again.
- **Stuck Bluetooth.** CoreBluetooth sometimes hangs, especially after the Mac wakes
  up, or holds on to the treadmill without handing it to the app. A watchdog notices
  and restarts the process; `WalkPad.app` relaunches it five seconds later.
- **Idle time.** The reminder and the reconnection logic check how long the Mac has
  gone without keyboard or mouse input (`ioreg`), so they don't bother you when you're
  not there.

## Privacy

Your data stays in `walkpad.db`, in the project folder. The server only listens on
`127.0.0.1` and makes no internet connections. `walkpad.db` and `walkpad.log` are in
`.gitignore`.

## Disclaimer

A personal project, not affiliated with KingSmith. The treadmill control uses a
reverse-engineered protocol: use it at your own risk, and don't rely on it to stop the
treadmill in an emergency; that's what the physical button is for.

## Related projects

- [mcdax/hass-walkingpad](https://github.com/mcdax/hass-walkingpad): Home Assistant
  integration for FTMS and WiLink WalkingPads.
- [ph4r05/ph4-walkingpad](https://github.com/ph4r05/ph4-walkingpad): Python controller
  for the older WiLink models.

## License

[MIT](LICENSE)
