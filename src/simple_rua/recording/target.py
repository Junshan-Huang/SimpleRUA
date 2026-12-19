"""Integer target time. Exposure and control grids have a common epoch at T=0."""
from dataclasses import dataclass

NS = 1_000_000_000


def ceil_div(n, d):
    return -(-n // d)


@dataclass(frozen=True)
class Camera:
    hz: int = 30
    latency_ns: int = 10_000_000
    max_age_ns: int = 100_000_000

    def __post_init__(self):
        if (any(type(x) is not int for x in (self.hz, self.latency_ns, self.max_age_ns))
                or not 0 < self.hz <= NS or not 0 <= self.latency_ns <= self.max_age_ns):
            raise ValueError("Invalid target camera rate, latency or age")

    def exposure(self, frame):
        return ceil_div(frame * NS, self.hz)

    def observe(self, request, earliest=0):
        """Select the newest delivered frame or wait for the first admissible one."""
        if not 0 <= earliest <= request:
            raise ValueError("Invalid exposure constraint")
        latest = (request - self.latency_ns) * self.hz // NS
        floor = max(earliest, request - self.max_age_ns)
        first = (floor - 1) * self.hz // NS + 1
        frame = max(first, latest)
        sampled = self.exposure(frame)
        available = sampled + self.latency_ns
        return dict(frame=frame, sample_ns=sampled, available_ns=available,
                    ready_ns=max(available, request))


class TargetClock:
    """Resolve named dependencies and exclusive resources, without consulting host time."""
    def __init__(self, hz, limit_ns):
        if hz <= 0 or NS % hz or limit_ns <= 0:
            raise ValueError("Expected integral tick in ns and positive deadline")
        self.period = NS // hz
        self.limit = limit_ns
        self.ends = {}
        self.resources = {}

    def schedule(self, key, duration, *, after=(), resource=None, align=False):
        if key in self.ends or duration < 0:
            raise ValueError("Duplicate event or negative latency")
        ready = max((self.ends[k] for k in after), default=0)
        start = max(ready, self.resources.get(resource, 0))
        if align:
            start = ceil_div(start, self.period) * self.period
        end = start + duration
        self.ends[key] = min(end, self.limit)
        if resource is not None:
            self.resources[resource] = self.ends[key]
        return dict(ready_ns=ready, start_ns=min(start, self.limit), end_ns=self.ends[key],
                    timeout=end >= self.limit)
