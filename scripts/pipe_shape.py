"""Pipe one simple shape (a small heart by default) right where the syringe tip is. No homing needed.

    python3 scripts/pipe_shape.py                        # 40 mm heart in frosting
    python3 scripts/pipe_shape.py --size 30              # smaller
    python3 scripts/pipe_shape.py --flow 4               # 4x more per mm (thin 10 mL syringe: start at 8)
    python3 scripts/pipe_shape.py --shape star --topping chocolate
    python3 scripts/pipe_shape.py --dry                  # print the G-code only, no printer

How it works:
1. The spot (X, Y and the tip height to pipe at) is saved in pipe_spot.json. Each run goes straight there,
   no homing. To set it: move the tip with the printer's screen and run --save-here, or let the first run
   (or --center) home X/Y, go to the middle of the bed, and lower the tip by keyboard.
2. Positions hold while the printer stays on. After a power cycle it reports 0,0,0, and the script sets
   the spot again. --adjust fine-tunes the height (a different surface: a pie, a mug).
3. Prime: in the air, a quarter turn per Enter until chocolate drips (fills the gap, pushes out air).
4. Optional practice run 15 mm up in the air, no frosting, so you can see the path and that it fits.
5. The real thing: lift, move to the start, lower to piping height, pipe, pull back, lift.

Uses the topping's settings (machine.json / toolpath.TOPPINGS) and push_sign, the same as the app.
Ctrl+C stops at once and lifts the tip. Never homes, probes or heats.
Stop the PumpkinPi server first if it is running (sudo systemctl stop pumpkinpi).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from motor_test import MICROSTEPS_PER_REV, find_port, number  # noqa: E402

from pumpkinpi.printer import FROSTING_SETUP  # noqa: E402
from pumpkinpi.shapes import SHAPES, cat, dog, heart, leaf, move, pumpkin, smiley, star  # noqa: E402
from pumpkinpi.toolpath import TOPPINGS, Machine, to_gcode  # noqa: E402

ART = {"heart": heart, "star": star, "smiley": smiley, "cat": cat, "dog": dog, "pumpkin": pumpkin, "leaf": leaf}
# Ender 3 V3 SE bed is 220 x 220; the syringe hangs 54 mm right of and 6 mm in front of the nozzle (cad/params.py).
BED_CENTER = (110.0, 110.0)
SYRINGE_OFFSET = (54.0, -6.0)
JOG = {  # key: (Z mm, what it does)
    "D": (-5, "down 5 mm"), "d": (-1, "down 1 mm"), "f": (-0.2, "down 0.2 mm (fine)"),
    "r": (0.2, "up 0.2 mm"), "u": (1, "up 1 mm"), "U": (5, "up 5 mm"),
}


SPOT_FILE = Path(__file__).resolve().parents[1] / "pipe_spot.json"   # git-ignored: this printer's last spot


def load_spot() -> dict:
    """{"x", "y", "pipe_z"}: where the syringe tip pipes. Older files (other keys) are ignored."""
    try:
        d = json.loads(SPOT_FILE.read_text())
        return d if all(k in d for k in ("x", "y", "pipe_z")) else {}
    except (OSError, ValueError):
        return {}


def save_spot(spot: dict) -> None:
    SPOT_FILE.write_text(json.dumps({k: round(v, 3) for k, v in spot.items()}, indent=2) + "\n")


def position(p) -> tuple[float, float, float]:
    """Where the printer thinks the nozzle is (M114)."""
    for ln in p.send("M114"):
        m = re.search(r"X:\s*(-?[\d.]+)\s+Y:\s*(-?[\d.]+)\s+Z:\s*(-?[\d.]+)", ln)
        if m:
            return float(m.group(1)), float(m.group(2)), float(m.group(3))
    raise RuntimeError("The printer didn't report its position (M114).")


def at_spot(m: Machine, x: float, y: float, z: float, size: float) -> Machine:
    """Center the shape on x, y with the surface at z; bounds = the shape's own area, at most 60 mm up."""
    half = size / 2 + 1
    return replace(m, pie_x=x, pie_y=y, z_surface=z, x_min=x - half, x_max=x + half,
                   y_min=y - half, y_max=y + half, z_max=z + 60)


def shape_strokes(name: str, size: float):
    """The shape scaled to `size` mm wide (or tall, whichever is bigger), centered on 0,0."""
    art = ART[name]()
    xs = [x for st in art for x, _ in st]
    ys = [y for st in art for _, y in st]
    k = size / max(max(xs) - min(xs), max(ys) - min(ys))
    return move(art, dx=-(max(xs) + min(xs)) / 2 * k, dy=-(max(ys) + min(ys)) / 2 * k, k=k)


def prime(p, push_sign: float, e_per_turn: float) -> None:
    """Push a quarter turn at a time, in the air, until chocolate comes out. Fills the gap to the plunger
    and squeezes out any air, which otherwise soak up the whole design's push and nothing comes out."""
    print("\nPRIME: hold a paper towel under the tip. Enter pushes a quarter turn; keep pressing until "
          "chocolate drips steadily. Then type g (go). Type s to skip.")
    while True:
        a = input("prime> ").strip().lower()
        if a in ("g", "s"):
            return
        p.send(f"G1 E{push_sign * e_per_turn / 4:.3f} F{e_per_turn * 60:.0f}")   # 1 turn/s
        p.send("M400", wait_s=30)


def go(p, cmd: str) -> None:
    """Send a move and wait for it; stop clearly if the firmware refuses moves before homing."""
    out = p.send(cmd) + p.send("M400", wait_s=120)
    if any("home" in ln.lower() and "first" in ln.lower() for ln in out):
        raise RuntimeError(f"The printer refused {cmd!r} until it is homed. Run once with --center.")


def jog(p) -> None:
    keys = "  ".join(f"[{k}] {v[1]}" for k, v in JOG.items())
    print("\nMove the tip to the height it should pipe at: about 1 mm above the foil (a coin's thickness).")
    print(f"  {keys}\n  [Enter] that's the height, go on")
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
    ap.add_argument("--size", type=float, default=40, help="mm across (default 40, max 90)")
    ap.add_argument("--flow", type=float, default=1.0,
                    help="multiply how much is pushed per mm of line (default 1, set for the 60 mL syringe; "
                         "about 4 for a thin 10 mL syringe)")
    ap.add_argument("--no-prime", action="store_true", help="skip the prime-until-it-drips step")
    ap.add_argument("--takeup", type=float, default=0.5,
                    help="with --no-prime: mm of pusher travel pushed first, to close the gap push.py leaves "
                         "when it stops (default 0.5)")
    ap.add_argument("--topping", default="frosting", choices=sorted(TOPPINGS), help="default frosting")
    ap.add_argument("--speed", type=float, default=120,
                    help="percent of the piping speeds (default 120, 8x the app's slow 15 %%)")
    ap.add_argument("--save-here", action="store_true",
                    help="save where the tip is now as the spot (move it with the printer's screen first), then exit")
    ap.add_argument("--center", action="store_true",
                    help="home X/Y and start over the middle of the bed (first run, or after moving things)")
    ap.add_argument("--adjust", action="store_true",
                    help="fine-tune the saved height by keyboard and save it (a new surface: a pie, a mug)")
    ap.add_argument("--port", help="serial port (default: the printer's USB id)")
    ap.add_argument("--dry", action="store_true", help="print the G-code, don't connect")
    args = ap.parse_args()
    if not 5 <= args.size <= 90:
        sys.exit("--size must be between 5 and 90 mm")
    if not 10 <= args.speed <= 200:
        sys.exit("--speed must be 10 to 200 (percent)")
    if not 0.1 <= args.flow <= 20 or not 0 <= args.takeup <= 3:
        sys.exit("--flow must be 0.1 to 20 and --takeup 0 to 3 mm")
    assert args.shape in SHAPES

    m0 = Machine.load(topping=args.topping)
    m0 = replace(m0, e_per_mm=m0.e_per_mm * args.flow, tip_offset=0.0)
    strokes = shape_strokes(args.shape, args.size)
    print(f"{args.size:g} mm {args.shape} in {args.topping}: piping {m0.gap:g} mm above the surface at "
          f"{m0.feed:g} mm/min, {m0.e_per_mm:g} E per mm (flow x{args.flow:g}), pause {m0.dwell:g} s after each line.")

    if args.dry:
        m = at_spot(m0, 0.0, 0.0, 0.0, args.size)
        print("\n; practice (in the air)\n" + "\n".join(to_gcode(strokes, m, dry_run=True))
              + "\n\n; real\n" + "\n".join(to_gcode(strokes, m)))
        return

    print("\nBefore you go on: syringe loaded, only flat foil on the bed, a paper towel at hand, hands clear"
          + ("." if load_spot() and not args.center
             else ". The head will home X/Y (back-left corner), then go to the middle."))
    if input("Ready? [y/n] > ").strip().lower()[:1] != "y":
        sys.exit("Stopped. Nothing was sent.")

    from pumpkinpi.printer import Printer
    p = Printer(port=args.port or find_port())
    print(f"Connected on {p.port}")
    m = m0
    try:
        for cmd in FROSTING_SETUP:
            p.send(cmd)
        p.food_mode = True          # from here on homing/probing/heating is refused
        p.send("M83")
        p.send(f"M220 S{args.speed:g}")   # FROSTING_SETUP slows everything to 15 %; this sets the real speed
        spot = load_spot()
        cx, cy, cz = position(p)
        if args.save_here and max(abs(cx), abs(cy), abs(cz)) < 1e-6:
            print("The printer reports 0,0,0 (just turned on), so that's not a real position. Run with --center.")
            return
        if args.save_here:
            save_spot({"x": cx, "y": cy, "pipe_z": cz})
            print(f"Saved: pipe at X{cx:g} Y{cy:g}, tip height Z{cz:g}.")
            return
        # Nothing is homed, so positions only hold while the printer stays on. Right after power-on it reports
        # 0,0,0 wherever the head is: then the saved spot means nothing and X/Y get homed again.
        fresh = max(abs(cx), abs(cy), abs(cz)) < 1e-6
        if spot and fresh and not args.center:
            print("\nThe printer was restarted (it reports 0,0,0), so the saved spot can't be used. Setting it again.")
        esteps = number(p.send("M92"), r"E\s*(\d+(?:\.\d+)?)") or 424.9
        e_per_turn = MICROSTEPS_PER_REV / esteps
        use_saved = bool(spot) and not fresh and not args.center
        if use_saved:
            x, y, z = spot["x"], spot["y"], spot["pipe_z"]
            print(f"\nGoing to the saved spot: X{x:g} Y{y:g}, piping at Z{z:g} (no homing).")
            go(p, f"G0 Z{max(cz, z + m0.lift + 10):.2f} F600")     # up first, never drag across the work
            go(p, f"G0 X{x:.2f} Y{y:.2f} F3000")
        else:
            print("\nLifting 15 mm, homing X and Y only (no Z, no probe, no heat), then over the middle of the bed...")
            p.send("G91")
            p.send("G1 Z15 F600")
            p.send("G90")
            p.send("M400", wait_s=60)
            p.send("G28 X Y", wait_s=120, check=False)
            go(p, f"G0 X{BED_CENTER[0] - SYRINGE_OFFSET[0]:.1f} Y{BED_CENTER[1] - SYRINGE_OFFSET[1]:.1f} F3000")
        if not args.no_prime:
            prime(p, m0.push_sign, e_per_turn)
            p.send(f"G1 E{-m0.push_sign * m0.retract:.3f} F300")   # pull back so it doesn't drip on the way down
            print("Wipe the tip now.")
        if not use_saved or args.adjust:
            if use_saved:
                go(p, f"G0 Z{z:.2f} F600")
            jog(p)
            x, y, z = position(p)
            save_spot({"x": x, "y": y, "pipe_z": z})
            print(f"Saved: pipe at X{x:g} Y{y:g}, tip height Z{z:g}. Next runs go straight there.")
        z -= m0.gap                  # the shape is piped with the tip at exactly the saved height
        m = at_spot(m0, x, y, z, args.size)
        practice, real = to_gcode(strokes, m, dry_run=True), to_gcode(strokes, m)
        if input("\nPractice run 15 mm up in the air first (no frosting)? [y/n] > ").strip().lower()[:1] == "y":
            run(p, practice, "Practice")
            p.send(f"G0 Z{z + m.lift:.2f} F600")
            p.send("M400", wait_s=60)
            if input("Pipe it for real now? [y/n] > ").strip().lower()[:1] != "y":
                print("OK, not piping.")
                return
        # push.py backs the plunger off when it stops; close that gap at the start point, tip down,
        # so the first line doesn't come out empty. Folded into the first prime (tip already at piping height).
        # Undo the gap before the first line: the pull-back after priming, or push.py's back-off.
        take = m.push_sign * (m.retract if not args.no_prime else args.takeup / 2.0 * e_per_turn)
        i = next(i for i, ln in enumerate(real) if ln.startswith("G1 E"))
        real[i] = f"G1 E{float(real[i].split()[1][1:]) + take:.3f} F120"
        run(p, real, "Piping")
        print("Finished. Next run goes straight back to the same spot.")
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
