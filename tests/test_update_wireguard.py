"""Run the rendered update_wireguard.sh against fake system tools."""

import fcntl
import gzip
import hashlib
import io
import os
import pwd
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

import jinja2

TEMPLATES = Path(__file__).resolve().parents[1] / "templates/update_scripts"
UP = "wg-quick up wg0.conf"
DOWN = "wg-quick down .openwisp/current-conf/wg0.conf"
# The fake tools log their calls, an interface exists if "link-<name>" exists
FAKE_TOOLS = {
    # Allows only the paths of files/sudoers.d/openwisp, "ip" is /usr/sbin/ip
    "sudo": """
case "$1" in
    wg|wg-quick) exec "$@" ;;
    /usr/bin/ip) shift; exec ip "$@" ;;
esac
exit 1""",
    "curl": """
case "${@: -1}" in
    */checksum/*) cat "$STATE/checksum" ;;
    *) cat "$STATE/conf.tar.gz" ;;
esac""",
    "ip": """
[ -e "$STATE/link-${@: -1}" ] || exit 1
[ "$2" = show ] || rm "$STATE/link-${@: -1}" """,
    "wg": "",
    # Runs the real flock, which is found in the rest of PATH
    "flock": """
PATH="${PATH#*:}" exec flock "$@" """,
    # Like the real one, "up" removes the interface if PostUp fails and
    # "down" keeps it if PreDown fails
    "wg-quick": """
# Fails if the script does not hold the lock
flock -n "$STATE/conf/.openwisp/lock" true && exit 1
link="$STATE/link-$(basename "$2" .conf)"
case "$1" in
    strip) cat "$2" ;;
    up)
        [ ! -e "$link" ] && ! grep -q '^PostUp = false' "$2" \\
            && touch "$link" || exit 1
        ! grep -q '^PostUp = kill' "$2" || kill -9 $PPID ;;
    down)
        [ -e "$2" ] && [ -e "$link" ] || exit 1
        ! grep -q '^PreDown = false' "$2" && rm "$link" \\
            && ! grep -q '^PostDown = false' "$2" ;;
esac""",
}


class TestUpdateWireguard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.calls = self.tmp / "calls"
        self.link = self.tmp / "link-wg0"
        for name, content in FAKE_TOOLS.items():
            tool = self.tmp / name
            log = f'echo "{name} $*" >> "$STATE/calls"'
            tool.write_text(f"#!/bin/bash\n{log}{content}\n")
            tool.chmod(0o755)
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(TEMPLATES),
            undefined=jinja2.StrictUndefined,
        )
        self.script = self.tmp / "update_wireguard.sh"
        self.script.write_text(
            env.get_template("update_wireguard.sh.j2").render(
                openwisp_user=pwd.getpwuid(os.geteuid()).pw_name,
                openwisp2_wireguard_logging_level="INFO",
                openwisp2_wireguard_controller_url="https://ctrl.invalid",
                openwisp2_wireguard_vpn_uuid="uuid",
                openwisp2_wireguard_vpn_key="key",
                openwisp2_wireguard_path=str(self.tmp / "conf"),
                openwisp2_wireguard_curl_insecure=False,
                openwisp2_wireguard_vxlan_ipv4_method="link-local",
                openwisp2_wireguard_vxlan_ipv6_method="link-local",
            )
        )
        self.working_dir = self.tmp / "conf/.openwisp"
        self.working_dir.mkdir(parents=True)

    def start(self, config, interface="wg0"):
        """Start the script, which downloads ``config``."""
        config = f"[Interface]\n{config}\n".encode()
        info = tarfile.TarInfo(f"{interface}.conf")
        info.size = len(config)
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            tar.addfile(info, io.BytesIO(config))
        # The same config must have the same checksum
        content = gzip.compress(archive.getvalue(), mtime=0)
        (self.tmp / "conf.tar.gz").write_bytes(content)
        (self.tmp / "checksum").write_text(hashlib.md5(content).hexdigest())
        self.calls.write_text("")
        return subprocess.Popen(
            ["bash", str(self.script), "check_config"],
            env={
                **os.environ,
                "PATH": f"{self.tmp}:{os.environ['PATH']}",
                "STATE": str(self.tmp),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def run_script(self, config, interface="wg0", returncode=0):
        """Return the calls which changed the interface."""
        process = self.start(config, interface)
        output, _ = process.communicate(timeout=30)
        self.assertEqual(process.returncode, returncode, output)
        changes = ("wg ", "wg-quick ", "ip link delete")
        calls = self.calls.read_text().replace(f"{self.tmp}/conf/", "")
        calls = calls.splitlines()
        return [call for call in calls if call.startswith(changes)]

    def test_changed_settings(self):
        restart = [DOWN, UP]
        reload = ["wg-quick strip wg0.conf", "wg syncconf wg0 wg0.conf-wg"]
        cases = (
            ("Address DNS MTU Table PreUp PostUp", restart),
            ("ListenPort PreDown PostDown SaveConfig", reload),
        )
        for settings, calls in cases:
            for setting in settings.split():
                with self.subTest(setting=setting):
                    self.setUp()
                    self.run_script(f"{setting} = 1")
                    self.assertEqual(self.run_script(f"{setting} = 2"), calls)
                    self.assertTrue(self.link.exists())

    def test_recovery_from_failed_restart(self):
        cases = {
            "corrected": ("MTU = 2", "wg0", [DOWN, UP]),
            "reverted": ("MTU = 1", "wg0", [DOWN, UP]),
            "renamed": ("MTU = 2", "wg1", [DOWN, UP.replace("wg0", "wg1")]),
        }
        for name, (config, interface, calls) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.run_script("MTU = 1")
                for _ in range(2):  # Each run tries again
                    calls_made = self.run_script(
                        "MTU = 2\nPostUp = false", returncode=1
                    )
                    self.assertEqual(calls_made, [DOWN, UP])
                self.assertFalse(self.link.exists())
                self.assertEqual(self.run_script(config, interface), calls)

    def test_reverted_after_killed_restart(self):
        self.run_script("MTU = 1")
        self.run_script("MTU = 2\nPostUp = kill", returncode=-9)
        self.assertEqual(self.run_script("MTU = 1"), [DOWN, UP])

    def test_restart_if_down_fails(self):
        delete = "ip link delete dev wg0"
        cases = {
            "PreDown = false": [DOWN, delete, UP],
            "PostDown = false": [DOWN, UP],
            "# missing applied config": [DOWN, delete, UP],
        }
        for line, calls in cases.items():
            with self.subTest(line):
                self.setUp()
                self.run_script(f"MTU = 1\n{line}")
                if "missing" in line:
                    (self.working_dir / "current-conf/wg0.conf").unlink()
                self.assertEqual(self.run_script(f"MTU = 2\n{line}"), calls)
                self.assertTrue(self.link.exists())

    def start_waiting(self):
        """Start the script and return once it waits for the lock."""
        process = self.start("")
        self.addCleanup(process.communicate)
        while "flock " not in self.calls.read_text():
            self.assertIsNone(process.poll())
            time.sleep(0.01)
        return process

    def test_waits_for_running_script(self):
        with (self.working_dir / "lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Like the webhook, which kills only bash and reads the output
            killed = self.start_waiting()
            killed.kill()
            killed.communicate(timeout=5)
            process = self.start_waiting()
            self.assertNotIn("curl", self.calls.read_text())
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertTrue(self.link.exists())
        self.assertIn("--max-time", self.calls.read_text())


if __name__ == "__main__":
    unittest.main()
