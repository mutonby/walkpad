# /// script
# requires-python = ">=3.10"
# dependencies = ["bleak", "aiohttp"]
# ///
"""WalkPad: reads a KingSmith WalkingPad Z1 over Bluetooth (FTMS) and serves a gamified dashboard.

Usage:  uv run server.py   →  http://localhost:8766
Language: English or Spanish, taken from macOS; force it with WALKPAD_LANG=en|es.
"""
import asyncio, json, os, random, re, sqlite3, struct, subprocess, time
from datetime import date, datetime, timedelta
from pathlib import Path

from aiohttp import web
from bleak import BleakClient, BleakScanner

HERE = Path(__file__).parent
PORT = int(os.environ.get("WALKPAD_PORT", 8766))
FTMS = "00001826-0000-1000-8000-00805f9b34fb"
TREADMILL_DATA = "00002acd-0000-1000-8000-00805f9b34fb"
CONTROL_POINT = "00002ad9-0000-1000-8000-00805f9b34fb"
SPEED_MIN, SPEED_MAX = 1.0, 6.0  # range the treadmill advertises (km/h)
MACHINE_STATUS = "00002ada-0000-1000-8000-00805f9b34fb"
# KingSmith's own channel: without its unlock handshake the treadmill rejects every FTMS control command.
VENDOR_WRITE = "24e2521c-f63b-48ed-85be-c5330d00fdf7"
VENDOR_NOTIFY = "24e2521c-f63b-48ed-85be-c5330b00fdf7"
PROP_MODE = 10  # bits 5-7: 0 = manual, 2 = standby (off)
DEVICE_NAME = "KS-HD-Z1E"  # used until a treadmill has been seen; then its real Bluetooth name is remembered
DEFAULT_GOAL = 8000
CONTINUE_WINDOW_S = 12 * 3600  # saved counters older than this are not continued


def detect_lang():
    v = os.environ.get("WALKPAD_LANG", "")
    if not v:
        try:
            out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"],
                                 capture_output=True, text=True, timeout=5).stdout
            v = (re.findall(r"[A-Za-z-]+", out) or [""])[0]
        except Exception:
            v = os.environ.get("LANG", "")
    return "es" if v.lower().startswith("es") else "en"


LANG = detect_lang()


def t(en, es):
    return es if LANG == "es" else en


db = sqlite3.connect(HERE / "walkpad.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS minutes(ts TEXT PRIMARY KEY, steps INT, dist INT, kcal INT, secs INT);
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY, start_ts TEXT, end_ts TEXT,
                                    steps INT, dist INT, kcal INT, secs INT);
CREATE TABLE IF NOT EXISTS achievements(id TEXT PRIMARY KEY, ts TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
""")


def meta_get(k, default=None):
    row = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return json.loads(row[0]) if row else default


def meta_set(k, v):
    db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))


live = {"connected": False, "speed": 0.0, "last_sample": 0.0,
        "session": {"steps": 0, "dist": 0, "kcal": 0, "secs": 0}}
client = None  # connected BleakClient, or None
ctl = {"unlocked": False, "props": {}, "target": None}
cp_waiters = {}  # FTMS opcode → Future with the result code
ble_lock = asyncio.Lock()
sse_clients = 0  # dashboard tabs open right now
last_open = 0.0
URL = f"http://localhost:{PORT}"
REMINDER_DEFAULT = {"enabled": True, "hour": 18}  # a single evening nudge if you haven't hit the goal


def device_name():
    return meta_get("device_name") or DEVICE_NAME


def open_dashboard():
    """Opens the dashboard in the browser unless a tab is already open."""
    global last_open
    if sse_clients == 0 and time.time() - last_open > 60:
        last_open = time.time()
        subprocess.Popen(["open", URL])


def notify(title, text):
    script = f'display notification {json.dumps(text, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)} sound name "Glass"'
    subprocess.Popen(["osascript", "-e", script])


def mac_idle_seconds():
    """Seconds without keyboard or mouse input: no point nudging you if you're not at the Mac."""
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=5).stdout
        return int(re.search(r'"HIDIdleTime" = (\d+)', out).group(1)) / 1e9
    except Exception:
        return 0
last = meta_get("last")  # {"ts":…, "dist":…, "steps":…, "kcal":…, "secs":…, "session_id":…}


def parse_treadmill(data: bytes):
    """Treadmill Data (0x2ACD). Bit 13 (steps, uint24) is a KingSmith extension."""
    flags, = struct.unpack_from("<H", data, 0)
    i, out = 2, {}
    if not flags & 0x0001:
        out["speed"] = struct.unpack_from("<H", data, i)[0] / 100; i += 2
    if flags & 0x0002: i += 2
    if flags & 0x0004:
        out["dist"] = int.from_bytes(data[i:i + 3], "little"); i += 3
    if flags & 0x0008: i += 4
    if flags & 0x0010: i += 4
    if flags & 0x0020: i += 1
    if flags & 0x0040: i += 1
    if flags & 0x0080:
        out["kcal"] = struct.unpack_from("<H", data, i)[0]; i += 5
    if flags & 0x0100: i += 1
    if flags & 0x0200: i += 1
    if flags & 0x0400:
        out["secs"] = struct.unpack_from("<H", data, i)[0]; i += 2
    if flags & 0x0800: i += 2
    if flags & 0x1000: i += 4
    if flags & 0x2000 and len(data) >= i + 3:
        out["steps"] = int.from_bytes(data[i:i + 3], "little"); i += 3
    return out


def on_sample(data: bytes):
    global last
    try:
        s = parse_treadmill(data)
    except Exception:
        return
    now = time.time()
    if s.get("speed", 0) > 0:
        if live["speed"] <= 0:
            open_dashboard()  # you just started walking
            meta_set("want_sleep", False)
        meta_set("last_walk", now)
    live["speed"], live["last_sample"] = s.get("speed", 0.0), now
    if s.get("speed", 0) > meta_get("max_speed", 0):
        meta_set("max_speed", s["speed"])
    cur = {k: s.get(k, 0) for k in ("dist", "steps", "kcal", "secs")}
    live["session"] = cur
    cont = (last and now - last["ts"] < CONTINUE_WINDOW_S
            and all(cur[k] >= last[k] for k in ("dist", "steps", "secs")))
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if cont:
        delta = {k: cur[k] - last[k] for k in cur}
        sid = last["session_id"]
        db.execute("UPDATE sessions SET end_ts=?, steps=?, dist=?, kcal=?, secs=? WHERE id=?",
                   (now_s, cur["steps"], cur["dist"], cur["kcal"], cur["secs"], sid))
    else:  # the treadmill reset its counters (or first run): new session
        delta = cur
        start = (datetime.now() - timedelta(seconds=cur["secs"])).strftime("%Y-%m-%d %H:%M:%S")
        sid = db.execute("INSERT INTO sessions(start_ts,end_ts,steps,dist,kcal,secs) VALUES(?,?,?,?,?,?)",
                         (start, now_s, cur["steps"], cur["dist"], cur["kcal"], cur["secs"])).lastrowid
    if any(delta.values()):
        db.execute("""INSERT INTO minutes(ts,steps,dist,kcal,secs) VALUES(?,?,?,?,?)
                      ON CONFLICT(ts) DO UPDATE SET steps=steps+excluded.steps, dist=dist+excluded.dist,
                      kcal=kcal+excluded.kcal, secs=secs+excluded.secs""",
                   (now_s[:16], delta["steps"], delta["dist"], delta["kcal"], delta["secs"]))
    last = {"ts": now, "session_id": sid, **cur}
    meta_set("last", last)
    db.commit()


def log(*a):
    print(datetime.now().strftime("%d %H:%M:%S"), *a, flush=True)


def vendor_frame(cmd0, cmd1, data=b""):
    body = bytes([cmd0, cmd1, len(data)]) + data
    return body + bytes([sum(body) & 0xFF])


def on_vendor(d: bytes):
    if len(d) < 4:
        return
    data = d[3:3 + d[2]]
    before = ctl["props"].get(PROP_MODE)
    if d[0] == 0x71 and d[1] == 0x80:
        ctl["unlocked"] = True
    elif d[0] == 0x72 and d[1] == 0x80:  # property dump: [id, error, lo, hi]
        for i in range(0, len(data) - 3, 4):
            if data[i + 1] == 0:
                ctl["props"][data[i]] = data[i + 2] | data[i + 3] << 8
    elif d[0] == 0x72 and d[1] == 0x50:  # property change: [id, lo, hi]
        for i in range(0, len(data) - 2, 3):
            ctl["props"][data[i]] = data[i + 1] | data[i + 2] << 8
    else:
        log("VND:", d.hex())
    if d[:2] == b"\x72\x50" and before is not None and not asleep() and meta_get("want_sleep"):
        meta_set("want_sleep", False); db.commit()  # you turned it on yourself (physical remote)
    if ctl["props"].get(PROP_MODE) != before:
        log("mode:", before, "->", ctl["props"].get(PROP_MODE), d[:2].hex())


def on_status(d: bytes):
    log("ST:", d.hex())
    if d[:1] == b"\xff":  # the treadmill took control away from us
        ctl["control"] = False


def on_cp(d: bytes):
    if len(d) >= 3 and d[0] == 0x80:
        fut = cp_waiters.pop(d[1], None)
        if fut and not fut.done():
            fut.set_result(d[2])


async def vendor_write(c, frame):
    await c.write_gatt_char(VENDOR_WRITE, frame, response=False)
    await asyncio.sleep(0.45)  # the treadmill drops commands sent faster than this


async def unlock(c):
    """KingSmith handshake: the code is the last 4 letters of the Bluetooth name, plus one."""
    code = (int.from_bytes(device_name()[-4:].encode(), "little") + 1) & 0xFFFFFFFF
    await vendor_write(c, vendor_frame(0x71, 0x00, b"\x01" + code.to_bytes(4, "little")))
    await vendor_write(c, vendor_frame(0x72, 0x00, b"\x00"))  # read properties (mode, etc.)


async def ftms(payload: bytes, retry=True):
    """Command to the Control Point; returns the result code (1 = success)."""
    fut = cp_waiters[payload[0]] = asyncio.get_running_loop().create_future()
    await client.write_gatt_char(CONTROL_POINT, payload, response=True)
    try:
        res = await asyncio.wait_for(fut, 3)
    except asyncio.TimeoutError:
        cp_waiters.pop(payload[0], None)
        res = None
    await asyncio.sleep(0.4)
    if res != 1 and retry and payload[0] != 0:  # control not granted: request it and retry
        await ftms(b"\x00", retry=False)
        return await ftms(payload, retry=False)
    return res


def asleep():
    return (ctl["props"].get(PROP_MODE, 0) >> 5) & 7 == 2


async def set_mode(mode):
    value = (ctl["props"].get(PROP_MODE, 0x0200) & ~0xE0) | (mode << 5)
    await vendor_write(client, vendor_frame(0x72, 0x01, bytes([PROP_MODE, value & 0xFF, value >> 8])))
    ctl["props"][PROP_MODE] = value
    await vendor_write(client, vendor_frame(0x72, 0x00, b"\x00"))  # read back, so the state is the real one


async def macos_holds_treadmill():
    """True if macOS thinks the treadmill is connected (not to us): it then stops advertising and the scanner can't see it."""
    proc = await asyncio.create_subprocess_exec(
        "system_profiler", "SPBluetoothDataType", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out = (await proc.communicate())[0].decode(errors="ignore")
    connected = out.split("Not Connected:")[0].split("Connected:")[-1] if "Connected:" in out else ""
    return f"{device_name()}:" in connected


async def ble_watchdog():
    """Bleak/CoreBluetooth sometimes hangs forever (e.g. when the Mac wakes up):
    if the BLE loop stops showing signs of life, restart the process (the WalkPad.app wrapper relaunches it)."""
    while True:
        await asyncio.sleep(15)
        # monotonic: it doesn't advance while the Mac sleeps, so waking it up doesn't look like a hang
        if time.monotonic() - ctl.get("beat", time.monotonic()) > 120:
            log("Bluetooth is stuck: restarting the server")
            os._exit(1)


def is_treadmill(d, adv):
    name = d.name or adv.local_name or ""
    return name == device_name() or name.startswith("KS-HD-") or FTMS in (adv.service_uuids or [])


async def ble_loop():
    global client
    last_check = time.time()
    while True:
        ctl["beat"] = time.monotonic()
        # Bluetooth turned off from the dashboard (e.g. at night): don't scan or connect.
        if meta_get("ble_off"):
            await asyncio.sleep(2)
            continue
        # With the treadmill off and nobody at the Mac (or the Mac in Power Nap at night), don't connect:
        # every connection wakes it up with a beep, and turning it off again beeps once more.
        if meta_get("want_sleep") and mac_idle_seconds() > 300:
            await asyncio.sleep(10)
            continue
        try:
            dev = await asyncio.wait_for(BleakScanner.find_device_by_filter(is_treadmill, timeout=10), 30)
            ctl["beat"] = time.monotonic()
            if not dev and time.time() - last_check > 60:
                last_check = time.time()
                if await macos_holds_treadmill():
                    # Zombie link: it only goes away by restarting the process (the WalkPad.app wrapper relaunches it)
                    log("macOS is holding the treadmill without handing it over: restarting the server")
                    meta_set("lost_at", meta_get("lost_at") or time.time()); db.commit()
                    os._exit(1)
            if dev:
                if dev.name and dev.name != device_name():
                    meta_set("device_name", dev.name); db.commit()  # the unlock code depends on it
                gone = asyncio.Event()
                async with BleakClient(dev, disconnected_callback=lambda _: gone.set(), timeout=20) as c:
                    live["connected"] = True
                    await c.start_notify(TREADMILL_DATA, lambda _, d: on_sample(bytes(d)))
                    await c.start_notify(CONTROL_POINT, lambda _, d: on_cp(bytes(d)))
                    client = c
                    log("connected:", device_name())
                    await c.start_notify(MACHINE_STATUS, lambda _, d: on_status(bytes(d)))
                    await c.start_notify(VENDOR_NOTIFY, lambda _, d: on_vendor(bytes(d)))
                    await unlock(c)
                    await asyncio.sleep(1)
                    # Connecting over Bluetooth wakes the treadmill up. If you left it off, turn it off again.
                    # Only after a short drop or if you're not at the Mac: otherwise you may have turned it on with the remote.
                    # lost_at lives in the database so it survives server restarts.
                    if (meta_get("want_sleep") and not asleep() and live["speed"] <= 0
                            and (time.time() - (meta_get("lost_at") or 0) < 120 or mac_idle_seconds() > 300)):
                        log("it was off and the connection woke it up: turning it off again")
                        async with ble_lock:
                            await set_mode(2)
                        meta_set("want_sleep", True); db.commit()
                    meta_set("lost_at", None); db.commit()
                    open_dashboard()  # the treadmill just connected
                    # macOS doesn't always report the disconnection: watch it by hand too
                    while not gone.is_set() and c.is_connected and not meta_get("ble_off"):
                        ctl["beat"] = time.monotonic()
                        try:
                            await asyncio.wait_for(gone.wait(), 1)
                        except asyncio.TimeoutError:
                            pass
        except Exception as e:
            print("BLE:", e, flush=True)
        if client:
            log("disconnected" + (" (Bluetooth turned off from the dashboard)" if meta_get("ble_off") else ""))
            if not meta_get("ble_off"):
                meta_set("lost_at", time.time()); db.commit()
        client = None
        ctl["unlocked"] = ctl["control"] = False
        live["connected"], live["speed"] = False, 0.0
        await asyncio.sleep(5)


REMINDERS = t([
    "You haven't hit your goal yet: {left} steps to go, about {eta} min on the treadmill. Hop on for a bit!",
    "Your streak needs you 🔥 {left} steps left (~{eta} min). There's still time.",
    "{steps} steps so far today. {eta} min on the treadmill and you're there 🚶",
], [
    "Hoy aún no has cumplido: te faltan {left} pasos, unos {eta} min en la cinta. ¡Súbete un rato!",
    "Tu racha te necesita 🔥 Quedan {left} pasos (~{eta} min). Aún estás a tiempo.",
    "Llevas {steps} pasos hoy. Con {eta} min en la cinta cumples el objetivo 🚶",
])


def fmt_int(n):
    return f"{n:,}".replace(",", "." if LANG == "es" else ",")


async def reminder_loop():
    """One nudge a day: from the configured hour on, if you haven't hit the goal."""
    while True:
        await asyncio.sleep(60)
        try:
            cfg = meta_get("afternoon", REMINDER_DEFAULT)
            today = date.today().isoformat()
            if not cfg["enabled"] or not cfg["hour"] <= datetime.now().hour < 23:
                continue
            if meta_get("last_reminder_day") == today:
                continue
            if time.time() - live["last_sample"] < 5 and live["speed"] > 0:
                continue  # already walking
            if mac_idle_seconds() > 600:
                continue  # not at the Mac; you'll be nudged when you're back
            goal = meta_get("goal", DEFAULT_GOAL)
            steps = db.execute("SELECT COALESCE(SUM(steps),0) FROM minutes WHERE ts LIKE ?", (today + "%",)).fetchone()[0]
            if steps < goal:
                left = goal - steps
                notify("WalkPad", random.choice(REMINDERS).format(left=fmt_int(left), steps=fmt_int(steps), eta=-(-left // 85)))
            meta_set("last_reminder_day", today); db.commit()
        except Exception as e:
            print("reminder:", e, flush=True)


# ───────────── gamification ─────────────
LEVELS = t(["Stroller", "Walker", "Rambler", "Hiker", "Globetrotter", "Pilgrim",
            "Explorer", "Mountaineer", "Marathoner", "Tireless", "Legend"],
           ["Paseante", "Caminante", "Andarín", "Senderista", "Trotamundos", "Peregrino",
            "Explorador", "Montañero", "Maratoniano", "Incansable", "Leyenda"])
CAMINO = [("Saint-Jean-Pied-de-Port", 0), ("Roncesvalles", 25), ("Pamplona", 68), ("Logroño", 163),
          ("Burgos", 286), ("León", 466), ("Astorga", 515), ("Ponferrada", 568), ("Sarria", 656),
          ("Santiago de Compostela", 770)]  # approximate km along the Camino Francés
ACHIEVEMENTS = [
    ("first", "👟", t("First steps", "Primeros pasos"), t("1,000 steps in total", "1.000 pasos en total"),
     lambda c: c["total_steps"] >= 1000),
    ("d5k", "🚶", t("Nice walk", "Buen paseo"), t("5,000 steps in a day", "5.000 pasos en un día"),
     lambda c: c["best_steps"] >= 5000),
    ("d10k", "🔥", "10K", t("10,000 steps in a day", "10.000 pasos en un día"),
     lambda c: c["best_steps"] >= 10000),
    ("d15k", "🚀", t("Unstoppable", "Imparable"), t("15,000 steps in a day", "15.000 pasos en un día"),
     lambda c: c["best_steps"] >= 15000),
    ("s1k", "📍", t("First kilometre", "Primer kilómetro"), t("1 km in one session", "1 km en una sesión"),
     lambda c: c["best_session_dist"] >= 1000),
    ("d5km", "🗺️", t("Five kilometres", "Cinco kilómetros"), t("5 km in a day", "5 km en un día"),
     lambda c: c["best_dist"] >= 5000),
    ("d10km", "🏔️", t("Ten kilometres", "Diez kilómetros"), t("10 km in a day", "10 km en un día"),
     lambda c: c["best_dist"] >= 10000),
    ("hour", "⏱️", t("Full hour", "Hora completa"), t("60 min in one session", "60 min en una sesión"),
     lambda c: c["best_session_secs"] >= 3600),
    ("fast", "⚡", t("Speedster", "Velocista"), t("Reach 5 km/h", "Llegar a 5 km/h"),
     lambda c: c["max_speed"] >= 5),
    ("early", "🌅", t("Early bird", "Madrugador"), t("Walk before 8:00", "Andar antes de las 8:00"),
     lambda c: c["early"]),
    ("night", "🌙", t("Night owl", "Nocturno"), t("Walk after 22:00", "Andar después de las 22:00"),
     lambda c: c["night"]),
    ("st3", "📆", t("3-day streak", "Racha de 3"), t("Hit the goal 3 days in a row", "3 días seguidos cumpliendo"),
     lambda c: c["best_streak"] >= 3),
    ("st7", "🗓️", t("Perfect week", "Semana perfecta"), t("Hit the goal 7 days in a row", "7 días seguidos cumpliendo"),
     lambda c: c["best_streak"] >= 7),
    ("st30", "👑", t("Iron month", "Mes de hierro"), t("Hit the goal 30 days in a row", "30 días seguidos cumpliendo"),
     lambda c: c["best_streak"] >= 30),
    ("marathon", "🏅", t("Marathon", "Maratón"), t("42.195 km in total", "42,195 km acumulados"),
     lambda c: c["total_dist"] >= 42195),
    ("k100", "💯", t("Centurion", "Centenario"), t("100 km in total", "100 km acumulados"),
     lambda c: c["total_dist"] >= 100000),
    ("santiago", "⛪", t("Santiago!", "¡Santiago!"), t("Finish the Camino (770 km)", "Completar el Camino (770 km)"),
     lambda c: c["total_dist"] >= 770000),
]


def build_state():
    goal = meta_get("goal", DEFAULT_GOAL)
    today = date.today()
    days = {r[0]: {"steps": r[1], "dist": r[2], "kcal": r[3], "secs": r[4]} for r in db.execute(
        "SELECT substr(ts,1,10), SUM(steps), SUM(dist), SUM(kcal), SUM(secs) FROM minutes GROUP BY 1")}
    zero = {"steps": 0, "dist": 0, "kcal": 0, "secs": 0}
    td = days.get(today.isoformat(), zero)

    # streaks
    met = sorted(d for d, v in days.items() if v["steps"] >= goal)
    best_streak = run = 0
    prev = None
    for d in met:
        dd = date.fromisoformat(d)
        run = run + 1 if prev and dd - prev == timedelta(days=1) else 1
        best_streak, prev = max(best_streak, run), dd
    streak, d = 0, today if today.isoformat() in met else today - timedelta(days=1)
    while d.isoformat() in met:
        streak, d = streak + 1, d - timedelta(days=1)

    total_steps = sum(v["steps"] for v in days.values())
    total_dist = sum(v["dist"] for v in days.values())
    xp = total_steps // 10 + 150 * len(met)
    lvl = 1
    while xp >= 200 * (lvl + 1) * lvl: lvl += 1
    lo, hi = 200 * lvl * (lvl - 1), 200 * (lvl + 1) * lvl

    week = []
    for i in range(6, -1, -1):
        dd = today - timedelta(days=i)
        v = days.get(dd.isoformat(), zero)
        week.append({"wd": dd.weekday(), "steps": v["steps"], "dist": v["dist"], "today": i == 0})
    hourly = [0] * 24
    for h, s in db.execute("SELECT substr(ts,12,2), SUM(steps) FROM minutes WHERE ts LIKE ? GROUP BY 1",
                           (today.isoformat() + "%",)):
        hourly[int(h)] = s

    bs = db.execute("SELECT COALESCE(MAX(dist),0), COALESCE(MAX(secs),0) FROM sessions").fetchone()
    ctx = {"total_steps": total_steps, "total_dist": total_dist, "best_streak": best_streak,
           "best_steps": max((v["steps"] for v in days.values()), default=0),
           "best_dist": max((v["dist"] for v in days.values()), default=0),
           "best_session_dist": bs[0], "best_session_secs": bs[1], "max_speed": meta_get("max_speed", 0),
           "early": bool(db.execute("SELECT 1 FROM minutes WHERE substr(ts,12,2) < '08' AND steps>0 LIMIT 1").fetchone()),
           "night": bool(db.execute("SELECT 1 FROM minutes WHERE substr(ts,12,2) >= '22' AND steps>0 LIMIT 1").fetchone())}
    unlocked = dict(db.execute("SELECT id, ts FROM achievements"))
    for aid, *_ , cond in ACHIEVEMENTS:
        if aid not in unlocked and cond(ctx):
            unlocked[aid] = datetime.now().strftime("%Y-%m-%d %H:%M")
            db.execute("INSERT OR IGNORE INTO achievements VALUES(?,?)", (aid, unlocked[aid]))
            db.commit()

    km = total_dist / 1000
    nxt = next(((n, k) for n, k in CAMINO if k > km), None)
    prv = [n for n, k in CAMINO if k <= km][-1]
    fresh = time.time() - live["last_sample"] < 5
    return {
        "lang": LANG,
        "goal": goal, "reminder": meta_get("afternoon", REMINDER_DEFAULT), "today": td, "streak": streak, "best_streak": best_streak,
        "live": {"connected": bool(client and client.is_connected), "speed": live["speed"] if fresh else 0.0,
                 "walking": fresh and live["speed"] > 0, "session": live["session"],
                 "target": ctl["target"], "asleep": asleep(), "ble_off": bool(meta_get("ble_off")), "min": SPEED_MIN, "max": SPEED_MAX},
        "level": {"n": lvl, "name": LEVELS[min(lvl, len(LEVELS)) - 1], "xp": xp, "lo": lo, "hi": hi},
        "week": week, "hourly": hourly,
        "history": {d: [v["steps"], v["dist"]] for d, v in days.items()},  # for the month/year calendar
        "totals": {"steps": total_steps, "dist": total_dist, "days": len(days),
                   "best_steps": ctx["best_steps"], "max_speed": ctx["max_speed"]},
        "achievements": [{"id": a, "icon": ic, "name": n, "desc": d, "ts": unlocked.get(a)}
                         for a, ic, n, d, _ in ACHIEVEMENTS],
        "camino": {"km": km, "total": CAMINO[-1][1], "stops": [{"name": n, "km": k} for n, k in CAMINO],
                   "prev": prv, "next": {"name": nxt[0], "left": nxt[1] - km} if nxt else None},
        "sessions": [{"start": r[0][11:16], "steps": r[1], "dist": r[2], "secs": r[3]} for r in db.execute(
            "SELECT start_ts, steps, dist, secs FROM sessions WHERE start_ts LIKE ? ORDER BY id DESC",
            (today.isoformat() + "%",))],
    }


async def index(_):
    page = (HERE / "index.html").read_text(encoding="utf-8").replace('<html lang="en">', f'<html lang="{LANG}">', 1)
    return web.Response(text=page, content_type="text/html")


async def api_state(_):
    return web.json_response(build_state())


async def api_goal(req):
    goal = int((await req.json())["goal"])
    if not 500 <= goal <= 100000:
        return web.json_response({"error": t("goal out of range (500-100,000)", "objetivo fuera de rango (500-100.000)")}, status=400)
    meta_set("goal", goal); db.commit()
    return web.json_response({"goal": goal})


async def api_reminder(req):
    body = await req.json()
    cfg = {**meta_get("afternoon", REMINDER_DEFAULT)}
    if "enabled" in body: cfg["enabled"] = bool(body["enabled"])
    if "hour" in body: cfg["hour"] = int(body["hour"])
    if not 0 <= cfg["hour"] <= 22:
        return web.json_response({"error": t("hour out of range (0-22)", "hora fuera de rango (0-22)")}, status=400)
    meta_set("afternoon", cfg); db.commit()
    return web.json_response(cfg)


def same_origin(req):
    origin = req.headers.get("Origin")
    return req.content_type == "application/json" and (not origin or origin in (URL, f"http://127.0.0.1:{PORT}"))


def forbidden():
    return web.json_response({"error": t("origin not allowed", "origen no permitido")}, status=403)


async def api_service(req):
    """Turns Bluetooth on/off: while off it won't connect to the treadmill (and won't beep when reconnecting)."""
    if not same_origin(req):
        return forbidden()
    on = bool((await req.json())["on"])
    meta_set("ble_off", not on); db.commit()
    log("Bluetooth", "on" if on else "off", "from the dashboard")
    return web.json_response({"on": on})


async def api_control(req):
    """Remote: start, pause, stop, speed (with "speed"), up, down, sleep, wake."""
    # Only the dashboard itself may move the treadmill: no other website open in the browser.
    if not same_origin(req):
        return forbidden()
    j = await req.json()
    action = j.get("action")
    log("remote:", action, "origin:", req.headers.get("Origin"))
    if not client or not client.is_connected:
        return web.json_response({"error": t("treadmill not connected", "cinta no conectada")}, status=503)
    moving = time.time() - live["last_sample"] < 5 and live["speed"] > 0
    async with ble_lock:
        if not ctl["unlocked"]:
            await unlock(client)
        if action == "sleep":
            if moving:
                await ftms(b"\x08\x01")
            await set_mode(2)
            ctl["target"] = None
            meta_set("want_sleep", True); db.commit()
            return web.json_response({"ok": True})
        meta_set("want_sleep", False); db.commit()
        if action == "wake":
            await set_mode(0)
            return web.json_response({"ok": True})
        if asleep():
            await set_mode(0)
        if not ctl.get("control"):
            ctl["control"] = await ftms(b"\x00", retry=False) == 1
        if action == "start":
            if moving:
                return web.json_response({"ok": True})
            res = await ftms(b"\x07")
            ctl["target"] = SPEED_MIN
        elif action in ("stop", "pause"):
            res = await ftms(b"\x08\x01" if action == "stop" else b"\x08\x02")
            ctl["target"] = None
        elif action in ("speed", "up", "down"):
            if not moving:
                return web.json_response({"error": t("the treadmill is stopped: press Start first",
                                                     "la cinta está parada: pulsa primero Empezar")}, status=409)
            base = ctl["target"] or live["speed"]
            # the treadmill only accepts 0.5 km/h steps
            kmh = float(j["speed"]) if action == "speed" else round(base * 2) / 2 + (0.5 if action == "up" else -0.5)
            kmh = min(SPEED_MAX, max(SPEED_MIN, round(kmh * 2) / 2))
            res = await ftms(b"\x02" + struct.pack("<H", round(kmh * 100)))
            if res == 1:
                ctl["target"] = kmh
        else:
            return web.json_response({"error": t("unknown action", "acción desconocida")}, status=400)
    log("result:", action, res)
    if res != 1:
        err = t("the treadmill didn't accept the command", "la cinta no ha aceptado la orden")
        return web.json_response({"error": err + (f" ({t('code', 'código')} {res})" if res else "")}, status=502)
    return web.json_response({"ok": True, "target": ctl["target"]})


async def api_stream(req):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    global sse_clients
    await resp.prepare(req)
    sse_clients += 1
    try:
        while True:
            await resp.write(f"data: {json.dumps(build_state())}\n\n".encode())
            await asyncio.sleep(1)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        sse_clients -= 1
    return resp


async def main():
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/state", api_state),
                    web.get("/api/stream", api_stream), web.post("/api/goal", api_goal), web.post("/api/reminder", api_reminder),
                    web.post("/api/control", api_control),
                    web.post("/api/service", api_service)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()
    print(f"WalkPad on http://localhost:{PORT} ({LANG})", flush=True)
    asyncio.create_task(reminder_loop())
    watchdog = asyncio.create_task(ble_watchdog())  # keep the reference: otherwise the GC may collect the task
    await ble_loop()


if __name__ == "__main__":
    asyncio.run(main())
