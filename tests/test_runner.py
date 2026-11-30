"""Check the reviewed Molecule entry point and role lookup."""

import contextlib
import io
import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


class TestRunner(unittest.TestCase):
    def test_molecule_receives_the_selected_scenario_and_role_path(self):
        runner = runpy.run_path("runtests")
        arguments = ["runtests", "--scenario-name=default"]

        def execute(command, env):
            roles = Path(env["ANSIBLE_ROLES_PATH"].split(os.pathsep)[0])
            self.assertEqual(
                (roles / "openwisp.wireguard_openwisp").resolve(), Path.cwd()
            )
            expected = ["molecule", "test", "--scenario-name=default"]
            self.assertEqual(command, expected)
            return 0

        with patch.object(sys, "argv", arguments), patch(
            "subprocess.call", side_effect=execute
        ):
            self.assertEqual(runner["main"](), 0)

    def test_rejects_unreviewed_molecule_options(self):
        runner = runpy.run_path("runtests")
        cases = (
            ["--destroy=never"],
            ["tests.test_example"],
            ["--scenario-name=default", "--scenario-name=local"],
            ["--scenario-name=local", "--syntax-check"],
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                with patch.object(sys, "argv", ["runtests", *arguments]):
                    with patch("subprocess.call") as call:
                        with contextlib.redirect_stderr(io.StringIO()):
                            self.assertEqual(runner["main"](), 2)
                            call.assert_not_called()

    def test_syntax_check_runs_without_a_container(self):
        runner = runpy.run_path("runtests")
        with patch.object(sys, "argv", ["runtests", "--syntax-check"]):
            with patch("subprocess.call", return_value=0) as call:
                self.assertEqual(runner["main"](), 0)
        self.assertEqual(
            call.call_args.args[0],
            [
                "ansible-playbook",
                "--syntax-check",
                "-i",
                "localhost,",
                "molecule/resources/converge.yml",
            ],
        )

    def test_default_scenario_uses_review_distribution_and_interpreter(self):
        runner = runpy.run_path("runtests")
        missing = {"MOLECULE_DISTRO": "", "ANSIBLE_PYTHON_INTERPRETER": ""}
        with patch.dict(os.environ, missing):
            with patch.object(sys, "argv", ["runtests"]):
                with patch("subprocess.call", return_value=0) as call:
                    self.assertEqual(runner["main"](), 0)
        self.assertEqual(call.call_args.args[0], ["molecule", "test"])
        env = call.call_args.kwargs["env"]
        self.assertEqual(env["MOLECULE_DISTRO"], "ubuntu2404")
        self.assertEqual(
            call.call_args.kwargs["env"]["ANSIBLE_PYTHON_INTERPRETER"],
            "/usr/bin/python3",
        )

    def test_default_scenario_preserves_selected_environment(self):
        runner = runpy.run_path("runtests")
        selected = {
            "MOLECULE_DISTRO": "debian13",
            "ANSIBLE_PYTHON_INTERPRETER": "/custom/python",
        }
        with patch.dict(os.environ, selected):
            with patch.object(sys, "argv", ["runtests"]):
                with patch("subprocess.call", return_value=0) as call:
                    self.assertEqual(runner["main"](), 0)
        for key, value in selected.items():
            self.assertEqual(call.call_args.kwargs["env"][key], value)

    def test_local_scenario_is_accepted(self):
        runner = runpy.run_path("runtests")
        with patch.object(sys, "argv", ["runtests", "--scenario-name=local"]):
            with patch("subprocess.call", return_value=0) as call:
                self.assertEqual(runner["main"](), 0)
        expected = ["molecule", "test", "--scenario-name=local"]
        self.assertEqual(call.call_args.args[0], expected)

    def test_full_entrypoint_also_runs_runner_regressions(self):
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 0
                with patch("subprocess.call", return_value=0):
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        run.assert_called_once_with(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_runner.py",
            ]
        )

    def test_runner_regressions_can_run_without_molecule(self):
        with patch.object(sys, "argv", ["runtests", "--runner-tests"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 0
                with patch("subprocess.call") as call:
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        run.assert_called_once()
        call.assert_not_called()

    def test_failing_runner_regressions_stop_the_full_run(self):
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 1
                with patch("subprocess.call") as call:
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 1)
        call.assert_not_called()
