"""Run the rendered update_wireguard.sh against fake system tools."""

import gzip
import hashlib
import io
import os
import pwd
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

import jinja2

ROLE_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = "update_scripts/update_wireguard.sh.j2"

# Each fake tool logs its arguments to calls.log and keeps the
# state of an interface in "link-<name>": the file exists only while
# the interface exists and holds the Address and MTU it was brought
# up with.
FAKE_TOOLS = {
    # Like sudo with files/sudoers.d/openwisp: a bare name is resolved
    # through secure_path, where /usr/sbin comes before /usr/bin, and
    # only the paths allowed in the sudoers file are run.
    "sudo": """#!/bin/bash
command="$1"
shift
case "$command" in
    /*) path="$command" ;;
    *)
        path=""
        for dir in /usr/sbin /usr/bin; do
            if [ -e "$FAKE_ROOT$dir/$command" ]; then
                path="$dir/$command"
                break
            fi
        done ;;
esac
case "$path" in
    /usr/bin/wg-quick|/usr/bin/wg|/usr/bin/nmcli|/usr/bin/ip|/usr/sbin/bridge)
        [ -e "$FAKE_ROOT$path" ] && exec "$FAKE_ROOT$path" "$@" ;;
esac
echo "sudo: $command (${path:-not found}) is not allowed" >&2
exit 1
""",
    "curl": """#!/bin/bash
echo "curl $*" >> "$FAKE_STATE/calls.log"
for url; do :; done
case "$url" in
    */checksum/*) md5sum "$FAKE_TARBALL" | cut -d' ' -f1 ;;
    */download-config/*) cat "$FAKE_TARBALL" ;;
    *) exit 22 ;;
esac
""",
    "ip": """#!/bin/bash
echo "ip $*" >> "$FAKE_STATE/calls.log"
case "$1 $2" in
    "link show")
        [ -e "$FAKE_STATE/link-$3" ] && exit 0
        echo "Device \\"$3\\" does not exist." >&2
        exit 1 ;;
    "link delete")
        [ "$3" = dev ] && [ -e "$FAKE_STATE/link-$4" ] || exit 1
        rm "$FAKE_STATE/link-$4" ;;
    *) exit 1 ;;
esac
""",
    # Logs the call, then runs the real flock, which comes after the
    # fake tools in PATH, so a test can see a run waiting for the lock.
    # With FAKE_LOCK_BUSY set, fails like a lock that stays busy.
    # With FAKE_LOCK_WAIT set, waits that many seconds for a busy lock.
    "flock": """#!/bin/bash
echo "flock $*" >> "$FAKE_STATE/calls.log"
[ -n "$FAKE_LOCK_BUSY" ] && exit 1
[ -n "$FAKE_LOCK_WAIT" ] && exec sleep "$FAKE_LOCK_WAIT"
PATH="${PATH#*:}" exec flock "$@"
""",
    "wg": """#!/bin/bash
echo "wg $*" >> "$FAKE_STATE/calls.log"
[ "$1" = syncconf ] && [ -e "$FAKE_STATE/link-$2" ] || exit 1
""",
    "wg-quick": """#!/bin/bash
echo "wg-quick $*" >> "$FAKE_STATE/calls.log"
file="$2"
link="$FAKE_STATE/link-$(basename "$file" .conf)"
case "$1" in
    strip)
        keys='Address|DNS|MTU|Table|PreUp|PostUp|PreDown|PostDown|SaveConfig'
        grep -v -E "^($keys) = " "$file" ;;
    up)
        # Like wg-quick, stop if the interface exists, then delete it
        # on any later failure, then add it, which fails if another
        # run added it meanwhile.
        [ -e "$link" ] && exit 1
        trap 'rm -f "$link"' EXIT
        if [ -n "$FAKE_UP_RELEASE" ]; then
            # Wait until the test lets this run go on.
            touch "$FAKE_STATE/up-waiting"
            for _ in $(seq 3000); do
                [ -e "$FAKE_UP_RELEASE" ] && break
                sleep 0.01
            done
        fi
        (set -C; : > "$link") || exit 1
        grep -E '^(Address|MTU) = ' "$file" > "$link"
        # Like wg-quick, a failing PostUp deletes the interface.
        grep -q '^PostUp = false$' "$file" && exit 1
        trap - EXIT ;;
    down)
        [ -e "$link" ] || exit 1
        # Like wg-quick, a failing PreDown stops before deleting the
        # interface, a failing PostDown runs after deleting it.
        grep -q '^PreDown = false$' "$file" && exit 1
        if grep -q '^SaveConfig = true$' "$file"; then
            # Like wg-quick, save the running settings to the file.
            { echo "[Interface]"; cat "$link"; } > "$file"
        fi
        rm "$link"
        grep -q '^PostDown = false$' "$file" && exit 1
        exit 0 ;;
    *) exit 1 ;;
esac
""",
}

# Where the fake system tools are installed, like on Debian and Ubuntu.
SYSTEM_TOOLS = {
    "/usr/bin/ip": "ip",
    "/usr/sbin/ip": "ip",
    "/usr/bin/wg": "wg",
    "/usr/bin/wg-quick": "wg-quick",
}


# Values of the settings applied only by "wg-quick up", which must
# restart the interface when they change.
RESTART_CHANGES = {
    "Address": ("10.0.0.1/24", "10.0.1.1/24"),
    "DNS": ("10.0.0.53", "10.0.1.53"),
    "MTU": (1420, 1380),
    "Table": ("auto", "off"),
    "PreUp": ("true", "echo pre-up"),
    "PostUp": ("true", "echo post-up"),
}
# Values of the settings used only by "wg-quick down", which must not
# restart the interface when they change.
RELOAD_CHANGES = {
    "PreDown": ("true", "echo pre-down"),
    "PostDown": ("true", "echo post-down"),
    "SaveConfig": ("false", "true"),
}


def make_config(peer="peer-a", **settings):
    """Return a config; a setting set to None is left out."""
    interface = {
        "Address": "10.0.0.1/24",
        "ListenPort": 51820,
        "MTU": 1420,
        "PostUp": "true",
        "PrivateKey": "private-key",
    }
    interface.update(settings)
    lines = ["[Interface]"]
    lines += [f"{k} = {v}" for k, v in interface.items() if v is not None]
    lines += [
        "",
        "[Peer]",
        "AllowedIPs = 10.0.0.2/32",
        f"PublicKey = {peer}",
        "",
    ]
    return "\n".join(lines)


class TestUpdateWireguard(unittest.TestCase):
    def setUp(self):
        self.make_environment()

    def make_environment(self):
        tmp = tempfile.TemporaryDirectory(prefix="update-wireguard.")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.conf_dir = self.tmp / "conf"
        self.state = self.tmp / "state"
        fake_bin = self.tmp / "bin"
        for directory in (self.conf_dir, self.state, fake_bin):
            directory.mkdir()
        for name, content in FAKE_TOOLS.items():
            tool = fake_bin / name
            tool.write_text(content)
            tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        fake_root = self.tmp / "root"
        for path, name in SYSTEM_TOOLS.items():
            system_tool = fake_root / path.lstrip("/")
            system_tool.parent.mkdir(parents=True, exist_ok=True)
            system_tool.symlink_to(fake_bin / name)
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(ROLE_DIR / "templates"),
            undefined=jinja2.StrictUndefined,
        )
        self.script = self.tmp / "update_wireguard.sh"
        self.script.write_text(
            env.get_template(TEMPLATE).render(
                openwisp_user=pwd.getpwuid(os.geteuid()).pw_name,
                openwisp2_wireguard_logging_level="INFO",
                openwisp2_wireguard_controller_url="https://ctrl.invalid",
                openwisp2_wireguard_vpn_uuid="vpn-uuid",
                openwisp2_wireguard_vpn_key="vpn-key",
                openwisp2_wireguard_path=str(self.conf_dir),
                openwisp2_wireguard_curl_insecure=False,
                openwisp2_wireguard_vxlan_ipv4_method="link-local",
                openwisp2_wireguard_vxlan_ipv6_method="link-local",
            )
        )
        self.env = dict(
            os.environ,
            PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            FAKE_ROOT=str(fake_root),
            FAKE_STATE=str(self.state),
            FAKE_TARBALL=str(self.tmp / "conf.tar.gz"),
        )
        self.new_file = f"{self.conf_dir}/wg0.conf"
        applied_dir = self.conf_dir / ".openwisp" / "current-conf"
        self.applied_file = applied_dir / "wg0.conf"

    def serve(self, config, interface="wg0"):
        """Serve config as the VPN configuration."""
        # Like the controller, the same config gives the same tarball
        # and checksum: timestamps are fixed.
        data = config.encode()
        info = tarfile.TarInfo(f"{interface}.conf")
        info.size = len(data)
        info.mode = 0o600
        tarball = self.tmp / "conf.tar.gz"
        with gzip.GzipFile(tarball, "wb", mtime=0) as archive:
            with tarfile.open(fileobj=archive, mode="w") as tar:
                tar.addfile(info, io.BytesIO(data))

    def update(self, config, expect_success=True, interface="wg0"):
        """Serve config as the VPN configuration and run the script."""
        self.serve(config, interface)
        # The calls made to the fake tools during this run are returned.
        log = self.state / "calls.log"
        log.write_text("")
        result = subprocess.run(
            ["bash", str(self.script), "check_config"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        self.output = result.stdout
        succeeded = result.returncode == 0
        self.assertEqual(succeeded, expect_success, result.stdout)
        return log.read_text().splitlines()

    def link(self, interface="wg0"):
        """Return the settings of interface, or None if it does not exist."""
        link = self.state / f"link-{interface}"
        if not link.exists():
            return None
        lines = link.read_text().splitlines()
        return dict(line.split(" = ", 1) for line in lines)

    def assert_link_mtu(self, mtu, interface="wg0"):
        link = self.link(interface)
        message = f"{interface} does not exist\n{self.output}"
        self.assertIsNotNone(link, message)
        self.assertEqual(link["MTU"], str(mtu), self.output)

    def start(self, stderr=subprocess.STDOUT, **env):
        """Run the script in the background and return its process."""
        process = subprocess.Popen(
            ["bash", str(self.script), "check_config"],
            env=dict(self.env, **env),
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )

        def stop():
            # Also stop the fake tools the script is waiting for, which
            # may outlive the script.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()

        self.addCleanup(stop)
        return process

    def wait_for(self, condition, timeout=30):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "Timed out")
            time.sleep(0.01)

    def restart_calls(self, calls):
        return [
            call
            for call in calls
            if call.startswith(("wg ", "wg-quick ", "ip link delete "))
        ]

    def test_wg_quick_up_setting_change_restarts_interface(self):
        for key, (old, new) in RESTART_CHANGES.items():
            with self.subTest(key=key):
                self.make_environment()
                self.update(make_config(**{key: old}))
                calls = self.update(make_config(**{key: new}))
                self.assertEqual(
                    self.restart_calls(calls),
                    [
                        f"wg-quick down {self.applied_file}",
                        f"wg-quick up {self.new_file}",
                    ],
                )
                self.assertIsNotNone(self.link(), self.output)

    def test_wg_quick_down_setting_change_reloads_without_restart(self):
        for key, (old, new) in RELOAD_CHANGES.items():
            with self.subTest(key=key):
                self.make_environment()
                self.update(make_config(**{key: old}))
                calls = self.update(make_config(**{key: new}))
                self.assertEqual(
                    self.restart_calls(calls),
                    [
                        f"wg-quick strip {self.new_file}",
                        f"wg syncconf wg0 {self.new_file}-wg",
                    ],
                )
                self.assertIsNotNone(self.link(), self.output)

    def test_mtu_change_applies_new_mtu(self):
        self.update(make_config(MTU=1420))
        self.update(make_config(MTU=1380))
        self.assert_link_mtu(1380)

    def test_overlapping_runs_apply_mtu_change(self):
        self.update(make_config(MTU=1420))
        self.serve(make_config(MTU=1380))
        release = self.tmp / "release"
        log = self.state / "calls.log"
        log.write_text("")
        first = self.start(FAKE_UP_RELEASE=str(release))
        # The first run waits in "wg-quick up" after checking that the
        # interface does not exist.
        self.wait_for(lambda: (self.state / "up-waiting").exists())
        # The first run holds the lock: the real flock cannot take it.
        lock = self.conf_dir / ".openwisp" / "lock"
        held = subprocess.run(["flock", "-n", str(lock), "true"])
        self.assertNotEqual(held.returncode, 0, "The first run holds no lock")
        second = self.start()

        def waiting_or_finished():
            # Both runs have called flock, the second waits for the lock
            # of the first, or the second has finished.
            calls = log.read_text().splitlines()
            flock_calls = [call for call in calls if call.startswith("flock ")]
            return len(flock_calls) >= 2 or second.poll() is not None

        self.wait_for(waiting_or_finished)
        release.touch()
        outputs = [run.communicate(timeout=60)[0] for run in (first, second)]
        self.output = "".join(outputs)
        # The second run waited for the lock instead of giving up.
        exit_codes = [first.returncode, second.returncode]
        self.assertEqual(exit_codes, [0, 0], self.output)
        self.assert_link_mtu(1380)
        checksum = hashlib.md5((self.tmp / "conf.tar.gz").read_bytes())
        self.assertEqual(
            (self.conf_dir / ".openwisp" / "checksum").read_text().strip(),
            checksum.hexdigest(),
            self.output,
        )

    def test_busy_lock_stops_run(self):
        self.env["FAKE_LOCK_BUSY"] = "1"
        calls = self.update(make_config(), expect_success=False)
        self.assertIn("flock -w 60 9", calls)
        self.assertIn(
            "[ERROR] - Another run of this script is still in progress",
            self.output,
        )
        self.assertFalse([c for c in calls if c.startswith("curl ")], calls)
        self.assertIsNone(self.link(), self.output)

    def test_killed_run_waiting_for_lock_closes_output(self):
        # Like the webhook (vpn_updater.py), which kills only bash on
        # timeout, then reads the output until no process holds it.
        log = self.state / "calls.log"
        log.write_text("")
        run = self.start(stderr=subprocess.PIPE, FAKE_LOCK_WAIT="30")
        self.wait_for(lambda: "flock -w 60 9" in log.read_text().splitlines())
        run.kill()
        try:
            run.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.fail("flock still holds the output of the killed run")

    def test_curl_calls_have_time_limits(self):
        calls = self.update(make_config())
        curl_calls = [c.split() for c in calls if c.startswith("curl ")]
        # The checksum and the config are downloaded.
        self.assertEqual(len(curl_calls), 2, calls)
        for args in curl_calls:
            self.assertIn("--connect-timeout", args)
            self.assertIn("--max-time", args)

    def test_peer_change_reloads_without_restart(self):
        self.update(make_config(peer="peer-a"))
        calls = self.update(make_config(peer="peer-b"))
        self.assertEqual(
            self.restart_calls(calls),
            [
                f"wg-quick strip {self.new_file}",
                f"wg syncconf wg0 {self.new_file}-wg",
            ],
        )
        self.assert_link_mtu(1420)

    def test_corrected_config_recovers_failed_restart(self):
        self.update(make_config(MTU=1420))
        bad_post_up = make_config(MTU=1380, PostUp="false")
        self.update(bad_post_up, expect_success=False)
        self.assertIsNone(self.link())
        calls = self.update(make_config(MTU=1380))
        self.assertIn("Bringing up missing interface wg0", self.output)
        self.assertNotIn(f"wg-quick down {self.applied_file}", calls)
        self.assertIn(f"wg-quick up {self.new_file}", calls)
        self.assert_link_mtu(1380)

    def test_reverted_config_recovers_failed_restart(self):
        self.update(make_config(MTU=1420))
        original = (self.tmp / "conf.tar.gz").read_bytes()
        bad_post_up = make_config(MTU=1380, PostUp="false")
        self.update(bad_post_up, expect_success=False)
        self.assertIsNone(self.link())
        calls = self.update(make_config(MTU=1420))
        # The reverted config has the checksum of the applied one.
        self.assertEqual((self.tmp / "conf.tar.gz").read_bytes(), original)
        self.assertNotIn("Configuration has not changed", self.output)
        self.assertIn(f"wg-quick up {self.new_file}", calls)
        self.assert_link_mtu(1420)

    def test_missing_applied_config_deletes_interface(self):
        self.update(make_config(MTU=1420, SaveConfig="true"))
        self.applied_file.unlink()
        calls = self.update(make_config(MTU=1380, SaveConfig="true"))
        self.assertIn("ip link delete dev wg0", calls)
        self.assertFalse(
            [call for call in calls if call.startswith("wg-quick down")], calls
        )
        self.assertIn(f"wg-quick up {self.new_file}", calls)
        self.assert_link_mtu(1380)
        # SaveConfig of the old interface did not overwrite the new file.
        self.assertEqual(
            self.applied_file.read_text(),
            make_config(MTU=1380, SaveConfig="true"),
        )

    def test_failing_pre_down_deletes_interface(self):
        self.update(make_config(MTU=1420, PreDown="false"))
        calls = self.update(make_config(MTU=1380, PreDown="false"))
        self.assertIn("[WARNING] - wg-quick down failed for wg0.", self.output)
        self.assertEqual(
            self.restart_calls(calls),
            [
                f"wg-quick down {self.applied_file}",
                "ip link delete dev wg0",
                f"wg-quick up {self.new_file}",
            ],
        )
        self.assert_link_mtu(1380)

    def test_failing_post_down_brings_up_new_config(self):
        self.update(make_config(MTU=1420, PostDown="false"))
        calls = self.update(make_config(MTU=1380, PostDown="false"))
        self.assertIn("[WARNING] - wg-quick down failed for wg0.", self.output)
        self.assertEqual(
            self.restart_calls(calls),
            [
                f"wg-quick down {self.applied_file}",
                f"wg-quick up {self.new_file}",
            ],
        )
        self.assert_link_mtu(1380)

    def test_renamed_interface_replaces_failed_restart(self):
        self.update(make_config(MTU=1420))
        bad_post_up = make_config(MTU=1380, PostUp="false")
        self.update(bad_post_up, expect_success=False)
        self.assertIsNone(self.link())
        calls = self.update(make_config(MTU=1380), interface="wg1")
        # The config of wg0 left by the failed run is not applied again.
        self.assertNotIn(f"wg-quick up {self.new_file}", calls)
        self.assertIsNone(self.link())
        self.assert_link_mtu(1380, interface="wg1")


if __name__ == "__main__":
    unittest.main()
