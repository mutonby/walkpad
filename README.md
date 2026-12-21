# WalkPad 🚶

Panel gamificado para la **cinta de andar KingSmith WalkingPad Z1** en macOS.
Lee los pasos, la distancia y la velocidad de la cinta por Bluetooth, guarda tu
historial en local y lo muestra en un panel web con objetivos, rachas, niveles,
logros y un Camino de Santiago virtual. También sirve de mando a distancia para
la cinta.

Todo funciona en tu Mac: sin cuentas, sin nube y sin la app oficial.

## Qué hace

- **Datos en vivo:** velocidad, pasos, distancia, calorías y tiempo de la sesión,
  actualizados cada segundo.
- **Mando:** empezar, pausar, parar, subir o bajar la velocidad (de 0,5 en 0,5 km/h,
  entre 1 y 6 km/h) y apagar o encender la cinta desde el navegador.
- **Objetivo diario de pasos** (8.000 por defecto), con **rachas** de días cumplidos.
- **Niveles y XP:** de *Paseante* a *Leyenda*.
- **Logros:** 10K en un día, primer kilómetro, una hora seguida, madrugador, maratón
  acumulada…
- **Camino de Santiago:** los kilómetros acumulados avanzan por el Camino Francés
  (770 km), de Saint-Jean-Pied-de-Port a Santiago.
- **Historial:** gráfica de la semana, pasos por hora de hoy, sesiones del día y
  calendario por mes y por año.
- **Recordatorio:** una notificación de macOS por la tarde si aún no has cumplido el
  objetivo, solo si estás delante del Mac.
- **Se abre solo:** cuando la cinta se conecta o empiezas a andar, el panel se abre
  en el navegador si no lo tenías ya abierto.

## Requisitos

- macOS con Bluetooth.
- [uv](https://docs.astral.sh/uv/) (`brew install uv`). Instala Python y las
  dependencias ([bleak](https://github.com/hbldh/bleak) y
  [aiohttp](https://docs.aiohttp.org/)) la primera vez que se ejecuta.
- Una KingSmith WalkingPad Z1. Otras cintas que hablen **FTMS** (Fitness Machine
  Service) deberían mostrar los datos; el mando y el apagado usan el canal propio de
  KingSmith y puede que no funcionen en otros modelos.

## Uso rápido

```sh
git clone https://github.com/mutonby/walkpad.git
cd walkpad
uv run server.py
```

Abre <http://localhost:8766> y enciende la cinta. Se conecta sola en unos segundos.
La primera vez, macOS pedirá permiso de Bluetooth para la Terminal.

## Dejarlo siempre en marcha

Para que funcione en segundo plano sin una terminal abierta:

```sh
./make-app.sh
open WalkPad.app
```

`make-app.sh` crea `WalkPad.app`, una app sin ventana ni icono en el Dock que
arranca el servidor y lo relanza si se cae. Ábrela una vez, acepta el permiso de
Bluetooth y añádela a **Ajustes del Sistema → General → Ítems de inicio** para que
arranque con el Mac. Si mueves la carpeta, vuelve a ejecutar `./make-app.sh`.

Los registros van a `walkpad.log`.

## Cómo funciona

```
Cinta (BLE)  ⇄  server.py  ⇄  walkpad.db (SQLite)
                    │
                    └── http://localhost:8766  →  index.html (panel)
```

**`server.py`** es un único archivo de Python (asyncio) que hace tres cosas a la vez:

1. **Bluetooth** (`ble_loop`). Busca la cinta por nombre (`KS-HD-Z1E`) o por el
   servicio FTMS, se conecta y se suscribe a sus notificaciones:
   - *Treadmill Data* (`0x2ACD`): velocidad, distancia, calorías y tiempo. Los pasos
     vienen en el bit 13 de las flags, una extensión de KingSmith que no está en el
     estándar.
   - *Fitness Machine Control Point* (`0x2AD9`): las órdenes de empezar, parar y
     cambiar de velocidad.
   - El **canal propio de KingSmith** (UUID `24e2521c-…`). Sin un "saludo" de
     desbloqueo por este canal, la cinta rechaza todo el control FTMS. El código del
     saludo sale de las cuatro últimas letras del nombre Bluetooth, más uno. Por este
     canal también se lee y se cambia el modo (manual o en reposo), que es como se
     apaga y se enciende.
2. **Almacenamiento.** La cinta envía contadores acumulados de la sesión. El servidor
   calcula la diferencia con la muestra anterior y la suma en la tabla `minutes`
   (una fila por minuto). Si los contadores bajan, la cinta se ha reiniciado y empieza
   una sesión nueva en `sessions`. Si el servidor se reinicia a mitad de sesión,
   continúa donde lo dejó (hasta 12 horas). Los logros y los ajustes van en
   `achievements` y `meta`.
3. **Servidor web** (aiohttp, solo en `127.0.0.1`). Sirve el panel y una API:

   | Ruta | Qué hace |
   |---|---|
   | `GET /api/state` | Estado completo: hoy, semana, historial, niveles, logros… |
   | `GET /api/stream` | Lo mismo por Server-Sent Events, cada segundo |
   | `POST /api/goal` | Cambia el objetivo diario (`{"goal": 10000}`) |
   | `POST /api/reminder` | Configura el recordatorio (`{"enabled": true, "hour": 18}`) |
   | `POST /api/control` | Mando: `start`, `pause`, `stop`, `speed`, `up`, `down`, `sleep`, `wake` |
   | `POST /api/service` | Activa o desactiva el Bluetooth (`{"on": false}`) |

   `/api/control` y `/api/service` solo aceptan peticiones JSON del propio panel
   (comprueban la cabecera `Origin`), para que ninguna otra web abierta en el
   navegador pueda mover la cinta.

**`index.html`** es el panel: HTML, CSS y JavaScript sin dependencias ni build. Se
suscribe a `/api/stream` y redibuja con cada actualización.

### Detalles y trucos de macOS

- **Apagado de verdad.** Conectarse por Bluetooth despierta la cinta con un pitido.
  Si la apagaste desde el panel, el servidor no se reconecta mientras no estés delante
  del Mac, y si la conexión la despierta, la vuelve a apagar.
- **Bluetooth colgado.** CoreBluetooth a veces se queda bloqueado, sobre todo al
  despertar el Mac, o retiene la cinta sin pasársela a la app. Un *watchdog* lo
  detecta y reinicia el proceso; `WalkPad.app` lo relanza a los cinco segundos.
- **Inactividad.** El recordatorio y la reconexión miran cuánto tiempo lleva el Mac
  sin teclado ni ratón (`ioreg`), para no molestar cuando no estás.

## Privacidad

Tus datos se quedan en `walkpad.db`, en la carpeta del proyecto. El servidor solo
escucha en `127.0.0.1` y no hace ninguna conexión a internet. `walkpad.db` y
`walkpad.log` están en `.gitignore`.

## Aviso

Proyecto personal, sin relación con KingSmith. El control de la cinta usa un
protocolo obtenido por ingeniería inversa: úsalo bajo tu responsabilidad y no te
fíes de él para parar la cinta en una emergencia; para eso está el botón físico.

## Licencia

[MIT](LICENSE)
