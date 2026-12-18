import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from surveillance.config import check_secret_key
from surveillance.web import LoginThrottle, validate_ffmpeg_path, validate_model_path

ROOT = Path(__file__).resolve().parents[1]


class SecretKeyTests(unittest.TestCase):
    def test_published_and_short_keys_are_refused(self):
        for key in ("replace-with-a-long-random-secret", "secret", "x" * 31):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                check_secret_key(key)

    def test_long_random_key_is_accepted(self):
        check_secret_key("k3J9-" * 10)


class LoginThrottleTests(unittest.TestCase):
    def test_blocks_after_the_limit_until_the_window_passes(self):
        throttle = LoginThrottle(max_failures=3, window=60)
        for moment in (0, 1, 2):
            self.assertEqual(throttle.retry_after("a", now=moment), 0)
            throttle.failed("a", now=moment)
        self.assertEqual(throttle.retry_after("a", now=3), 57)
        self.assertEqual(throttle.retry_after("b", now=3), 0)
        self.assertEqual(throttle.retry_after("a", now=60.5), 0)  # the first failure expired

    def test_success_clears_the_failures(self):
        throttle = LoginThrottle(max_failures=2, window=60)
        throttle.failed("a", now=0)
        throttle.succeeded("a")
        throttle.failed("a", now=1)
        self.assertEqual(throttle.retry_after("a", now=2), 0)


class ExecutablePathTests(unittest.TestCase):
    def test_only_a_real_ffmpeg_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            disguised = Path(directory) / "ffmpeg"
            disguised.symlink_to("/bin/sh")  # named ffmpeg, but runs a shell
            for value in ("/bin/sh", "sh", str(disguised), "/nonexistent/ffmpeg"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    validate_ffmpeg_path(value)

    @unittest.skipUnless(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                         "ffmpeg is not installed")
    def test_installed_ffmpeg_is_accepted(self):
        validate_ffmpeg_path("ffmpeg")

    def test_model_must_be_a_model_file_in_the_application_outside_its_data(self):
        storage = ROOT / "data"
        validate_model_path("yolov8n.pt", storage)  # official name: downloaded if missing
        for value in ("/tmp/model.pt", "../model.pt", "data/model.pt", "yolov8n.txt",
                      "surveillance/missing.pt"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_model_path(value, storage)


class ServiceAccountTests(unittest.TestCase):
    TEMPLATES = [
        "deploy/systemd/surveillance-camera.service",
        "deploy/systemd/surveillance-camera-whatsapp-bridge.service",
        "deploy/sudoers/surveillance-camera",
        "deploy/cron/surveillance-analytics",
    ]

    def test_templates_name_no_account(self):
        for name in self.TEMPLATES:
            text = (ROOT / name).read_text()
            with self.subTest(name):
                self.assertIn("@SERVICE_USER@", text)
                for line in text.splitlines():
                    if re.match(r"(User|Group)=", line):
                        self.assertEqual(line.split("=", 1)[1], "@SERVICE_USER@")

    def bash(self, script, env=None):
        return subprocess.run(
            ["bash", "-c", f'. "{ROOT}/installation/service-user.sh"; {script}'],
            # Without any WATCHTOWER_* variable the test process may have picked up from a .env.
            capture_output=True, text=True,
            env={**{k: v for k, v in os.environ.items() if not k.startswith("WATCHTOWER_")}, **(env or {})},
        )

    def test_account_comes_from_the_env_file_and_is_filled_into_templates(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, ".env").write_text('APP_USERNAME=admin\nWATCHTOWER_SERVICE_USER="camsvc"\n')
            env = {"WATCHTOWER_APP_ROOT": directory}
            self.assertEqual(self.bash("resolve_service_user", env).stdout.strip(), "camsvc")
            self.assertEqual(self.bash("resolve_service_user other", env).stdout.strip(), "other")
            out = Path(directory, "unit")
            done = self.bash(
                f'render_template "{ROOT}/deploy/systemd/surveillance-camera.service" "{out}" camsvc', env,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("User=camsvc\nGroup=camsvc\n", out.read_text())

    def test_invalid_or_root_accounts_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {"WATCHTOWER_APP_ROOT": directory}
            for value in ("root", "Bad", "a;rm", "../x"):
                with self.subTest(value=value):
                    self.assertNotEqual(self.bash(f"resolve_service_user '{value}'", env).returncode, 0)


if __name__ == "__main__":
    unittest.main()
