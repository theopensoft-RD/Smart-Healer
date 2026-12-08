#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for install-healer.sh, run in its --root test mode: no root, no systemctl, nothing written
outside a temp dir. The expected unit text is the layout read from a live station running healer
v540 (the only difference on purpose: the base unit's ExecStart already names healer.pyz).

The artifact under test is the REAL signed release in dist/ verified against the REAL public key in
selfupdate/healer-release.pub - so this suite also proves the committed key matches the release.

Run:  python3 tests/test_install.py            (from the repo root; needs bash + python-cryptography)
"""
import glob
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
INSTALLER = os.path.join(REPO, "install-healer.sh")
DIST = os.path.join(REPO, "dist")
PUB = os.path.join(REPO, "selfupdate", "healer-release.pub")
SELFUPDATE = os.path.join(REPO, "selfupdate", "healer-selfupdate.sh")
BASH = shutil.which("bash") or "bash"      # on Windows a bare "bash" can resolve to the WSL stub

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
import cryptography as _c
# HOME is rewritten for the installer; pin cryptography so the delegated python still finds it
CRYPTO_PATH = os.path.dirname(os.path.dirname(os.path.abspath(_c.__file__)))

R = []
def check(name, cond):
    R.append((name, bool(cond)))

TMPS = []
def mktmp():
    d = tempfile.mkdtemp(); TMPS.append(d); return d

def posix(p):
    return p.replace("\\", "/")

def rd(p, mode="rb"):
    try:
        with open(p, mode) as f:
            return f.read()
    except Exception:
        return None

def wr(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())


# The node's venv python, stubbed only where a real run would need the node: `selftest` (its exit
# code is the knob) and the first tick (a healthy tick deletes update.pending, which is the signal the
# installer waits for). Everything else - crucially the signature check and --version - goes to a
# real python, so a stub can never approve a forged artifact.
FAKE_PY = """#!/bin/bash
case "$*" in
  *selftest*)
    grep -qF __CAM_IP__ "$HEALER_ENV_PATH" 2>/dev/null && : > "$HOME/.selftest-saw-placeholder"
    exit "${FAKE_SELFTEST_RC:-0}" ;;
  *workers/healer.pyz)
    [ "${FAKE_TICK:-ok}" = ok ] && rm -f "$HEALER_STATE_DIR/update.pending"
    exit 0 ;;
  *) exec "%s" "$@" ;;
esac
"""

GOOD_ENV = ("DEVICE_ID=PAT-T-001\nMODE=RADAR\nSTATION_NAME='Test'\n"
            "RTSP_URL='rtsp://admin:x@192.168.1.64:554/stream0'\nUPLINK=robustel\n")
PLACEHOLDER_ENV = GOOD_ENV.replace("192.168.1.64", "__CAM_IP__")


def make_root(env_text=GOOD_ENV, venv=True):
    root = mktmp()
    home = os.path.join(root, "home", "admin")
    os.makedirs(os.path.join(home, ".config", "pat-smart"))
    if env_text is not None:
        wr(os.path.join(home, ".config", "pat-smart", ".env"), env_text)
    if venv:
        p = os.path.join(home, ".local", "share", "pipx", "venvs", "pat-smart", "bin", "python")
        wr(p, FAKE_PY % posix(sys.executable))
        os.chmod(p, 0o755)
    return root, home


def release(tamper=False, signer=None, sig=True):
    """A copy of dist/ (or a variant of it) to install from with --from-dir."""
    d = mktmp()
    pyz = rd(os.path.join(DIST, "healer.pyz"))
    s = rd(os.path.join(DIST, "healer.pyz.sig"))
    if signer is not None:
        s = signer.sign(pyz)
    if tamper:
        pyz = pyz + b"\n# appended after signing\n"
    wr(os.path.join(d, "healer.pyz"), pyz)
    if sig:
        wr(os.path.join(d, "healer.pyz.sig"), s)
    return d


def install(root, src, *args, **env):
    e = dict(os.environ)
    e["PYTHONPATH"] = CRYPTO_PATH
    e.update(env)
    p = subprocess.run([BASH, INSTALLER, "--root", posix(root), "--from-dir", posix(src)] + list(args),
                       capture_output=True, text=True, env=e, timeout=300)
    return p.returncode, p.stdout + p.stderr


def paths(root, home):
    w = os.path.join(home, ".config", "pat-smart", "workers")
    return {
        "w": w, "state": os.path.join(home, ".local", "state", "pat-smart"),
        "units": os.path.join(root, "etc", "systemd", "system"),
        "sudoers": os.path.join(root, "etc", "sudoers.d", "pat-healer"),
        "pyz": os.path.join(w, "healer.pyz"), "good": os.path.join(w, "healer.pyz.good"),
    }


# ------------------------------------------------------------------ the live layout ----------------
PYV = "/home/admin/.local/share/pipx/venvs/pat-smart/bin/python"
WK = "/home/admin/.config/pat-smart/workers"
EXPECT_UNITS = {
    "pat-fleet-healer.service":
        "[Unit]\nDescription=pat-fleet-healer (ADR-037)\nAfter=network-online.target\n"
        "[Service]\nType=oneshot\nUser=admin\nExecStart=%s %s/healer.pyz\n" % (PYV, WK),
    "pat-fleet-healer.service.d/zipapp.conf":
        "[Service]\nExecStart=\nExecStart=%s %s/healer.pyz\n" % (PYV, WK),
    "pat-fleet-healer.timer":
        "[Unit]\nDescription=run pat-fleet-healer every 60s\n"
        "[Timer]\nOnBootSec=120\nOnUnitActiveSec=60\n[Install]\nWantedBy=timers.target\n",
    "pat-healer-update.service":
        "[Unit]\nDescription=fleet-healer pull self-update (signed, outbound-only)\n"
        "After=network-online.target\nWants=network-online.target\n"
        "[Service]\nType=oneshot\nUser=admin\nExecStart=%s/healer-selfupdate.sh\n" % WK,
    "pat-healer-update.timer":
        "[Unit]\nDescription=run the fleet-healer self-update every 30 min\n"
        "[Timer]\nOnBootSec=10min\nOnUnitActiveSec=30min\nRandomizedDelaySec=20min\nPersistent=true\n"
        "[Install]\nWantedBy=timers.target\n",
}
UNITS = ["pat-smart-radar", "pat-smart-dropler", "pat-smart-stream", "redis-server", "beszel-agent",
         "pat-sig", "pat-sig-stream",
         # SmartPlant IRIV edge boards (healers/edge_services.py)
         "smartplant-edge", "smartplant-console", "smartplant-oled", "mosquitto"]
EDGE_UNITS = ["smartplant-edge", "smartplant-console", "smartplant-oled", "mosquitto"]


def sudo_rules(text):
    return [ln for ln in (text or "").splitlines() if ln.strip() and not ln.startswith("#")]


DIST_PYZ = rd(os.path.join(DIST, "healer.pyz"))
DIST_SHA = hashlib.sha256(DIST_PYZ).hexdigest()

# ------------------------------------------------------------------ K: key + release ----------------
try:
    load_pem_public_key(rd(PUB)).verify(rd(os.path.join(DIST, "healer.pyz.sig")), DIST_PYZ)
    _key_ok = True
except Exception:
    _key_ok = False
check("K1 selfupdate/healer-release.pub verifies the committed dist/ release", _key_ok)
check("K2 the public key is a PUBLIC key (no private material committed)",
      b"PRIVATE" not in (rd(PUB) or b"PRIVATE") and b"BEGIN PUBLIC KEY" in (rd(PUB) or b""))

# ------------------------------------------------------------------ S: static ----------------------
SRC = rd(INSTALLER, "r") or ""
check("S1 bash -n install-healer.sh", subprocess.run([BASH, "-n", INSTALLER]).returncode == 0)
check("S2 no password placeholder or piped sudo password in the installer",
      "__PW__" not in SRC and "sudo -S" not in SRC and not re.search(r"echo [^|\n]*\|\s*sudo", SRC))
check("S3 the installer lifts verify_sig() from the self-updater (one check, not a second weaker one)",
      "sed -n '/^verify_sig(){/,/^}$/p'" in SRC)
_su = rd(SELFUPDATE, "r") or ""
check("S4 the self-updater still defines verify_sig(){ ... } in the liftable form, failing closed",
      len(re.findall(r"^verify_sig\(\)\{$", _su, re.M)) == 1 and "return 2" in _su)

# ------------------------------------------------------------------ C: sudoers vs the code --------
# Every privileged command the healer runs must have its rule, and no rule may exist for a command
# the healer does not run. A new `sudo -n` shape or a new unit in the code fails here first.
_code = {}
for f in glob.glob(os.path.join(REPO, "pat_fleet_healer", "**", "*.py"), recursive=True):
    _code[f] = rd(f, "r") or ""
_sudo_cmds = set()
for f, s in _code.items():
    for m in re.finditer(r'"sudo -n ([^"]+)"', s):
        _sudo_cmds.add(m.group(1))
check("C1 the code's sudo commands are only systemctl reset-failed/restart <unit> and the mmcli reset",
      _sudo_cmds and _sudo_cmds <= {"systemctl reset-failed %s", "systemctl restart %s", "/usr/bin/mmcli -m any --reset"})
_lits = set()
for f, s in _code.items():
    if os.sep + "healers" + os.sep in f or os.sep + "core" + os.sep in f:
        _lits |= set(re.findall(r'"((?:pat-(?:smart|sig)[a-z0-9-]*)|(?:smartplant-[a-z0-9-]+)|mosquitto|redis-server|beszel-agent)"', s))
check("C2 every unit the code names has a sudoers rule (%s)" % ",".join(sorted(_lits - set(UNITS)) or ["ok"]),
      _lits and _lits <= set(UNITS))
check("C3 no rule for a unit the code never names (%s)" % ",".join(sorted(set(UNITS) - _lits) or ["ok"]),
      set(UNITS) <= _lits)
check("C4 the installer's unit list is exactly that set",
      re.search(r'^HEALER_UNITS="([^"]*)"', SRC, re.M) is not None
      and sorted(re.search(r'^HEALER_UNITS="([^"]*)"', SRC, re.M).group(1).split()) == sorted(UNITS))

# ------------------------------------------------------------------ I1: the happy path -------------
root, home = make_root()
P = paths(root, home)
rc, out = install(root, release())
check("I1 good release, clean .env -> exit 0", rc == 0)
for name, want in EXPECT_UNITS.items():
    got = rd(os.path.join(P["units"], *name.split("/")), "r")
    check("I1 %s = the live text" % name, got == want)
_rules = sudo_rules(rd(P["sudoers"], "r"))
_m = re.search(r"NOPASSWD: (\S*/systemctl) reset-failed", _rules[0]) if _rules else None
_S = _m.group(1) if _m else "?"
_want = ["admin ALL=(root) NOPASSWD: %s reset-failed %s, %s restart %s" % (_S, u, _S, u) for u in UNITS]
_want.append("admin ALL=(root) NOPASSWD: /usr/bin/mmcli -m any --reset")
check("I1 sudoers = exactly reset-failed+restart per healer unit + the mmcli reset", _rules == _want)
check("I1 sudoers: radar/stream/redis AND dropler/beszel/pat-sig/pat-sig-stream covered",
      all(any(" restart %s" % u in r for r in _rules) for u in UNITS))
check("I1 sudoers: the four SmartPlant edge units get exactly reset-failed + restart, nothing else",
      all(sum(1 for r in _rules if r.endswith(" restart %s" % u)) == 1 for u in EDGE_UNITS)
      and not any(re.search(r"systemctl (?:start|stop|enable|disable|\*)", r) for r in _rules))
check("I1 healer.pyz = the signed dist/ artifact", rd(P["pyz"]) == DIST_PYZ)
check("I1 healer.pyz.good = the same artifact (after the first tick)", rd(P["good"]) == DIST_PYZ)
check("I1 healer-release.pub installed", rd(os.path.join(P["w"], "healer-release.pub")) == rd(PUB))
check("I1 healer-selfupdate.sh installed byte-identical to selfupdate/",
      rd(os.path.join(P["w"], "healer-selfupdate.sh")) == rd(SELFUPDATE))
check("I1 provenance installed.sha256 = sha256 of healer.pyz (the updater's format)",
      (rd(os.path.join(P["state"], "installed.sha256"), "r") or "").strip() == DIST_SHA)
check("I1 no update.pending left behind (no rollback-impossible later)",
      not os.path.exists(os.path.join(P["state"], "update.pending")))
check("I1 no workers-selfupdate.sh written (Dashboard-Hardware owns it)",
      not os.path.exists(os.path.join(P["w"], "workers-selfupdate.sh")))
check("I1 says signature OK and first tick OK", "signature OK" in out and "first tick OK" in out)
check("I1 enables BOTH timers, after the first tick",
      "skipped: systemctl enable --now pat-fleet-healer.timer pat-healer-update.timer" in out
      and out.index("first tick OK") < out.index("systemctl enable --now"))
check("I1 explicit UPLINK -> no UPLINK warning", "UPLINK is not set" not in out)
check("I1 no stray *.new files", not glob.glob(os.path.join(root, "**", "*.new"), recursive=True))
if os.name != "nt":
    check("I1 sudoers mode 0440", (os.stat(P["sudoers"]).st_mode & 0o777) == 0o440)
    check("I1 healer-selfupdate.sh executable", os.access(os.path.join(P["w"], "healer-selfupdate.sh"), os.X_OK))
rc2, out2 = install(root, release())
check("I1 re-run on the same node -> exit 0, same layout", rc2 == 0 and rd(P["good"]) == DIST_PYZ)

# ------------------------------------------------------------------ V: verification ----------------
for label, src in (("tampered artifact", release(tamper=True)),
                   ("signed by another key", release(signer=Ed25519PrivateKey.generate()))):
    root, home = make_root()
    P = paths(root, home)
    rc, out = install(root, src)
    check("V %s -> exit 2, BAD signature" % label, rc == 2 and "BAD signature" in out)
    check("V %s -> nothing installed (no pyz, no units, no sudoers)" % label,
          not os.path.exists(P["pyz"]) and not os.path.exists(P["units"]) and not os.path.exists(P["sudoers"]))
root, home = make_root()
rc, out = install(root, release(sig=False))
check("V missing .sig -> exit 1, nothing installed", rc == 1 and not os.path.exists(paths(root, home)["pyz"]))
root, home = make_root()
P = paths(root, home)
rc, out = install(root, release(), FAKE_SELFTEST_RC="1")
check("V selftest fails -> exit 2", rc == 2 and "selftest" in out)
check("V selftest fails -> nothing installed", not os.path.exists(P["pyz"]) and not os.path.exists(P["sudoers"]))

# ------------------------------------------------------------------ G: camera placeholder ----------
root, home = make_root(PLACEHOLDER_ENV)
P = paths(root, home)
rc, out = install(root, release())
check("G __CAM_IP__ in .env -> exit 3 (HELD)", rc == 3 and "HELD" in out)
check("G -> names the placeholder and says the timers are NOT enabled",
      "__CAM_IP__" in out and "NOT be enabled" in out)
check("G -> both timers disabled, never enabled", "disable --now pat-fleet-healer.timer pat-healer-update.timer" in out
      and "enable --now" not in out.replace("disable --now", ""))
check("G -> files installed but no tick: no .good, no update.pending",
      os.path.exists(P["pyz"]) and not os.path.exists(P["good"])
      and not os.path.exists(os.path.join(P["state"], "update.pending")))
check("G -> the selftest gate ran WITHOUT the placeholder .env (cannot start a scan)",
      not os.path.exists(os.path.join(home, ".selftest-saw-placeholder")))
check("G -> the .env is untouched", rd(os.path.join(home, ".config", "pat-smart", ".env"), "r") == PLACEHOLDER_ENV)
root, home = make_root(PLACEHOLDER_ENV)
rc, out = install(root, release(), "--allow-camera-scan")
check("G --allow-camera-scan -> exit 0, enabled, still warns", rc == 0 and "__CAM_IP__" in out
      and os.path.exists(paths(root, home)["good"]))

# ------------------------------------------------------------------ U: UPLINK ----------------------
for label, env_text, warns in (
        ("missing", GOOD_ENV.replace("UPLINK=robustel\n", ""), True),
        ("auto", GOOD_ENV.replace("UPLINK=robustel", "UPLINK=auto"), True),
        ("commented out", GOOD_ENV.replace("UPLINK=robustel", "#UPLINK=ec25"), True),
        ("quoted upper-case EC25", GOOD_ENV.replace("UPLINK=robustel", "UPLINK='EC25'"), False),
        ("none", GOOD_ENV.replace("UPLINK=robustel", "UPLINK=none"), False)):
    root, home = make_root(env_text)
    rc, out = install(root, release())
    check("U UPLINK %s -> %s, exit 0" % (label, "warns" if warns else "no warning"),
          rc == 0 and (("UPLINK is not set explicitly" in out) == warns))

# ------------------------------------------------------------------ T: first tick / options --------
root, home = make_root()
P = paths(root, home)
rc, out = install(root, release(), FAKE_TICK="fail")
check("T first tick never completes -> exit 1, both timers disabled, never enabled",
      rc == 1 and "did not complete" in out
      and "disable --now pat-fleet-healer.timer pat-healer-update.timer" in out
      and "enable --now" not in out.replace("disable --now", ""))
check("T -> no .good, and no update.pending left to trip the updater",
      not os.path.exists(P["good"]) and not os.path.exists(os.path.join(P["state"], "update.pending")))
root, home = make_root()
P = paths(root, home)
rc, out = install(root, release(), "--no-enable")
check("T --no-enable -> exit 0, files in place, timers disabled, no tick",
      rc == 0 and os.path.exists(P["pyz"]) and not os.path.exists(P["good"]) and "--no-enable" in out)
root, home = make_root(env_text=None)
rc, out = install(root, release())
check("T no .env yet -> warns (infra healers only), still installs", rc == 0 and "no " in out and ".env yet" in out)
root, home = make_root()
rc, out = install(root, release(), "--bogus")
check("T unknown option -> exit 1", rc == 1)
# a checkout made with CRLF endings would put a self-updater on the node that bash cannot run
_co = mktmp()
shutil.copy(INSTALLER, os.path.join(_co, "install-healer.sh"))
wr(os.path.join(_co, "selfupdate", "healer-selfupdate.sh"), rd(SELFUPDATE).replace(b"\n", b"\r\n"))
shutil.copy(PUB, os.path.join(_co, "selfupdate", "healer-release.pub"))
root, home = make_root()
_p = subprocess.run([BASH, posix(os.path.join(_co, "install-healer.sh")), "--root", posix(root),
                     "--from-dir", posix(release())], capture_output=True, text=True, timeout=120,
                    env=dict(os.environ, PYTHONPATH=CRYPTO_PATH))
check("T CRLF self-updater in the checkout -> exit 1, nothing installed",
      _p.returncode == 1 and "CRLF" in _p.stdout and not os.path.exists(paths(root, home)["pyz"]))

for d in TMPS:
    shutil.rmtree(d, ignore_errors=True)
print("\n=== RESULTS ===")
for n, ok in R:
    print("%-80s %s" % (n, "PASS" if ok else "FAIL"))
print("TOTAL: %d/%d PASS" % (sum(1 for _, ok in R if ok), len(R)))
sys.exit(0 if all(ok for _, ok in R) else 1)
