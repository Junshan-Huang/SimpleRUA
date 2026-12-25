"""Windows transport, AppContainer and background runner contracts."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class WindowsTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("trace", "work", "obs"):
            (self.root / name).mkdir()

    def test_control_channel(self):
        from simple_rua.system import windows
        from simple_rua.tools.bridge import Bridge, request

        # Loopback and token handling also run on the Linux and macOS CI hosts.
        self.enterContext(patch("simple_rua.tools.bridge.host", windows))
        spec = SimpleNamespace(metadata={}, goal=None, fps=10, tools=(), get_robot_spec=lambda: {"ok": True})
        bridge = Bridge(self.root, SimpleNamespace(spec=spec), lambda *a, **k: None, False)
        path = self.root / "trace/robot.endpoint"
        with bridge.serve():
            port, _ = path.read_text().split(":")
            with socket.create_connection(("127.0.0.1", int(port)), timeout=2) as client:
                client.sendall(b'["get_robot_spec",{},{"token":"bad"}]\n')
                self.assertIn("error", json.loads(client.recv(128)))
            self.assertTrue(request(self.root, "get_robot_spec")["data"]["ok"])
            with self.assertRaises(ValueError):
                request(self.root, "run", cmd="echo denied")
        self.assertFalse(path.exists())

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_detach(self):
        from simple_rua.runner import launch_detached
        with patch("subprocess.Popen") as popen:
            launch_detached(self.root, ["run", "--agent", "codex"])
            self.assertIn("simple_rua.runner", popen.call_args.args[0])
            self.assertTrue(popen.call_args.kwargs["creationflags"])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    @unittest.skipUnless((Path(sys.prefix) / "Scripts/busybox.exe").exists(), "run setup_windows.py")
    def test_analysis(self):
        from PIL import Image
        from simple_rua.system.windows.win_analysis import Analysis
        from simple_rua.tools.sandbox import read_image
        (self.root / "trace/private").write_text("hidden")
        Image.new("RGB", (12, 10), "red").save(self.root / "obs/start.png")
        analysis = Analysis(self.root, self.stack)
        result = analysis.shell("""set -e
cat > analysis.py <<'PY'
from pathlib import Path
from PIL import Image
from scipy.ndimage import center_of_mass
import numpy as np
im = Image.open('../obs/start.png')
assert center_of_mass(np.array(im)[:,:,0]) == (4.5,5.5)
for op in [lambda: Path('../trace/private').read_text(), lambda: Path('../obs/start.png').unlink()]:
    try:
        op()
    except PermissionError:
        continue
    raise RuntimeError('forbidden access')
im.crop((0,0,5,5)).save('result.png')
print('ok')
PY
python3 analysis.py""")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["output"].strip(), "ok")
        self.assertTrue(read_image(self.root, "result.png").startswith(b"\x89PNG"))
        with self.assertRaises(ValueError):
            read_image(self.root, "../trace/private")
