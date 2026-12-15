# HumidityLid Lite Dashboard

A small self-hosted dashboard for the HumidityLid sensor: one container, one
SQLite file, one page. It shows at a glance whether the filament is dry, with
humidity, battery and temperature history, and sends its own ntfy alerts when
a sensor goes quiet.

It replaces InfluxDB for the HumidityLid, and **the ESP32 firmware does not
change**: the dashboard accepts the same InfluxDB write request on the same
port, with the same token.

> **Do not expose the dashboard's port to the internet.** The page and read API
> have no login. Use it on your home network, or from outside over a VPN such
> as WireGuard.

## Two routes: pick one

| Route | What runs | The ESP32 writes to |
|---|---|---|
| **lite** | dashboard + ntfy | the dashboard (InfluxDB-compatible endpoint) |
| **influx** | InfluxDB 2.8 + ntfy | InfluxDB (the original setup) |

Both are profiles in `docker-compose.yml`. Choose one with `COMPOSE_PROFILES`
in `.env` (`lite` or `influx`); `docker compose up -d` then starts that route.
ntfy starts with either. Run one route, not both: the ESP32 writes to only one
of them, and after cutover both would want port 8086.

## New install (lite)

On the NAS (Synology: over SSH, in a folder such as `/volume1/docker/humiditylid`):

1. Download the compose file and the settings template. The NAS needs only
   these two files; the dashboard itself comes as a published image:
   ```sh
   curl -fsSLO https://raw.githubusercontent.com/coffeecustard/HumidityLid/main/server/docker-compose.yml
   curl -fsSL -o .env https://raw.githubusercontent.com/coffeecustard/HumidityLid/main/server/.env.example
   ```
2. Fill in `.env` (see [Settings](#settings)). Set
   `WRITE_TOKEN` to the token in the device's `config.h` (`INFLUXDB_TOKEN`),
   `HOST_PORT=8086` so the device reaches the dashboard where it expects InfluxDB,
   and keep `COMPOSE_PROFILES=lite`.
3. Create the data folder and give it to the user the dashboard runs as:
   ```sh
   id                          # shows your uid and gid; put them in PUID/PGID
   mkdir -p data
   sudo chown 1026:100 data    # your PUID:PGID
   ```
4. Start it:
   ```sh
   docker compose up -d
   ```
5. Open `http://your-nas-ip:8086/`. The page shows "No readings yet" until the
   sensor's next reading arrives.

## Existing install: InfluxDB and ntfy already running

Add the dashboard next to them without touching them. **Start only the
dashboard service** by naming it (`up -d dashboard`, not a bare `up -d`), and do
not run `docker compose down` in a folder that manages your InfluxDB or ntfy
containers.

1. Download the two files as in step 1 above and fill in `.env`. Keep
   `HOST_PORT=8087` for now, because InfluxDB still has 8086. Point `NTFY_HOST`
   and `NTFY_TOPIC` at your existing ntfy (the values in `config.h`).
2. Create `data/` as in step 3 above.
3. Start only the dashboard:
   ```sh
   docker compose up -d dashboard
   ```
4. Import the history and switch over: see [Cutover](#cutover-from-influxdb).

## Settings

All in `.env`.

| Name | Default | Purpose |
|---|---|---|
| `COMPOSE_PROFILES` | `lite` in `.env.example` | Which route `docker compose up -d` runs: `lite` or `influx`, not both |
| `WRITE_TOKEN` | required | Token the ESP32 sends. The dashboard refuses to start without it |
| `HOST_PORT` | `8087` | Port on the NAS. Set to `8086` at cutover |
| `NTFY_HOST` | empty | ntfy server, e.g. `http://your-nas-ip:8088` |
| `NTFY_TOPIC` | empty | ntfy topic |
| `TZ` | UTC if unset; `.env.example` sets `America/Detroit` | Time zone for the weekly message, backups and message times |
| `NO_DATA_HOURS` | `24` | Alert when a location has sent nothing for this long. Use `48` with the CircuitPython firmware (see below) |
| `WEEKLY_DAY`, `WEEKLY_TIME` | `sun`, `18:00` | When the weekly summary goes out |
| `PUID`, `PGID` | `1000` | User and group the container runs as (never root) |
| `INFLUX_URL`, `INFLUX_ORG_ID`, `INFLUX_BUCKET` | | Only for the import. Its token is not set here; see the cutover steps |

ntfy is optional: leave both `NTFY_HOST` and `NTFY_TOPIC` empty to turn the
dashboard's notifications off (setting only one of them refuses to start).

The database lives in `data/humiditylid.db`.

**CircuitPython firmware:** it only sends a reading when the humidity changes,
or once a day. With steady humidity, readings can be 24 to 36 hours apart, so
set `NO_DATA_HOURS=48` to avoid false "No data" and "back online" pairs. The
ESP32 (Arduino) firmware sends at least every 12 hours and works with the
default.

## Notifications

The ESP32 keeps sending its own humidity and battery alerts through ntfy. The
dashboard adds only these, per location:

- **No data from bucket**: nothing received for `NO_DATA_HOURS`. Sent once.
- **bucket back online**: the first reading after that alert. Sent once.
- **Weekly**: for example `All good: bucket 12% humidity, battery 71%, last seen 1 h ago`.
  It says "All good" only if every location is Dry (below the Watch level,
  currently 15%), above 30% battery (when it reports one) and not stale;
  otherwise "Check:" and what to look at. The humidity levels (Dry, Watch,
  Warning, Critical) and the low-battery limit are defined once in
  `readings.py` (`HUMIDITY_LEVELS`, `BATTERY_LOW_PCT`, the same 30% as the
  firmware's battery warning), and the page's gauge, chart lines and battery
  icon use the same ones.

"No data" alerts for a location start once its device has written to the
dashboard itself, so history from the import never alerts, however long the
cutover takes. Readings dated more than 10 minutes ahead of the NAS clock are
dropped and logged, so a wrong device clock cannot hide an outage.

What was sent is stored in the database, so a restart does not send again. If
ntfy is unreachable, the next check (every minute) tries again. The first
weekly message goes out at the first `WEEKLY_DAY`/`WEEKLY_TIME` after the
dashboard starts.

## Cutover from InfluxDB

The firmware stays unchanged throughout.

1. Set `WRITE_TOKEN` in `.env` to the token already in the device's `config.h`.
2. Fill in the `INFLUX_*` settings in `.env` and import. The InfluxDB token
   (read access is enough) is given for this one run only, so it never sits in
   `.env` or in the running dashboard; typing it at a prompt also keeps it out of your
   shell history:
   ```sh
   stty -echo; read -r INFLUX_TOKEN; stty echo; export INFLUX_TOKEN   # paste the token, press Enter
   docker compose run --rm -e INFLUX_TOKEN dashboard python import_influx.py
   ```
   It prints rows read, inserted and skipped, and the first and last
   timestamps. Check the counts against InfluxDB.
3. Run the import command once more; it should insert nothing new. Then stop InfluxDB
   (`docker stop <your influxdb container>`; keep its volume).
4. Set `HOST_PORT=8086` in `.env` and recreate the dashboard:
   ```sh
   docker compose up -d dashboard
   ```
5. Confirm the next device reading appears on the page.

Imported history never triggers alerts.

**Rollback:** `docker compose stop dashboard`, then start InfluxDB again. The
device then writes to InfluxDB as before. Readings the dashboard received stay in
`data/humiditylid.db`. If InfluxDB ran from this compose file, switch routes
instead: `docker compose stop dashboard`, set `COMPOSE_PROFILES=influx` in `.env`,
then `docker compose up -d`.

Keep the `influxdb-data` and `influxdb-config` folders after the cutover. With
them, InfluxDB can start again (`influx` profile) to roll back or to run
the import again at any time with the command from step 2; it is safe to repeat.

## HTTPS

The dashboard speaks plain HTTP. For HTTPS, put it behind a reverse proxy with a
trusted certificate, for example Synology's built-in one:

1. Control Panel → Security → Certificate: get a Let's Encrypt certificate for
   a name you own (or import one).
2. Control Panel → Login Portal → Advanced → Reverse Proxy → Create: source
   `HTTPS`, your host name, port 443; destination `HTTP`, `localhost`,
   `HOST_PORT`.
3. Assign the certificate to that host name.

Keep the proxy reachable only from your network or VPN; the warning at the top
still applies. The ESP32 keeps writing over plain HTTP to `HOST_PORT` directly.

## Backups and restore

Every day the dashboard copies the database with SQLite's backup function to
`data/backups/humiditylid-YYYYMMDD.db` and keeps the newest 7. Copy that folder
off the NAS too (Hyper Backup or similar) if the data matters to you.

To restore:

```sh
docker compose stop dashboard
cp data/humiditylid.db data/humiditylid.db.broken      # keep the old one
rm -f data/humiditylid.db-wal data/humiditylid.db-shm
cp data/backups/humiditylid-20261213.db data/humiditylid.db
docker compose start dashboard
```

Readings the device sent after that backup are lost unless they are still in
the device's buffer.

## Updating

```sh
docker compose pull dashboard
docker compose up -d dashboard
```

CI publishes a new image to `ghcr.io/coffeecustard/humiditylid-dashboard`
on every change to `main` that passes the tests, tagged `latest` and
`sha-<commit>`. To stay on one version (or go back to one), replace `latest`
in `docker-compose.yml` with a `sha-...` tag from the package page.

The database is in `data/` and survives updates.

## Development

Python 3 with only the standard library, plus `waitress` to serve. The page uses
plain JavaScript and the vendored Apache ECharts.

```sh
cd server
python3 -m unittest discover -s tests -v      # Python tests
node --test tests/*.test.mjs                  # page helper tests (Node.js, no npm)
python3 tests/demo_data.py /tmp/hl-demo.db           # synthetic readings to try the page
```

To try a local change in the container, build it under the published name;
compose then uses your build until the next `docker compose pull`:

```sh
docker build -t ghcr.io/coffeecustard/humiditylid-dashboard:latest .
docker compose up -d dashboard
```
