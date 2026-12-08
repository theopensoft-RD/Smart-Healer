"""systemd unit probes + the restart actuator (the ONLY service-state mutator).
restart() honours cfg.dry_run and reset-failed's a failed unit before restart."""
from .shell import sh
from .log import log


def svc_active(s):
    return sh("systemctl is-active %s" % s)[1] == "active"


def svc_state(s):
    """The raw `systemctl is-active` word: active | inactive | failed | activating | deactivating | reloading
    ('' when the probe itself failed). svc_active() folds all of these into one bool; a healer that must tell
    "systemd gave up" (failed) from "stopped by a person" (inactive) and "systemd is restarting it" (activating)
    reads this instead (healers/edge_services.py)."""
    return sh("systemctl is-active %s" % s)[1]


def svc_enabled(s):
    """True when the unit is meant to run on this node (`systemctl is-enabled` = enabled). A disabled unit is off on
    purpose - the radar worker of a flow-only node (MODE=DROPLER), the stream worker of a node without a camera, every
    worker before go-live - so it is not the healer's to start (v540; v539 started them on every node)."""
    return sh("systemctl is-enabled %s" % s)[1] in ("enabled", "enabled-runtime")


def unit_exists(s):
    return bool(sh("systemctl list-unit-files %s.service --no-legend 2>/dev/null" % s)[1])


def svc_age(s):
    """Seconds since the unit last entered active (1e9 if unknown). Drives startup grace."""
    rc, o, _ = sh("systemctl show -p ActiveEnterTimestampMonotonic --value %s" % s)
    try:
        mono = int(o) / 1e6
        up = float(open("/proc/uptime").read().split()[0])
        return up - mono if mono > 0 else 1e9
    except Exception:
        return 1e9


def restart(cfg, svc):
    if cfg.dry_run:
        log(cfg, "would restart %s" % svc)
        return True
    sh("sudo -n systemctl reset-failed %s" % svc)
    rc, _, e = sh("sudo -n systemctl restart %s" % svc)
    if rc != 0:
        log(cfg, "restart %s FAILED rc=%d %s" % (svc, rc, e))
        return False
    return True
