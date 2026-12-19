import os
from pathlib import Path
import struct
import tempfile
import unittest

from simple_rua.tools import sandbox


class SandboxTests(unittest.TestCase):
    def test_landlock_versions(self):
        with self.assertRaisesRegex(RuntimeError, r"ABI 4\+ required, found 3"):
            sandbox._ruleset(3)
        for abi, expected in ((4, (0x7fff, 0)), (5, (0xffff, 0)),
                              (6, (0xffff, 0, 3)), (8, (0xffff, 0, 3))):
            with self.subTest(abi=abi):
                attrs, writable = sandbox._ruleset(abi)
                self.assertEqual(struct.unpack("=" + "Q" * len(expected), attrs), expected)
                self.assertEqual(writable, 0x7fff & ~((1 << 6) | (1 << 9) | (1 << 11)))

    @unittest.skipUnless(os.environ.get("SIMPLE_RUA_SANDBOX_TESTS") == "1",
                         "requires Linux Landlock and a user systemd session")
    def test_shell_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("work", "obs", "trace"):
                (root / name).mkdir()
            goal = root / "obs/goal"
            goal.write_text("public")
            (root / "trace/private").write_text("hidden")
            sandbox.check(root)
            result = sandbox.run(root, """python3 - <<'PY'
import errno, os, socket
from pathlib import Path
goal = Path(os.environ["OBS"]) / "goal"
Path("copy").write_text(goal.read_text())
Path("link").symlink_to("../trace/private")
for name, op in {
    "overwrite observation": lambda: goal.write_text("changed"),
    "remove observation": goal.unlink,
    "read trace": Path("../trace/private").read_text,
    "read trace via symlink": Path("link").read_text,
    "write trace": Path("../trace/new").touch,
    "open device": lambda: os.open("/dev/zero", os.O_RDONLY),
    "signal": lambda: os.kill(os.getpid(), 0),
    "network socket": socket.socket,
    "Unix socket": lambda: socket.socket(socket.AF_UNIX),
}.items():
    try:
        op()
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EOPNOTSUPP):
            raise
    else:
        raise RuntimeError(f"Forbidden operation succeeded: {name}")
PY""")
            self.assertEqual(result["exit_code"], 0, result["output"])
            self.assertEqual((root / "work/copy").read_text(), "public")
            self.assertEqual(goal.read_text(), "public")
