"""Pipe one simple shape (a small heart by default) right where the syringe tip is. No homing needed.

    python3 scripts/pipe_shape.py                        # 30 mm heart in frosting
    python3 scripts/pipe_shape.py --size 20              # smaller
    python3 scripts/pipe_shape.py --shape star --topping chocolate
    python3 scripts/pipe_shape.py --dry                  # print the G-code only, no printer

How it works:
1. You lower the tip with the keyboard until it just touches the foil (or pie) at the spot you want
   the middle of the shape. Slide the foil under the tip rather than moving X/Y.
2. That spot becomes the center (G92 X0 Y0 Z0), so nothing depends on homing or machine.json.
3. Optional practice run 15 mm up in the air, no frosting, so you can see the path and that it fits.
4. The real thing: lift, move to the start, lower to piping height, pipe, pull back, lift.

Uses the topping's settings (machine.json / toolpath.TOPPINGS) and push_sign, the same as the app.
Ctrl+C stops at once and lifts the tip. Never homes, probes or heats.
Stop the PumpkinPi server first if it is running (sudo systemctl stop pumpkinpi).
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from motor_test import Dry, find_port  # noqa: E402

from pumpkinpi.printer import FROSTING_SETUP  # noqa: E402
from pumpkinpi.shapes import SHAPES, cat, dog, heart, leaf, move, pumpkin, smiley, star  # noqa: E402
from pumpkinpi.toolpath import TOPPINGS, Machine, to_gcode  # noqa: E402

ART = {"heart": heart, "star": star, "smiley": smiley, "cat": cat, "dog": dog, "pumpkin": pumpkin, "leaf": leaf}
JOG = {  # key: (Z mm, what it does)
    "D": (-5, "down 5 mm"), "d": (-1, "down 1 mm"), "f": (-0.2, "down 0.2 mm (fine)"),
    "r": (0.2, "up 0.2 mm"), "u": (1, "up 1 mm"), "U": (5, "up 5 mm"),
}


def shape_strokes(name: str, size: float):
    """The shape scaled to `size` mm wide (or tall, whichever is bigger), centered on 0,0."""
    art = ART[name]()
    xs = [x for st in art for x, _ in st]
    ys = [y for st in art for _, y in st]
    k = size / max(max(xs) - min(xs), max(ys) - min(ys))
    return move(art, dx=-(max(xs) + min(xs)) / 2 * k, dy=-(max(ys) + min(ys)) / 2 * k, k=k)


def jog(p) -> None:
    keys = "  ".join(f"[{k}] {v[1]}" for k, v in JOG.items())
    print("\nLower the tip until it JUST touches the foil, where you want the middle of the shape.\n"
          "Tip: slide a sheet of paper under it; stop when the paper drags a little.")
    print(f"  {keys}\n  [Enter] it's touching, go on")
    while True:
        a = input("> ").strip()
        if not a:
            return
        if a not in JOG:
            print("  Use one of: " + " ".join(JOG))
            continue
        p.send("G91")
        p.send(f"G1 Z{JOG[a][0]:g} F300")
        p.send("G90")
        p.send("M400", wait_s=30)


def run(p, lines: list[str], label: str) -> None:
    print(f"\n{label}: {len(lines)} moves. Ctrl+C stops it.")
    for i, ln in enumerate(lines, 1):
        p.send(ln, wait_s=120)
        print(f"\r  {i}/{len(lines)}", end="", flush=True)
    p.send("M400", wait_s=300)
    print("\n  done.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shape", default="heart", choices=sorted(ART), help="default heart")
    ap.add_argument("--size", type=float, default=30, help="mm across (default 30, max 90)")
    ap.add_argument("--topping", default="frosting", choices=sorted(TOPPINGS), help="default frosting")
    ap.add_argument("--port", help="serial port (default: the printer's USB id)")
    ap.add_argument("--dry", action="store_true", help="print the G-code, don't connect")
    args = ap.parse_args()
    if not 5 <= args.size <= 90:
        sys.exit("--size must be between 5 and 90 mm")
    assert args.shape in SHAPES

    # The touch point is 0,0,0, so the bounds are just "stay within the shape's area and below 60 mm up".
    half = args.size / 2 + 1
    m = replace(Machine.load(topping=args.topping), pie_x=0.0, pie_y=0.0, z_surface=0.0, tip_offset=0.0,
                x_min=-half, x_max=half, y_min=-half, y_max=half, z_max=60.0)
    strokes = shape_strokes(args.shape, args.size)
    practice = to_gcode(strokes, m, dry_run=True)
    real = to_gcode(strokes, m)
    print(f"{args.size:g} mm {args.shape} in {args.topping}: piping {m.gap:g} mm above the surface at "
          f"{m.feed:g} mm/min, {m.e_per_mm:g} E per mm, pause {m.dwell:g} s after each line.")

    if args.dry:
        print("\n; practice (in the air)\n" + "\n".join(practice) + "\n\n; real\n" + "\n".join(real))
        return

    print("\nBefore you go on: syringe loaded and primed (push.py --down until a little comes out, "
          "then wipe the tip), foil on the bed, hands clear.")
    if input("Ready? [y/n] > ").strip().lower()[:1] != "y":
        sys.exit("Stopped. Nothing was sent.")

    from pumpkinpi.printer import Printer
    p = Printer(port=args.port or find_port())
    print(f"Connected on {p.port}")
    try:
        for cmd in FROSTING_SETUP:
            p.send(cmd)
        p.food_mode = True          # from here on homing/probing/heating is refused
        p.send("M83")
        jog(p)
        p.send("G92 X0 Y0 Z0")      # this spot is the center of the shape, tip on the surface
        if input("\nPractice run 15 mm up in the air first (no frosting)? [y/n] > ").strip().lower()[:1] == "y":
            run(p, practice, "Practice")
            p.send(f"G0 Z{m.lift:g} F600")
            p.send("M400", wait_s=60)
            if input("Pipe it for real now? [y/n] > ").strip().lower()[:1] != "y":
                print("OK, not piping.")
                return
        run(p, real, "Piping")
        print("Finished. The tip is 28 mm above the surface.")
    except KeyboardInterrupt:
        print("\nStopping.")
        p.ser.write(b"M410\n")      # quick stop: drops whatever is still queued
        time.sleep(0.3)
        p.ser.reset_input_buffer()
        p.send("G91")
        p.send(f"G1 E{-m.push_sign * m.retract:.3f} F300")   # stop the ooze
        p.send("G1 Z10 F600")                              # lift the tip off the work
        p.send("G90")
        p.send("M400", wait_s=60)
        print("Stopped and lifted 10 mm.")
    finally:
        try:
            p.send("M302 P0", check=False)
            p.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
