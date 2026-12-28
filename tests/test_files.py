"""Syntax checks for the files that only a real install would load.
Run: python3 -m unittest discover tests"""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

STICK = Path(__file__).resolve().parents[1] / "stick"
ROOT = STICK / "root"

try:
    import yaml
except ImportError:
    yaml = None


class FileTests(unittest.TestCase):
    def test_json_and_xml_parse(self):
        json.loads((ROOT / "etc/claude-code/managed-settings.json").read_text())
        ET.parse(ROOT / "etc/xdg/t3os/openbox-menu.xml")

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_yaml_parses_and_every_placeholder_is_filled_in(self):
        text = (STICK / "autoinstall.yaml").read_text()
        filled = set(re.findall(r'"(@[A-Z_]+@)"', (STICK / "build.sh").read_text()))
        filled |= set(re.findall(r"@[A-Z_]+@", (STICK / "early.sh").read_text()))
        self.assertLessEqual(set(re.findall(r"@[A-Z_]+@", text)), filled)
        config = yaml.safe_load(re.sub(r"@[A-Z_]+@", "x", text))
        self.assertEqual(config["version"], 1)
        yaml.safe_load((ROOT / "etc/cloud/cloud.cfg.d/99-t3os.cfg").read_text())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd")
    def test_systemd_accepts_the_units(self):
        for scope in ("system", "user"):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                # /bin/true stands in for programs that only a box has.
                for unit in (ROOT / "etc/systemd" / scope).glob("*.*"):
                    if unit.is_file():
                        Path(tmp, unit.name).write_text(re.sub(
                            r"^(Exec\w+=-?)/usr/(local/s?bin|local/lib/t3os|s?bin)/\S+", r"\1/bin/true", unit.read_text(), flags=re.M))
                units = sorted(map(str, Path(tmp).iterdir()))
                result = subprocess.run(["systemd-analyze", f"--{scope}", "verify", "--man=no", *units],
                                        capture_output=True, text=True)
                ours = [line for line in result.stderr.splitlines() if tmp in line or
                        any(line.startswith(Path(u).name + ":") for u in units)]
                self.assertEqual(ours, [])

    @unittest.skipUnless(shutil.which("apt-config"), "needs apt")
    def test_apt_sets_the_dpkg_lock_timeout(self):
        """Concurrent apt-get installs wait for the dpkg lock instead of failing immediately."""
        with tempfile.NamedTemporaryFile("w", suffix=".conf") as conf:
            conf.write(f'Dir::Etc::main "/dev/null";\nDir::Etc::parts "{ROOT}/etc/apt/apt.conf.d";\n')
            conf.flush()
            result = subprocess.run(
                ["apt-config", "dump", "DPkg::Lock::Timeout"],
                env={"PATH": "/usr/bin:/bin", "APT_CONFIG": conf.name},
                capture_output=True, text=True, check=True,
            )
        self.assertEqual(result.stderr, "")
        self.assertIn('DPkg::Lock::Timeout "600";', result.stdout.splitlines())

    @unittest.skipUnless(shutil.which("apt-get"), "needs apt")
    def test_apt_get_waits_for_the_dpkg_lock(self):
        """A second apt-get install waits while another process holds the dpkg frontend lock."""
        import fcntl
        import select

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for sub in ("dpkg/updates", "dpkg/info", "lists/partial", "cache/archives/partial", "sources.list.d", "preferences.d"):
                (state / sub).mkdir(parents=True)
            (state / "dpkg/status").write_text("")
            (state / "sources.list").write_text("")
            conf = state / "apt.conf"
            conf.write_text(
                f'Dir::State "{state}";\n'
                f'Dir::State::status "{state}/dpkg/status";\n'
                f'Dir::State::lists "{state}/lists";\n'
                f'Dir::Cache "{state}/cache";\n'
                f'Dir::Cache::archives "{state}/cache/archives";\n'
                'Dir::Etc::main "/dev/null";\n'
                f'Dir::Etc::sourcelist "{state}/sources.list";\n'
                f'Dir::Etc::sourceparts "{state}/sources.list.d";\n'
                f'Dir::Etc::preferencesparts "{state}/preferences.d";\n'
                f'Dir::Etc::parts "{ROOT}/etc/apt/apt.conf.d";\n'
            )
            lock_path = state / "dpkg/lock-frontend"
            lock_path.touch()
            with open(lock_path, "r+") as lock:
                fcntl.lockf(lock, fcntl.LOCK_EX)
                proc = subprocess.Popen(
                    ["apt-get", "install", "-y"],
                    env={"PATH": "/usr/bin:/bin", "APT_CONFIG": str(conf), "LC_ALL": "C"},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    ready, _, _ = select.select([proc.stdout], [], [], 10)
                    line = proc.stdout.readline() if ready else ""
                    waiting = proc.poll() is None
                finally:
                    fcntl.lockf(lock, fcntl.LOCK_UN)
            try:
                out, err = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            self.assertIn("Waiting for cache lock", line, err)
            self.assertTrue(waiting, err)
            self.assertEqual(proc.returncode, 0, out + err)

    def test_programs_are_executable_in_git(self):
        """late.sh sets the modes at the install, but an update takes them from Git (UPDATING.md)."""
        for folder in ("usr/local/bin", "usr/local/sbin", "etc/networkd-dispatcher/routable.d", "etc/update-motd.d"):
            for path in (ROOT / folder).iterdir():
                self.assertTrue(path.stat().st_mode & 0o100, path)

    def test_background_job_command_keeps_shell_variables(self):
        # Without the option, systemd empties ${VAR} before the shell of the job sees it.
        commands = re.findall(r"`(systemd-run [^`]*)`", (ROOT / "etc/t3os/AGENTS.md").read_text())
        self.assertTrue(commands)
        for command in commands:
            self.assertIn("--expand-environment=no", command.split())

    def test_every_link_to_this_repo_is_the_right_one(self):
        """With a wrong address, `t3os` and the doctor never see a new release."""
        repo, owners = STICK.parent, {}
        for path in repo.rglob("*"):
            name = path.relative_to(repo)
            if path.is_file() and not {".git", ".cache", "__pycache__"} & set(name.parts):
                found = re.findall(r"github(?:usercontent)?\.com[/:](?:repos/)?([\w-]+)/t3os\b", path.read_text(errors="ignore"))
                if found:
                    owners[str(name)] = set(found)
        self.assertEqual({name: who for name, who in owners.items() if who != {"pingdotgg"}}, {})
        for name in ("README.md", "bin/t3os-doctor", "stick/root/usr/local/bin/t3os"):
            self.assertIn(name, owners)

    def test_every_release_says_what_an_installed_box_needs(self):
        """An agent updates a box from these notes (UPDATING.md)."""
        text = (STICK.parent / "CHANGELOG.md").read_text()
        releases = re.split(r"^## (?=v\d)", text, flags=re.M)[1:]
        self.assertTrue(releases)
        for release in releases:
            version = release.split()[0]
            part = re.search(r"^### On a box you already have\n+(.*?)(?=^#|\Z)", release, flags=re.M | re.S)
            self.assertTrue(part, version)
            if part[1].strip() == "Nothing.":
                continue
            items = re.split(r"^\*\*(?=[a-z0-9-]+: )", part[1], flags=re.M)
            self.assertEqual(items[0].strip(), "", version)
            for item in items[1:]:
                for field in ("Why", "Do", "Restarts", "Check"):
                    self.assertRegex(item, rf"(?m)^- {field}: \S", f"{version} {item.splitlines()[0]}")


if __name__ == "__main__":
    unittest.main()
