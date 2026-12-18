"""PTZ axis inversion: motors.invert_x/invert_y belong to the motor daemon.

motors-daemon applies motors.invert_x/invert_y from /etc/thingino.json to
every request in its logical frame (relative and absolute moves, continuous
moves, and the position it reports), the v2 daemon (engine.c's mirror()) as
the old one did. The ONVIF layer must pass its coordinates through unmirrored,
or an inverted axis is inverted twice. onvif.json's pan_inverted/tilt_inverted
stay an ONVIF-only mirror, on every verb.

Each case runs twice: with the template's v2 command lines, and with the old
single-letter lines that thingino-firmware writes into onvif.json on builds
that keep the old daemon.

Each case runs the built onvif_simple_server as a CGI in a private mount
namespace, where overlays give it a /bin/motors that logs its arguments and
reports a fixed position, and an /etc/thingino.json with the motors block.
Skipped where an unprivileged user and mount namespace is not available.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_conformance_cgi import PASS, ROOT, SERVER, USER, envelope, wsse  # noqa: E402

POSITION = "2000,400"  # what the fake daemon reports: x 2000 of 7850, y 400 of 1800
GENERIC = "http://www.onvif.org/ver10/tptz/PanTiltSpaces"

# The old daemon's command lines, as thingino-firmware's thingino-onvif.mk
# writes them over the template's on builds without motors v2.
V1_PTZ = {
    "get_position": "/bin/motors -p",
    "is_moving": "/bin/motors -b",
    "goto_home_position": "/bin/motors -d b",
    "jump_to_abs": "/bin/motors -d h -x %f -y %f",
    "jump_to_rel": "/bin/motors -d g -x %f -y %f",
    "move_both": "/bin/motors -d h -x %f -y %f",
    "move_stop": "/bin/motors -d s",
    "move_x": "/bin/motors -d h -x %f",
    "move_y": "/bin/motors -d h -y %f",
}
V1_DROP = ("move_x_speed", "move_y_speed", "move_both_speed")

FAKE_MOTORS = """#!/bin/sh
echo "$*" >> "{log}"
case "$1" in
	-p | position) echo "{pos}" ;;
	-j) echo '{{"status":"0","xpos":"{x}","ypos":"{y}"}}' ;;
	-b | busy) echo 0 ;;
esac
exit 0
"""

# Runs in a child: enter a user and mount namespace, overlay /etc and the
# directory /bin/motors resolves to, then run the server once per request.
CHILD = r"""
import json, os, subprocess, sys
from pathlib import Path
work, server, conf, requests = Path(sys.argv[1]), sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
uid, gid = os.geteuid(), os.getegid()
try:
    os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS)
    Path("/proc/self/setgroups").write_text("deny")
    Path("/proc/self/uid_map").write_text(f"0 {uid} 1")
    Path("/proc/self/gid_map").write_text(f"0 {gid} 1")
    for name, lower in (("etc", "/etc"), ("bin", os.path.realpath("/bin"))):
        up, wk = work / f"{name}-up", work / f"{name}-wk"
        up.mkdir(); wk.mkdir()
        subprocess.run(["mount", "-t", "overlay", "overlay", "-o",
                        f"lowerdir={lower},upperdir={up},workdir={wk}", lower],
                       check=True, capture_output=True)
except (OSError, subprocess.CalledProcessError) as e:
    print(json.dumps({"skip": f"no private mount namespace with overlays ({e})"}))
    sys.exit(0)
Path("/etc/thingino.json").write_text((work / "thingino.json").read_text())
motors = Path("/bin/motors")
motors.write_text((work / "motors").read_text())
motors.chmod(0o755)
out = []
for service, body in requests:
    log = work / "motors.log"
    log.write_text("")
    env = {"PATH": "/usr/bin:/bin", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(body)),
           "CONTENT_TYPE": "application/soap+xml", "SCRIPT_NAME": f"/onvif/{service}",
           "REQUEST_URI": f"/onvif/{service}"}
    r = subprocess.run([server, "-c", conf, service], input=body.encode(), env=env,
                       cwd=str(work / "res"), capture_output=True, timeout=20)
    out.append({"body": r.stdout.decode(errors="replace"), "motors": log.read_text().splitlines()})
print(json.dumps({"results": out}))
"""


def move(op, inner):
    return ("ptz_service", envelope("ptz_service", op, "<ProfileToken>Profile_0</ProfileToken>" + inner, wsse()))


def pantilt(tag, x, y, space):
    return f'<{tag}><tt:PanTilt x="{x}" y="{y}" space="{GENERIC}/{space}"/></{tag}>'


REQUESTS = [
    ("ptz_service", envelope("ptz_service", "GetStatus", "<ProfileToken>Profile_0</ProfileToken>", wsse())),
    move("AbsoluteMove", pantilt("Position", 0.5, 0.5, "PositionGenericSpace")),
    move("ContinuousMove", pantilt("Velocity", 0, 0.5, "VelocityGenericSpace")),
    move("ContinuousMove", pantilt("Velocity", 0.5, 0, "VelocityGenericSpace")),
    move("RelativeMove", pantilt("Translation", 0.1, 0.1, "TranslationGenericSpace")),
    move("RelativeMove", pantilt("Translation", 0.1, 0.1, "TranslationSpaceFov")),
]


@unittest.skipUnless(SERVER.exists(), f"build the server first ({SERVER} not found)")
@unittest.skipUnless(hasattr(os, "unshare"), "os.unshare needs Python 3.12")
class PtzAxisInversionTest(unittest.TestCase):
    def run_case(self, motors_block, cli, onvif_ptz=None):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "res").symlink_to(ROOT / "res")
            x, y = POSITION.split(",")
            (work / "motors").write_text(FAKE_MOTORS.format(log=work / "motors.log", pos=POSITION, x=x, y=y))
            (work / "thingino.json").write_text(json.dumps({"motors": motors_block}))
            conf = json.loads((ROOT / "res" / "onvif.json").read_text())
            conf.setdefault("server", {}).update({"username": USER, "password": PASS, "log_level": "FATAL"})
            ptz = conf.setdefault("ptz", {})
            if cli == "v1":
                ptz.update(V1_PTZ)
                for k in V1_DROP:
                    ptz.pop(k, None)
            ptz.update(onvif_ptz or {})
            (work / "onvif.json").write_text(json.dumps(conf))
            r = subprocess.run([sys.executable, "-c", CHILD, str(work), str(SERVER), str(work / "onvif.json"),
                                json.dumps(REQUESTS)], capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout.strip().splitlines()[-1])
            if "skip" in data:
                self.skipTest(data["skip"])
            return data["results"]

    @staticmethod
    def status_pantilt(result):
        m = re.search(r'<tt:PanTilt[^>]*\bx="([-0-9.]+)"[^>]*\by="([-0-9.]+)"', result["body"])
        return (float(m.group(1)), float(m.group(2))) if m else None

    @staticmethod
    def motors_arg(result, verb, cli, axis):
        """Pan (axis 0) or tilt (1) of the first logged call of a verb: v1 '-d h|g -x N -y N', v2 'verb X Y'."""
        for line in result["motors"]:
            if cli == "v1":
                if line.startswith(verb):
                    m = re.search(r"-%s (-?[0-9.]+)" % "xy"[axis], line)
                    if m:
                        return float(m.group(1))
            elif line.split(" ", 1)[0] == verb:
                nums = re.findall(r"(?<![-\w])-?[0-9]+(?:\.[0-9]+)?", line)
                if len(nums) >= 2:
                    return float(nums[axis])
        return None

    def check(self, results, cli, pan_mirrored=False, tilt_mirrored=False):
        status, absolute, continuous, continuous_pan, relative, fov = results
        goto, cont, move = ("-d h", "-d h", "-d g") if cli == "v1" else ("goto", "continuous", "move")
        # The fake daemon is below the middle of both travels (2000 of 7850, 400 of 1800).
        pt = self.status_pantilt(status)
        self.assertIsNotNone(pt, status["body"][:400])
        self.assertEqual(pt[0] > 0, pan_mirrored, f"GetStatus pan {pt[0]}")
        self.assertEqual(pt[1] > 0, tilt_mirrored, f"GetStatus tilt {pt[1]}")
        # Pan and tilt +0.5 are three quarters of the travel (5887, 1350), or their mirror.
        self.assertAlmostEqual(self.motors_arg(absolute, goto, cli, 0), 1962 if pan_mirrored else 5887,
                               delta=1, msg=absolute["motors"])
        self.assertAlmostEqual(self.motors_arg(absolute, goto, cli, 1), 450 if tilt_mirrored else 1350,
                               delta=1, msg=absolute["motors"])
        # Velocity up, then right: v1 runs to the far end of the travel (1800, 7850) or its mirror,
        # v2 sends a positive speed or its mirror.
        for r, axis, mirrored, end in ((continuous, 1, tilt_mirrored, 1800), (continuous_pan, 0, pan_mirrored, 7850)):
            c = self.motors_arg(r, cont, cli, axis)
            self.assertIsNotNone(c, r["motors"])
            if cli == "v1":
                self.assertAlmostEqual(c, 0 if mirrored else end, delta=1, msg=r["motors"])
            else:
                self.assertNotEqual(c, 0, r["motors"])
                self.assertEqual(c < 0, mirrored, f"ContinuousMove {'xy'[axis]} speed {c}")
        # A translation right and up is a positive logical delta on each axis, or its mirror,
        # in the generic space and in the FOV space.
        for name, r in (("generic", relative), ("FOV", fov)):
            for axis, mirrored in ((0, pan_mirrored), (1, tilt_mirrored)):
                d = self.motors_arg(r, move, cli, axis)
                self.assertIsNotNone(d, r["motors"])
                self.assertNotEqual(d, 0, r["motors"])
                self.assertEqual(d < 0, mirrored, f"RelativeMove {name} {'xy'[axis]} {d}")

    def each_cli(self, motors, onvif_ptz=None, **mirrored):
        for cli in ("v2", "v1"):
            with self.subTest(cli=cli):
                self.check(self.run_case(motors, cli, onvif_ptz), cli, **mirrored)

    def test_profile_inversion_is_left_to_the_daemon(self):
        motors = {"steps_pan": 7850, "steps_tilt": 1800, "invert_x": True, "invert_y": True}
        self.each_cli(motors)

    def test_no_inversion_maps_straight(self):
        motors = {"steps_pan": 7850, "steps_tilt": 1800, "invert_x": False, "invert_y": False}
        self.each_cli(motors)

    def test_onvif_override_mirrors_every_verb(self):
        motors = {"steps_pan": 7850, "steps_tilt": 1800}
        self.each_cli(motors, onvif_ptz={"tilt_inverted": True}, tilt_mirrored=True)
        self.each_cli(motors, onvif_ptz={"pan_inverted": True}, pan_mirrored=True)


if __name__ == "__main__":
    unittest.main()
