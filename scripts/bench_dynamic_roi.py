"""macOS diagnostic: python3 -m scripts.bench_dynamic_roi (Tk + Pillow).

A moving target changes while the worker is capturing. Coordinates are scored against the trajectory at decision time; by default no input is dispatched. --self-click targets this process only. No model or experience; measures only the
capture/detection ceiling, not production input or autonomous performance.
"""
import argparse
import subprocess
from contextlib import ExitStack
import json
import random
import tempfile
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageChops
from pc_core.pc_cua import capture


_HIGH = [255 * (n > 225) for n in range(256)]
_LOW = [255 * (n < 45) for n in range(256)]


def centroid(pixels):
    r, g, b = pixels.split()
    mask = ImageChops.darker(ImageChops.darker(r.point(_HIGH), b.point(_HIGH)), g.point(_LOW))
    count = mask.histogram()[255]
    if not 160 <= count <= 400:
        return None
    left, top, right, bottom = mask.getbbox()
    width = right - left
    indices = [i for i, value in enumerate(mask.crop((left, top, right, bottom)).getdata()) if value]
    return (round(left + sum(i % width for i in indices) / count),
            round(top + sum(i // width for i in indices) / count))


def detect(path, roi, helper=None):
    if helper is None:
        result = capture(path, roi)
        if "error" in result:
            raise RuntimeError(result["error"])
    else:
        helper.stdin.write("capture\n")
        helper.stdin.flush()
        if helper.stdout.readline() != "ok\n":
            raise RuntimeError("native capture failed")
    with Image.open(path) as image:
        pixels = image.convert("RGB").resize((320, 180))
        stamp = sum((pixels.getpixel((4+bit*8, 4))[1] > 180) << bit for bit in range(16))
        return centroid(pixels), stamp


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sck-helper", help="compiled bench_sck_roi executable")
    parser.add_argument("--self-click", action="store_true", help="measure native event receipt inside fixture")
    parser.add_argument("--fixture-click", action="store_true",
                        help="use plugin CGEvent click only after verifying fixture focus and topmost window at the click position")
    parser.add_argument("--policy", choices=("single", "deadline", "recheck"), default="single")
    args = parser.parse_args()
    if args.fixture_click and args.self_click:
        parser.error("choose only one input backend")
    send = None
    if args.self_click:
        from scripts.bench_self_click import self_clicker
        send = self_clicker()
    root = tk.Tk()
    root.title("PC Companion · isolated motion benchmark")
    root.geometry("320x180+100+100")
    root.attributes("-topmost", True)
    canvas = tk.Canvas(root, width=320, height=180, bg="#121212", highlightthickness=0)
    canvas.pack()
    root.update()
    roi = (canvas.winfo_rootx(), canvas.winfo_rooty(), 320, 180)
    if args.fixture_click:
        from AppKit import NSWindow, NSScreen, NSApplication
        from pc_core.pc_native import cg_click
        win = next(w for w in NSApplication.sharedApplication().windows() if w.title() == root.title())
        root.focus_force()
        root.update()

        def send(x, y):
            number = NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_(
                (x, NSScreen.screens()[0].frame().size.height-y), 0)
            if (number != win.windowNumber() or not NSApplication.sharedApplication().isActive()
                    or not root.focus_displayof()
                    or root.winfo_containing(x, y) != canvas):
                raise RuntimeError("fixture no longer owns click position")
            ok, msg = cg_click(x, y)
            if not ok:
                raise RuntimeError(msg)

    receipts = []
    def record(e):
        when = time.perf_counter()
        items = canvas.find_overlapping(e.x, e.y, e.x, e.y)
        receipts.append((when, e.x, e.y, bool(canvas.find_withtag("target")),
                         any("target" in canvas.gettags(i) for i in items)))
    canvas.bind("<ButtonPress-1>", record)
    if send:
        # Positive control for the binding and event pump, NOT an OS-input sample.
        canvas.event_generate("<ButtonPress-1>", x=5, y=5)
        canvas.event_generate("<ButtonRelease-1>", x=5, y=5)
        root.update()
        if not receipts or receipts[-1][1:3] != (5, 5):
            raise RuntimeError("fixture cannot record a Tk mouse event")
        receipts.clear()
        if args.fixture_click:
            send(roi[0]+50, roi[1]+50)
            deadline = time.perf_counter()+.35
            while not receipts and time.perf_counter()<deadline:
                root.update()
                time.sleep(.001)
            if not receipts or receipts[-1][1:3] != (50, 50):
                raise RuntimeError("native static fixture calibration failed")
            receipts.clear()
    rng = random.Random(42)
    expiry_rng = random.Random(7)
    rows = []
    serial = 0
    owners = {}  # scoring only; never consulted by the detector or click guard
    try:
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack, ThreadPoolExecutor(1) as pool:
            path = str(Path(tmp) / "roi.png")
            helper = None
            if args.sck_helper:
                helper = stack.enter_context(subprocess.Popen(
                    [args.sck_helper, *map(str, roi), path], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, text=True))
                stack.callback(helper.stdin.close)
            for trial, kind in enumerate(("moving", "disappear", "empty") * 8):
                x, y = rng.randrange(45, 80), rng.randrange(35, 145)
                expiry = expiry_rng.uniform(.015, .070) if send else .080
                def position(age):
                    if kind == "empty" or (kind == "disappear" and age >= expiry):
                        return None
                    return (min(295, x + round(age * 160)), y)
                draw_times = {}
                def draw(pos):
                    nonlocal serial
                    serial = (serial + 1) % 65536
                    canvas.delete("all")
                    if pos:
                        a, b = pos
                        canvas.create_rectangle(a-8,b-8,a+8,b+8,fill="#ff00ff",outline="",tags=("target",))
                    for bit in range(16):
                        if serial & (1 << bit):
                            canvas.create_rectangle(bit*8, 0, bit*8+7, 7, fill="white", outline="")
                    owners[serial] = trial
                    draw_times[serial] = time.perf_counter()
                    root.update()
                draw(position(0))
                start = time.perf_counter()
                def observe():
                    work = pool.submit(detect, path, roi, helper)
                    while not work.done():
                        draw(position(time.perf_counter()-start))
                        time.sleep(.005)
                    return work.result()
                point, stamp = observe()
                first_detected = point is not None
                if point and args.policy == "recheck" and time.perf_counter()-start < .200:
                    point, stamp = observe()
                if args.policy != "single" and time.perf_counter()-start >= .200:
                    point = None
                age = time.perf_counter()-start
                pos = position(age)
                hit = bool(point and pos and max(abs(i-j) for i,j in zip(point,pos)) <= 8)
                receipt_ms = receipt_hit = receipt_visible = None
                scene_hit = scene_visible = None
                if send and point:
                    receipts.clear()
                    send(roi[0]+point[0], roi[1]+point[1])
                    deadline = time.perf_counter()+.35
                    while not receipts and time.perf_counter()<deadline:
                        draw(position(time.perf_counter()-start))
                        time.sleep(.001)
                    if receipts:
                        when, ex, ey, scene_visible, scene_hit = receipts[0]
                        actual = position(when-start)
                        receipt_ms = round((when-start)*1000, 1)
                        receipt_visible = actual is not None
                        receipt_hit = bool(actual and max(abs(actual[0]-ex), abs(actual[1]-ey)) <= 8)
                rows.append(dict(trial=trial, source_trial=owners.get(stamp), frame_serial=stamp, kind=kind, scene_hit=scene_hit, scene_visible=scene_visible,
                                 frame_submit_ms=round((draw_times[stamp]-start)*1000,1) if stamp in draw_times else None,
                                 first_detected=first_detected, receipt_ms=receipt_ms, receipt_hit=receipt_hit,
                                 receipt_visible=receipt_visible, expiry_ms=round(expiry*1000,1), ms=round(age*1000,1), detected=point is not None,
                                 visible=pos is not None, hit=hit))
    finally:
        root.destroy()
    print(json.dumps({"policy":args.policy,"backend":"sck" if args.sck_helper else "baseline","input_backend":"fixture" if args.fixture_click else "self" if args.self_click else "none","seed":42,"speed_points_s":160,"rows":rows}, separators=(",",":")))


if __name__ == "__main__":
    main()
