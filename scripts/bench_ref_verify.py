"""python3 -m scripts.bench_ref_verify. Synthetic 80 ms pixel / 60 ms AX, no input."""
import statistics
import sys
import time
from pathlib import Path
from unittest.mock import patch


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    from test_effect_witness import _Harness, pc_main as m

    end = m.pc_native.click_probe_end
    h = _Harness(fp_after="new")
    times = []

    def pixel(*args):
        time.sleep(.080)
        return "new"

    def snapshot(*args):
        time.sleep(.060)
        return h._snap()

    try:
        with (patch.object(m.pc_native, "click_probe_end", end),
              patch.object(m.pc_native, "click_probe_begin", return_value={"rect": [1, 2, 3, 4], "hash": "old"}),
              patch.object(m.pc_native, "cg_hash", side_effect=pixel) as px,
              patch.object(m.pc_ax, "snapshot", side_effect=snapshot) as ax):
            for _ in range(21):
                h.seed()
                start = time.perf_counter()
                result = h.click()
                times.append((time.perf_counter() - start) * 1000)
                assert result["executed"] and result["verified"]
            assert px.call_count == ax.call_count == len(h.calls) == 21
    finally:
        h.close()
    warm = sorted(times[1:])
    print(f"synthetic n=20 cold={times[0]:.1f} p50={statistics.median(warm):.1f} p95={warm[18]:.1f} ms")


if __name__ == "__main__":
    main()
