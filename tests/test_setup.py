"""Run setup/blood.sh in a temporary home with stand-ins for curl, uname and sha256sum."""

import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "setup/blood.sh"
# curl's stand-in serves files from a folder and logs the addresses it was asked for.
CURL = """#!/bin/sh
while [ "$#" -gt 0 ]; do
    case "$1" in
        -o) out=$2; shift ;;
        https://*) url=$1 ;;
    esac
    shift
done
echo "$url" >> "$FAKE_WEB/requests"
cp "$FAKE_WEB/${url##*/}" "$out"
"""
SHA = """#!/bin/sh
exec shasum -a 256 "$@"
"""


@unittest.skipUnless(SCRIPT.is_file(), "machine setup scripts stay in the source checkout")
class BloodSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home, self.web, self.repo, tools = (base / name for name in ("home", "web", "repo", "bin"))
        for folder in (self.home, self.web, self.repo, tools):
            folder.mkdir()
        for name, text in (("curl", CURL), ("uname", '#!/bin/sh\necho "$FAKE_MACHINE"\n'), ("sha256sum", SHA)):
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.home), FAKE_WEB=str(self.web), FAKE_MACHINE="x86_64",
                        PATH=os.pathsep.join((str(tools), os.environ.get("PATH", os.defpath))))
        self.pin('    toolchain: "1.2.3"\n')
        self.target = self.home / ".blood/toolchains/v1.2.3"

    def pin(self, line):
        (self.repo / "workspace.blood").write_text(f'// toolchain: "9.9.9" is only a comment.\nWorkspace {{\n{line}}}\n')

    def release(self, platform="linux-x86_64", folder="", checksum=None):
        # A release holds one archive with a small script as its binary, and the checksums.
        name = f"blood-1.2.3-{platform}.tar.gz"
        with tarfile.open(self.web / name, "w:gz") as archive:
            for path, data in (("blood", b"#!/bin/sh\necho $* >> $HOME/ran\necho blood 1.2.3\n"), ("std-store/core", b"library\n")):
                entry = tarfile.TarInfo(folder + path)
                entry.size, entry.mode = len(data), 0o755
                archive.addfile(entry, io.BytesIO(data))
        digest = checksum or hashlib.sha256((self.web / name).read_bytes()).hexdigest()
        (self.web / "SHA256SUMS.txt").write_text(f"{'0' * 64}  blood-1.2.3-macos-arm64.tar.gz\n{digest}  {name}\n")

    def install(self, code=0, error=None):
        result = subprocess.run(["sh", str(SCRIPT)], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        if error:
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn(error, result.stderr)
            # Nothing is left of an attempt that failed.
            folder = self.home / ".blood/toolchains"
            self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])
            self.assertFalse((self.home / ".blood/bin/blood").exists())
        return result.stdout

    def requests(self):
        return (self.web / "requests").read_text().splitlines()

    def test_installs_both_archive_layouts_for_both_platforms_and_runs_twice(self):
        for machine, platform, folder in (("x86_64", "linux-x86_64", ""), ("aarch64", "linux-arm64", "blood-1.2.3/")):
            with self.subTest(platform=platform):
                self.env.update(FAKE_MACHINE=machine, HOME=str(self.home / platform))
                (self.home / platform).mkdir()
                self.release(platform, folder)
                output = self.install()
                self.assertEqual((output.splitlines()[0], output.splitlines()[-1]),
                                 ("blood 1.2.3", 'export PATH="$HOME/.blood/bin:$PATH"'))
                site = "https://github.com/anomalyco/blood/releases/download/v1.2.3"
                self.assertEqual(self.requests()[-2:], [f"{site}/blood-1.2.3-{platform}.tar.gz", f"{site}/SHA256SUMS.txt"])
                target = self.home / platform / ".blood/toolchains/v1.2.3"
                self.assertEqual((self.home / platform / ".blood/bin/blood").resolve(), target / "blood")
                self.assertTrue((target / "std-store/core").is_file())
                self.assertEqual([item.name for item in target.parent.iterdir()], ["v1.2.3"])
                # The second run downloads nothing and prints the same.
                before = self.requests()
                self.assertEqual((self.install(), self.requests()), (output, before))

    def test_fetches_locked_packages_only_when_there_is_a_lock(self):
        self.release()
        self.install()
        self.assertEqual((self.home / "ran").read_text(), "--version\n")
        (self.repo / "package.lock").touch()
        self.install()
        self.assertTrue((self.home / "ran").read_text().endswith("--version\npkg fetch\n"))

    def test_every_failure_is_one_line_and_leaves_nothing(self):
        self.release(checksum="1" * 64)
        self.install(1, "wrong checksum for blood-1.2.3-linux-x86_64.tar.gz")
        self.env["FAKE_MACHINE"] = "arm64"
        self.install(1, "could not download https://github.com/anomalyco/blood")
        self.release("linux-riscv64")
        self.env["FAKE_MACHINE"] = "riscv64"
        self.install(1, "no build for the platform riscv64")
        self.env["FAKE_MACHINE"] = "x86_64"
        self.install(1, "SHA256SUMS.txt lists no checksum")
        self.pin('    toolchain: "latest"\n')
        self.install(1, "pins no version")
        (self.repo / "workspace.blood").unlink()
        self.install(1, "no workspace.blood")

    def test_a_broken_archive_and_a_leftover_folder_are_replaced(self):
        name = "blood-1.2.3-linux-x86_64.tar.gz"
        (self.web / name).write_bytes(b"not an archive")
        digest = hashlib.sha256(b"not an archive").hexdigest()
        (self.web / "SHA256SUMS.txt").write_text(f"{digest}  {name}\n")
        self.install(1, "could not unpack")
        (self.target / "std-store").mkdir(parents=True)
        self.release()
        self.assertIn("blood 1.2.3", self.install())
        self.assertTrue((self.target / "blood").is_file())


if __name__ == "__main__":
    unittest.main()
