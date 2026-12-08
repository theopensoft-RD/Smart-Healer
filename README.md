# fleet-healer

A guardrailed, **node-local self-healing agent** for an edge sensor fleet (RPi-class
nodes running radar/Modbus + camera + MQTT workers). It detects and remediates
recurring **in-node software/config faults**, escalates the rest (hardware/physical),
and emits a **compact structured event stream designed for AI-assisted diagnosis**.

Deployed as a single zipapp artifact (`healer.pyz`) driven by a `systemd` oneshot
timer (~60 s). Python standard library only — no third-party runtime deps.

## Why

Edge fleets hit the same failures over and over — a Modbus radar circuit stuck, a
stream/camera config drift, a stale media-server broadcast after a restart, redis
down, a service crash-loop, disk fill — each historically fixed **by hand over SSH**
(tribal knowledge / key-person dependency). `fleet-healer` automates that under hard
guardrails, and turns every action into a structured event an operator (or an
external AI agent) can analyse.

## Architecture (modular)

```
pat_fleet_healer/
├── config.py            all tunables + .env loading (one place)
├── context.py           Context = config + injected services (DI -> unit-testable)
├── core/                side-effect chokepoints: shell · systemd · net · journal ·
│                        state · events · log · escalate
├── healers/             one module per failure-family; Healer.run(ctx)
│   └── registry.py      ordered registry (dependency-first)
├── runner.py            the engine: build ctx, run registry, per-healer isolation
├── events_schema.py     the event manifest (decoder + cause/fix playbook)
└── tools/collect.py     build an AI diagnostic bundle
build.py                 -> healer.pyz (zipapp single artifact)
dist/                    the SIGNED release every node pulls from main: healer.pyz, .sig, version
selfupdate/              healer-selfupdate.sh (runs on every node), healer-release.pub (the
                         release PUBLIC key, ed25519) and test_selfupdate.py
install-healer.sh        rebuild ONE node in the live layout (see "How a node gets the healer")
tests/test_healers.py    the healer behaviour: 384 checks at v540 (each healer isolated via a stub Context)
tests/test_install.py    install-healer.sh, run in a temp root (no root, no systemctl)
```

- **Graduated, least-invasive-first (L0→L5):** in-process fix → service restart →
  dependency restart → config repair → link recovery → reboot (an **edge watchdog**,
  *not* this agent) → escalate.
- **Guardrails (hard-won):** self-preservation (never reboots itself; never touches
  the overlay network) · startup-grace · rate-limit→escalate · backup-before-edit ·
  identity-gate · verify-after-act · liveness ≠ workload-metric.
- **Dependency injection:** healers receive a `Context` and call `ctx.<service>(...)`,
  so every healer is unit-tested in isolation with stub services — no global
  monkeypatching, no live side effects.

## Structured events for AI diagnosis

Every action/escalation is one compact JSONL atom — `{t, n, e, d?}` (epoch, node,
**code**, optional fields). Severity / description / **likely-cause / suggested-fix**
live once in the manifest (`events_schema.py`), not on every line. An external AI
agent reads the manifest and can decode + reason about every event with no prior
knowledge of the system.

```json
{"t":1718900837,"n":"NODE-01","e":"stream-republish.republish-no-rtmp-after-restart","d":{"ams":"media-01"}}
```

Compaction: codes not prose · severity from the manifest (not per line) · heartbeat
not every tick · gzip-rotate at rest. ~70-100 B/atom raw, ~10-15× under gzip.
`healer.pyz collect` packages the manifest + recent events + a live state snapshot
into one gzip'd, secret-redacted bundle for the agent.

**Where events go.** Every atom is written to the local `events.jsonl`; notable ones (severity
`warn` and above, plus the heartbeat) are also published over MQTT (QoS 0) to `MQTT_HOST:MQTT_PORT`
on the topic `fleet/events/<node>`, where `<node>` is the `n` of the atom (`DEVICE_ID`, else the
edge board's `cabinet_id`, else the hostname). A node can move that topic with an optional `.env`
line (read like `MQTT_PORT`: `.env` first, then the process environment):

```bash
HEALER_EVENTS_TOPIC=smartplant/cabinets/{node}/healer   # {node} is replaced by the node name
```

Unset (or empty) is exactly `fleet/events/{node}`, byte for byte the topic every node has always
used. The value must contain `{node}`, must not contain the MQTT wildcards `+` / `#` (an inline
`# comment` counts), must not start with `/` or `$`, must not have an empty level (`a//b`, a
trailing `/`), and must be printable ASCII without spaces or other `{...}`, at most 128 characters.
An invalid value is not used: events keep going to `fleet/events/<node>`, and
`agent.events-topic-invalid` (`warn`) says so once per distinct bad value. This is for a board whose
local broker bridges only an explicit list of topics to the centre (a SmartPlant edge board): the
default topic would never leave such a board.

## Coverage

**Auto-healed (node-local):** radar circuit stuck-open · stream/camera config drift
(re-point IP, force H.264) · **stale media-server broadcast after a restart** (clean
re-publish, fleet-staggered) · service crash · redis down · disk hygiene ·
monitoring-agent stopped.

**SmartPlant IRIV edge boards** (plant cabinets, outside vibration boards; only where the unit
`smartplant-edge` exists and is enabled, one `systemctl` call and nothing else on any other node):
a `smartplant-edge` / `smartplant-console` / `smartplant-oled` / `mosquitto` unit that systemd
reports **failed** is restarted (a **stopped** one is reported, never started: it may be a
technician running the agent by hand) · the cabinet broker's bridge to the central broker is
reported on change (`edge.bridge-down` / `edge.bridge-up`), never restarted. Events carry the
board's `cabinet_id` from `/var/lib/smartplant-edge/cabinet.yaml` when there is no `DEVICE_ID`.

**Escalate-only (needs a human):** sensor hardware dead · sensor relocated/re-addressed
(a candidate is reported, **never auto-repointed** — wrong device = wrong reading) ·
camera absent · WAN down · physical faults (connector water-ingress, cable strain).

**Honest gaps (not node-local):** monitoring blindness when no agent is installed ·
overlay-network proxy degradation · cross-layer faults that need a **central
reconciler** (server-side) rather than a node agent.

## Build / test

```bash
python3 build.py --check               # build healer.pyz + unit tests + smoke-run it (DRY)
python3 tests/test_healers.py          # healer behaviour, 384 checks at v540 (no production impact)
python3 selfupdate/test_selfupdate.py  # the self-updater, on both OpenSSL generations it finds
python3 tests/test_install.py          # install-healer.sh in a temp root (no root, no systemctl)
```

`test_selfupdate.py` needs a POSIX machine (it symlinks tools and serves the release over
`file://`); on Windows it does not run. Three checks of `test_healers.py` need POSIX file modes
(an unwritable state dir) and fail on Windows only.

## How a node gets the healer (and its updates)

**Fleet boards are built by copying a working board.** The copy carries the layout below, and
from then on updates arrive by themselves: `pat-healer-update.timer` runs
`workers/healer-selfupdate.sh` every 30 min (plus up to 20 min random delay), which pulls
`dist/` from the **`main`** branch of this repository, checks the ed25519 signature against
`workers/healer-release.pub`, self-tests the new artifact and installs it; it is promoted to
`healer.pyz.good` (the rollback target) once it has completed a real tick. The worker OTA
(`workers-selfupdate.sh`, from the Dashboard-Hardware repository) rides on the same timer.

**A merge to `main` that changes `dist/` is a fleet release:** every node picks it up within one
update cycle, with no canary. A merge that leaves `dist/` alone changes nothing on the fleet.

`install-healer.sh` is for **rebuilding one node** whose healer is missing or broken - not for
building the fleet.

### The live layout (read from a station running v540)

| Path | Content |
|---|---|
| `~admin/.config/pat-smart/workers/healer.pyz` | the signed release |
| `~admin/.config/pat-smart/workers/healer.pyz.good` | rollback target (proven on this node) |
| `~admin/.config/pat-smart/workers/healer-release.pub` | release public key (`selfupdate/healer-release.pub`) |
| `~admin/.config/pat-smart/workers/healer-selfupdate.sh` | `selfupdate/healer-selfupdate.sh`, byte-identical |
| `~admin/.config/pat-smart/workers/workers-selfupdate.sh` | worker OTA - Dashboard-Hardware, not installed from here |
| `/etc/systemd/system/pat-fleet-healer.service` (+ `.service.d/zipapp.conf`) | `Type=oneshot`, `User=admin`, `ExecStart=<venv python> .../workers/healer.pyz` |
| `/etc/systemd/system/pat-fleet-healer.timer` | `OnBootSec=120`, `OnUnitActiveSec=60` |
| `/etc/systemd/system/pat-healer-update.service` | `Type=oneshot`, `User=admin`, `ExecStart=.../workers/healer-selfupdate.sh` |
| `/etc/systemd/system/pat-healer-update.timer` | `OnBootSec=10min`, `OnUnitActiveSec=30min`, `RandomizedDelaySec=20min`, `Persistent=true` |
| `/etc/sudoers.d/pat-healer` | NOPASSWD for exactly the commands below |
| `/etc/sudoers.d/pat-dropler` | separate file, not written by this repository |

The python is the pipx venv `~admin/.local/share/pipx/venvs/pat-smart/bin/python` where it exists
(RPi5 stations), else the system `python3` (IRIV signs) - the same rule the self-updater uses.

### Rebuilding one node

On the node, from a checkout (or a copy) of this repository:

```bash
sudo ./install-healer.sh                   # the current signed release, downloaded from main/dist
sudo ./install-healer.sh --from-dir dist   # offline: the release in this checkout
sudo ./install-healer.sh --no-enable       # office bench: install, leave both timers off
```

The script contains no password and pipes none to sudo; run it with `sudo`. In order it:

1. checks `~/.config/pat-smart/.env` (see the guards below);
2. fetches `healer.pyz` + `healer.pyz.sig` and verifies the signature with the self-updater's own
   `verify_sig()` (lifted from `selfupdate/healer-selfupdate.sh` at run time, so the two checks
   cannot drift apart) against `selfupdate/healer-release.pub` - a bad signature installs nothing;
3. runs `healer.pyz selftest` as the healer's account - a failure installs nothing;
4. writes `/etc/sudoers.d/pat-healer` only after `visudo -cf` accepts it;
5. installs the workers files, the provenance record the updater uses (`installed.sha256`), the
   four units and the `zipapp.conf` drop-in;
6. runs one tick through `pat-fleet-healer.service`; only when that tick completes does the
   artifact become `healer.pyz.good`, and only then are **both** timers enabled.

Guards, from the code they protect against:

- **Camera placeholder.** While `.env` still contains `__CAM_IP__`, the stream healer scans
  192.168.1.2-220 for `:554`, writes the camera it finds into `.env` and forces it to H.264 - on
  the office LAN that is an office camera. The installer then installs the files but enables
  **neither** timer and exits 3 (`HELD`). Put the station's camera into `RTSP_URL` and re-run, or
  pass `--allow-camera-scan` when the board is on its own station LAN.
- **UPLINK.** Without `UPLINK=robustel|ec25|none` in `.env` the connectivity healer auto-detects:
  any Quectel modem is classed `ec25` and is reset (`mmcli -m any --reset`) when the WAN is down.
  The installer warns; set the line explicitly.
- **Camera not answering.** A configured camera that does not answer looks like a moved camera:
  the stream healer scans the LAN and re-points `.env`. The installer warns; use `--no-enable`
  when the board is not at its station.

`/etc/sudoers.d/pat-healer` allows exactly what the healer runs with `sudo -n` -
`systemctl reset-failed <unit>` and `systemctl restart <unit>` for `pat-smart-radar`,
`pat-smart-dropler`, `pat-smart-stream`, `redis-server`, `beszel-agent`, `pat-sig`,
`pat-sig-stream`, the SmartPlant edge units `smartplant-edge`, `smartplant-console`,
`smartplant-oled`, `mosquitto`, and `/usr/bin/mmcli -m any --reset`. `tests/test_install.py` fails
when the code starts to need a command or unit that is not in that list.

## Known follow-ups (need a healer release; not changed by the installer work)

- **CM5 serial:** `healers/dropler_fitted.py` only looks for `/dev/ttyUSB*`. The RS485 adapter of a
  CM5 station appears as `/dev/ttyACM*`, so a MODE=FULL board with the adapter fitted reports a
  false `dropler.not-fitted`.
- **Flow-only boards:** `healers/vegamet_loop.py` runs on every station, so a MODE=DROPLER board
  (no VEGAMET controller) reports the VEGAMET as missing.
- **No canary:** a merge that changes `dist/` reaches every node within one update cycle; there is
  no staged rollout.
- **`dist/version` is unsigned:** only `healer.pyz` is signed. The updater decides "newer" from the
  unsigned number, so an older, validly signed artifact can be offered as newer (downgrade), or the
  fleet can be held back with a low number.
- **Camera scan off-site:** the stream healer's LAN scan also runs when a configured camera simply
  does not answer (not only with the placeholder); the installer can only warn about it.

## Design lessons (verify-before-concluding)

The coverage map was refined by mid-deployment corrections, not assumptions: an
overlay-SSH proxy banner ≠ "unreachable"; `systemctl is-active`=`inactive` ≠
"stopped" (it also returns for a non-existent unit); a camera's midday flap ≠ thermal
(it was a PoE/LAN connection fault); a media server "up" with live HLS can still show
clients **offline** if its broadcast *status* went stale after a restart. Each became
a guardrail or an escalation rule rather than a confident-but-wrong auto-fix.

## License

MIT.
