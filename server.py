# /// script
# requires-python = ">=3.10"
# dependencies = ["bleak", "aiohttp"]
# ///
"""WalkPad: lee la cinta KingSmith Z1 por Bluetooth (FTMS, solo lectura) y sirve un panel gamificado.

Uso:  uv run server.py   →  http://localhost:8766
"""
import asyncio, json, os, random, re, sqlite3, struct, subprocess, time
from datetime import date, datetime, timedelta
from pathlib import Path

from aiohttp import web
from bleak import BleakClient, BleakScanner

HERE = Path(__file__).parent
PORT = 8766
FTMS = "00001826-0000-1000-8000-00805f9b34fb"
TREADMILL_DATA = "00002acd-0000-1000-8000-00805f9b34fb"
CONTROL_POINT = "00002ad9-0000-1000-8000-00805f9b34fb"
SPEED_MIN, SPEED_MAX = 1.0, 6.0  # rango que anuncia la cinta (km/h)
MACHINE_STATUS = "00002ada-0000-1000-8000-00805f9b34fb"
# Canal propio de KingSmith: sin el saludo de desbloqueo la cinta rechaza todo el control FTMS.
VENDOR_WRITE = "24e2521c-f63b-48ed-85be-c5330d00fdf7"
VENDOR_NOTIFY = "24e2521c-f63b-48ed-85be-c5330b00fdf7"
PROP_MODE = 10  # bits 5-7: 0 = manual, 2 = reposo (apagada)
DEVICE_NAME = "KS-HD-Z1E"
DEFAULT_GOAL = 8000
CONTINUE_WINDOW_S = 12 * 3600  # contadores guardados más viejos que esto no se continúan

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
client = None  # BleakClient conectado, o None
ctl = {"unlocked": False, "props": {}, "target": None}
cp_waiters = {}  # opcode FTMS → Future con el código de resultado
ble_lock = asyncio.Lock()
sse_clients = 0  # pestañas del panel abiertas ahora mismo
last_open = 0.0
URL = f"http://localhost:{PORT}"
REMINDER_DEFAULT = {"enabled": True, "hour": 18}  # un único aviso por la tarde si no has cumplido


def open_dashboard():
    """Abre el panel en el navegador si no hay ya una pestaña abierta."""
    global last_open
    if sse_clients == 0 and time.time() - last_open > 60:
        last_open = time.time()
        subprocess.Popen(["open", URL])


def notify(title, text):
    script = f'display notification {json.dumps(text, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)} sound name "Glass"'
    subprocess.Popen(["osascript", "-e", script])


def mac_idle_seconds():
    """Segundos sin tocar teclado ni ratón: no tiene sentido avisar si no estás delante."""
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=5).stdout
        return int(re.search(r'"HIDIdleTime" = (\d+)', out).group(1)) / 1e9
    except Exception:
        return 0
last = meta_get("last")  # {"ts":…, "dist":…, "steps":…, "kcal":…, "secs":…, "session_id":…}


def parse_treadmill(data: bytes):
    """Treadmill Data (0x2ACD). El bit 13 (pasos, uint24) es una extensión de KingSmith."""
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
            open_dashboard()  # acabas de empezar a andar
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
    else:  # la cinta reinició sus contadores (o primera vez): sesión nueva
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
    elif d[0] == 0x72 and d[1] == 0x80:  # volcado de propiedades: [id, error, lo, hi]
        for i in range(0, len(data) - 3, 4):
            if data[i + 1] == 0:
                ctl["props"][data[i]] = data[i + 2] | data[i + 3] << 8
    elif d[0] == 0x72 and d[1] == 0x50:  # cambio de propiedad: [id, lo, hi]
        for i in range(0, len(data) - 2, 3):
            ctl["props"][data[i]] = data[i + 1] | data[i + 2] << 8
    else:
        log("VND:", d.hex())
    if d[:2] == b"\x72\x50" and before is not None and not asleep() and meta_get("want_sleep"):
        meta_set("want_sleep", False); db.commit()  # la has encendido tú (mando físico)
    if ctl["props"].get(PROP_MODE) != before:
        log("modo:", before, "->", ctl["props"].get(PROP_MODE), d[:2].hex())


def on_status(d: bytes):
    log("ST:", d.hex())
    if d[:1] == b"\xff":  # la cinta nos ha quitado el control
        ctl["control"] = False


def on_cp(d: bytes):
    if len(d) >= 3 and d[0] == 0x80:
        fut = cp_waiters.pop(d[1], None)
        if fut and not fut.done():
            fut.set_result(d[2])


async def vendor_write(c, frame):
    await c.write_gatt_char(VENDOR_WRITE, frame, response=False)
    await asyncio.sleep(0.45)  # la cinta descarta órdenes seguidas más rápido que esto


async def unlock(c):
    """Saludo de KingSmith: el código sale de las 4 últimas letras del nombre Bluetooth, más uno."""
    code = (int.from_bytes(DEVICE_NAME[-4:].encode(), "little") + 1) & 0xFFFFFFFF
    await vendor_write(c, vendor_frame(0x71, 0x00, b"\x01" + code.to_bytes(4, "little")))
    await vendor_write(c, vendor_frame(0x72, 0x00, b"\x00"))  # leer propiedades (modo, etc.)


async def ftms(payload: bytes, retry=True):
    """Orden al Control Point; devuelve el código de resultado (1 = bien)."""
    fut = cp_waiters[payload[0]] = asyncio.get_running_loop().create_future()
    await client.write_gatt_char(CONTROL_POINT, payload, response=True)
    try:
        res = await asyncio.wait_for(fut, 3)
    except asyncio.TimeoutError:
        cp_waiters.pop(payload[0], None)
        res = None
    await asyncio.sleep(0.4)
    if res != 1 and retry and payload[0] != 0:  # control no concedido: pedirlo y reintentar
        await ftms(b"\x00", retry=False)
        return await ftms(payload, retry=False)
    return res


def asleep():
    return (ctl["props"].get(PROP_MODE, 0) >> 5) & 7 == 2


async def set_mode(mode):
    value = (ctl["props"].get(PROP_MODE, 0x0200) & ~0xE0) | (mode << 5)
    await vendor_write(client, vendor_frame(0x72, 0x01, bytes([PROP_MODE, value & 0xFF, value >> 8])))
    ctl["props"][PROP_MODE] = value
    await vendor_write(client, vendor_frame(0x72, 0x00, b"\x00"))  # releer: que el estado sea el real


async def macos_holds_treadmill():
    """True si macOS da la cinta por conectada (a nosotros no): así deja de anunciarse y el escáner no la ve."""
    proc = await asyncio.create_subprocess_exec(
        "system_profiler", "SPBluetoothDataType", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out = (await proc.communicate())[0].decode(errors="ignore")
    connected = out.split("Not Connected:")[0].split("Connected:")[-1] if "Connected:" in out else ""
    return f"{DEVICE_NAME}:" in connected


async def ble_watchdog():
    """Bleak/CoreBluetooth a veces se queda colgado para siempre (p. ej. al despertar el Mac):
    si el bucle BLE no da señales de vida, reiniciar el proceso (el wrapper de WalkPad.app lo relanza)."""
    while True:
        await asyncio.sleep(15)
        # monotonic: no avanza con el Mac dormido, así que despertarlo no parece un cuelgue
        if time.monotonic() - ctl.get("beat", time.monotonic()) > 120:
            log("el Bluetooth se ha quedado colgado: reinicio el servidor")
            os._exit(1)


async def ble_loop():
    global client
    last_check = time.time()
    while True:
        ctl["beat"] = time.monotonic()
        # Bluetooth desactivado desde el panel (p. ej. por la noche): ni buscar ni conectar.
        if meta_get("ble_off"):
            await asyncio.sleep(2)
            continue
        # Con la cinta apagada y nadie delante del Mac (o el Mac en Power Nap de madrugada) no conectar:
        # cada conexión la despierta con un pitido y al apagarla otra vez pita de nuevo.
        if meta_get("want_sleep") and mac_idle_seconds() > 300:
            await asyncio.sleep(10)
            continue
        try:
            dev = await asyncio.wait_for(BleakScanner.find_device_by_filter(
                lambda d, adv: (d.name or adv.local_name) == DEVICE_NAME or FTMS in (adv.service_uuids or []),
                timeout=10), 30)
            ctl["beat"] = time.monotonic()
            if not dev and time.time() - last_check > 60:
                last_check = time.time()
                if await macos_holds_treadmill():
                    # Enlace zombi: solo se suelta reiniciando el proceso (el wrapper de WalkPad.app lo relanza)
                    log("macOS retiene la cinta sin pasárnosla: reinicio el servidor")
                    meta_set("lost_at", meta_get("lost_at") or time.time()); db.commit()
                    os._exit(1)
            if dev:
                gone = asyncio.Event()
                async with BleakClient(dev, disconnected_callback=lambda _: gone.set(), timeout=20) as c:
                    live["connected"] = True
                    await c.start_notify(TREADMILL_DATA, lambda _, d: on_sample(bytes(d)))
                    await c.start_notify(CONTROL_POINT, lambda _, d: on_cp(bytes(d)))
                    client = c
                    log("conectada")
                    await c.start_notify(MACHINE_STATUS, lambda _, d: on_status(bytes(d)))
                    await c.start_notify(VENDOR_NOTIFY, lambda _, d: on_vendor(bytes(d)))
                    await unlock(c)
                    await asyncio.sleep(1)
                    # Conectarse por Bluetooth despierta la cinta. Si la dejaste apagada, se vuelve a apagar.
                    # Solo tras un corte breve o si no estás delante del Mac: si no, quizá la encendiste tú con el mando.
                    # lost_at va en la base de datos para que sobreviva a los reinicios del servidor.
                    if (meta_get("want_sleep") and not asleep() and live["speed"] <= 0
                            and (time.time() - (meta_get("lost_at") or 0) < 120 or mac_idle_seconds() > 300)):
                        log("estaba apagada y la conexión la despertó: la vuelvo a apagar")
                        async with ble_lock:
                            await set_mode(2)
                        meta_set("want_sleep", True); db.commit()
                    meta_set("lost_at", None); db.commit()
                    open_dashboard()  # la cinta se acaba de conectar
                    # macOS a veces no avisa de la desconexión: vigilarla también a mano
                    while not gone.is_set() and c.is_connected and not meta_get("ble_off"):
                        ctl["beat"] = time.monotonic()
                        try:
                            await asyncio.wait_for(gone.wait(), 1)
                        except asyncio.TimeoutError:
                            pass
        except Exception as e:
            print("BLE:", e, flush=True)
        if client:
            log("desconectada" + (" (Bluetooth desactivado desde el panel)" if meta_get("ble_off") else ""))
            if not meta_get("ble_off"):
                meta_set("lost_at", time.time()); db.commit()
        client = None
        ctl["unlocked"] = ctl["control"] = False
        live["connected"], live["speed"] = False, 0.0
        await asyncio.sleep(5)


REMINDERS = [
    "Hoy aún no has cumplido: te faltan {left} pasos, unos {eta} min en la cinta. ¡Súbete un rato!",
    "Tu racha te necesita 🔥 Quedan {left} pasos (~{eta} min). Aún estás a tiempo.",
    "Llevas {steps} pasos hoy. Con {eta} min en la cinta cumples el objetivo 🚶",
]


async def reminder_loop():
    """Un solo aviso al día: a partir de la hora configurada, si no has cumplido el objetivo."""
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
                continue  # ya estás andando
            if mac_idle_seconds() > 600:
                continue  # no estás delante; se avisará cuando vuelvas
            goal = meta_get("goal", DEFAULT_GOAL)
            steps = db.execute("SELECT COALESCE(SUM(steps),0) FROM minutes WHERE ts LIKE ?", (today + "%",)).fetchone()[0]
            if steps < goal:
                left = goal - steps
                fmt = lambda n: f"{n:,}".replace(",", ".")
                notify("WalkPad", random.choice(REMINDERS).format(left=fmt(left), steps=fmt(steps), eta=-(-left // 85)))
            meta_set("last_reminder_day", today); db.commit()
        except Exception as e:
            print("reminder:", e, flush=True)


# ───────────── gamificación ─────────────
LEVELS = ["Paseante", "Caminante", "Andarín", "Senderista", "Trotamundos", "Peregrino",
          "Explorador", "Montañero", "Maratoniano", "Incansable", "Leyenda"]
CAMINO = [("Saint-Jean-Pied-de-Port", 0), ("Roncesvalles", 25), ("Pamplona", 68), ("Logroño", 163),
          ("Burgos", 286), ("León", 466), ("Astorga", 515), ("Ponferrada", 568), ("Sarria", 656),
          ("Santiago de Compostela", 770)]  # km aproximados del Camino Francés
ACHIEVEMENTS = [
    ("first", "👟", "Primeros pasos", "1.000 pasos en total", lambda c: c["total_steps"] >= 1000),
    ("d5k", "🚶", "Buen paseo", "5.000 pasos en un día", lambda c: c["best_steps"] >= 5000),
    ("d10k", "🔥", "10K", "10.000 pasos en un día", lambda c: c["best_steps"] >= 10000),
    ("d15k", "🚀", "Imparable", "15.000 pasos en un día", lambda c: c["best_steps"] >= 15000),
    ("s1k", "📍", "Primer kilómetro", "1 km en una sesión", lambda c: c["best_session_dist"] >= 1000),
    ("d5km", "🗺️", "Cinco kilómetros", "5 km en un día", lambda c: c["best_dist"] >= 5000),
    ("d10km", "🏔️", "Diez kilómetros", "10 km en un día", lambda c: c["best_dist"] >= 10000),
    ("hour", "⏱️", "Hora completa", "60 min en una sesión", lambda c: c["best_session_secs"] >= 3600),
    ("fast", "⚡", "Velocista", "Llegar a 5 km/h", lambda c: c["max_speed"] >= 5),
    ("early", "🌅", "Madrugador", "Andar antes de las 8:00", lambda c: c["early"]),
    ("night", "🌙", "Nocturno", "Andar después de las 22:00", lambda c: c["night"]),
    ("st3", "📆", "Racha de 3", "3 días seguidos cumpliendo", lambda c: c["best_streak"] >= 3),
    ("st7", "🗓️", "Semana perfecta", "7 días seguidos cumpliendo", lambda c: c["best_streak"] >= 7),
    ("st30", "👑", "Mes de hierro", "30 días seguidos cumpliendo", lambda c: c["best_streak"] >= 30),
    ("marathon", "🏅", "Maratón", "42,195 km acumulados", lambda c: c["total_dist"] >= 42195),
    ("k100", "💯", "Centenario", "100 km acumulados", lambda c: c["total_dist"] >= 100000),
    ("santiago", "⛪", "¡Santiago!", "Completar el Camino (770 km)", lambda c: c["total_dist"] >= 770000),
]


def build_state():
    goal = meta_get("goal", DEFAULT_GOAL)
    today = date.today()
    days = {r[0]: {"steps": r[1], "dist": r[2], "kcal": r[3], "secs": r[4]} for r in db.execute(
        "SELECT substr(ts,1,10), SUM(steps), SUM(dist), SUM(kcal), SUM(secs) FROM minutes GROUP BY 1")}
    zero = {"steps": 0, "dist": 0, "kcal": 0, "secs": 0}
    t = days.get(today.isoformat(), zero)

    # rachas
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
        week.append({"day": "LMXJVSD"[dd.weekday()], "steps": v["steps"], "dist": v["dist"], "today": i == 0})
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
        "goal": goal, "reminder": meta_get("afternoon", REMINDER_DEFAULT), "today": t, "streak": streak, "best_streak": best_streak,
        "live": {"connected": bool(client and client.is_connected), "speed": live["speed"] if fresh else 0.0,
                 "walking": fresh and live["speed"] > 0, "session": live["session"],
                 "target": ctl["target"], "asleep": asleep(), "ble_off": bool(meta_get("ble_off")), "min": SPEED_MIN, "max": SPEED_MAX},
        "level": {"n": lvl, "name": LEVELS[min(lvl, len(LEVELS)) - 1], "xp": xp, "lo": lo, "hi": hi},
        "week": week, "hourly": hourly,
        "history": {d: [v["steps"], v["dist"]] for d, v in days.items()},  # para el calendario mes/año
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
    return web.FileResponse(HERE / "index.html")


async def api_state(_):
    return web.json_response(build_state())


async def api_goal(req):
    goal = int((await req.json())["goal"])
    if not 500 <= goal <= 100000:
        return web.json_response({"error": "objetivo fuera de rango"}, status=400)
    meta_set("goal", goal); db.commit()
    return web.json_response({"goal": goal})


async def api_reminder(req):
    body = await req.json()
    cfg = {**meta_get("afternoon", REMINDER_DEFAULT)}
    if "enabled" in body: cfg["enabled"] = bool(body["enabled"])
    if "hour" in body: cfg["hour"] = int(body["hour"])
    if not 0 <= cfg["hour"] <= 22:
        return web.json_response({"error": "hora fuera de rango (0-22)"}, status=400)
    meta_set("afternoon", cfg); db.commit()
    return web.json_response(cfg)


def same_origin(req):
    origin = req.headers.get("Origin")
    return req.content_type == "application/json" and (not origin or origin in (URL, f"http://127.0.0.1:{PORT}"))


async def api_service(req):
    """Activa/desactiva el Bluetooth: con él apagado no se conecta a la cinta (y no pita al reconectar)."""
    if not same_origin(req):
        return web.json_response({"error": "origen no permitido"}, status=403)
    on = bool((await req.json())["on"])
    meta_set("ble_off", not on); db.commit()
    log("Bluetooth", "activado" if on else "desactivado", "desde el panel")
    return web.json_response({"on": on})


async def api_control(req):
    """Mando: start, pause, stop, speed (con "speed"), up, down, sleep, wake."""
    # Solo el propio panel puede mover la cinta: ninguna otra web abierta en el navegador.
    origin = req.headers.get("Origin")
    if req.content_type != "application/json" or (origin and origin not in (URL, f"http://127.0.0.1:{PORT}")):
        return web.json_response({"error": "origen no permitido"}, status=403)
    j = await req.json()
    action = j.get("action")
    log("mando:", action, "origen:", origin)
    if not client or not client.is_connected:
        return web.json_response({"error": "cinta no conectada"}, status=503)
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
                return web.json_response({"error": "la cinta está parada: pulsa primero Empezar"}, status=409)
            base = ctl["target"] or live["speed"]
            # la cinta solo admite saltos de 0,5 km/h
            kmh = float(j["speed"]) if action == "speed" else round(base * 2) / 2 + (0.5 if action == "up" else -0.5)
            kmh = min(SPEED_MAX, max(SPEED_MIN, round(kmh * 2) / 2))
            res = await ftms(b"\x02" + struct.pack("<H", round(kmh * 100)))
            if res == 1:
                ctl["target"] = kmh
        else:
            return web.json_response({"error": "acción desconocida"}, status=400)
    log("resultado:", action, res)
    if res != 1:
        return web.json_response({"error": "la cinta no ha aceptado la orden" + (f" (código {res})" if res else "")}, status=502)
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
    print(f"WalkPad en http://localhost:{PORT}", flush=True)
    asyncio.create_task(reminder_loop())
    watchdog = asyncio.create_task(ble_watchdog())  # guardar la referencia: si no, el GC puede llevarse la tarea
    await ble_loop()


if __name__ == "__main__":
    asyncio.run(main())
