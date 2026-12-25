"""Select exactly one host. No backend imports or inherits from another."""
import sys


def select_host(platform):
    if platform == "linux":
        from . import linux
        return linux
    if platform == "darwin":
        from . import macos
        return macos
    if platform == "win32":
        from . import windows
        return windows
    raise RuntimeError(f"Unsupported SimpleRUA host: {platform}")


host = select_host(sys.platform)
