"""Synthetic clock: 600 ms replay window. No desktop access or model calls."""
from unittest.mock import patch
from pc_plugin import flow_run as flow


class Clock:
    t = 0.0

    def perf_counter(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def simulate(start, duration, fixed=False):
    clock = Clock()
    def sample(*args):
        return int(start <= round(clock.t * 1000) < start + duration)
    if fixed:
        polls = 0
        while clock.t < .6:
            polls += 1
            if sample():
                return True, polls
            clock.sleep(.015)
        return False, polls
    with patch.object(flow, "time", clock):
        ok, info = flow._wait_until({}, "", {"hash": sample}, .6, (0, 0, 10, 10), 0)
    return ok, info["polls"]


if __name__ == "__main__":
    for fixed in (True, False):
        print("fixed" if fixed else "adaptive", "idle polls", simulate(0, 0, fixed)[1])
        for duration in (20, 50, 100):
            hits = sum(simulate(start, duration, fixed)[0] for start in range(1, 501))
            print(duration, "ms", hits, "/500")
