"""Pipe a shape on the foil with one command. No questions once the spot is set.

    python3 scripts/pipe_shape.py              # 40 mm heart in chocolate, at the saved spot
    python3 scripts/pipe_shape.py star         # or: smiley, pumpkin, leaf, cat, dog
    python3 scripts/pipe_shape.py heart --size 30 --turns 1.5
    python3 scripts/pipe_shape.py --practice   # trace it in the air, nothing piped
    python3 scripts/pipe_shape.py --prime      # new syringe: push until it drips first

The spot (X, Y and the tip height to pipe at) is in pipe_spot.json. Each run goes straight there, no homing,
and pipes with the tip at that height. To set it: move the tip with the printer's screen, then --save-here.
Or --center: home X/Y, go to the middle of the bed and set the height by keyboard. After a power cycle the
printer reports 0,0,0 and the script does --center by itself. --adjust fine-tunes the height.

Defaults: chocolate, pusher at 0.75 turn/s while drawing (--turns). For the 60 mL syringe: --flow 1 --topping frosting.
Ctrl+C stops at once and lifts the tip. Never probes or heats; homes only X/Y, and only when it has to.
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
from pumpkinpi.shapes import SHAPES, strokes_for, cat, dog, heart, leaf, move, pumpkin, smiley, star  # noqa: E402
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


DEFAULT_SPOT = {"x": 56.0, "y": 116.0, "pipe_z": 0.0}   # syringe over the bed middle, piping at Z 0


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


def shape_strokes(name: str, size: float, text: str = "", font: str = "cursive"):
    """The shape (or the text, if given) scaled to `size` mm wide (or tall, whichever is bigger), centered."""
    art = strokes_for({"shape": "text", "text": text, "font": font}) if text else ART[name]()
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


GAP_FILE = Path(__file__).resolve().parents[1] / "pusher_gap.json"   # git-ignored


def read_gap(default: float) -> float:
    """E units the pusher was last pulled back from the plunger (push.py and this script write it)."""
    try:
        return float(json.loads(GAP_FILE.read_text())["e"])
    except (OSError, ValueError, KeyError, TypeError):
        return default


def write_gap(e: float) -> None:
    try:
        GAP_FILE.write_text(json.dumps({"e": round(e, 4)}) + "\n")
    except OSError:
        pass


def go(p, cmd: str) -> None:
    """Send a move and wait for it; stop clearly if the firmware refuses moves before homing."""
    out = p.send(cmd) + p.send("M400", wait_s=120)
    if any("home" in ln.lower() and "first" in ln.lower() for ln in out):
        raise RuntimeError(f"The printer refused {cmd!r} until it is homed. Run once with --center.")


def jog(p) -> None:
    keys = "  ".join(f"[{k}] {v[1]}" for k, v in JOG.items())
    print("\nMove the tip to the height it should pipe at: about 1 mm above the foil (a coin's thickness).")
    print(f"  {keys}\n  or a number in mm: -15 = down 15, 2.5 = up 2.5\n  [Enter] that's the height, go on")
    while True:
        a = input("> ").strip()
        if not a:
            return
        try:
            dz = JOG[a][0] if a in JOG else float(a)
        except ValueError:
            print("  Use one of: " + " ".join(JOG) + ", or a number like -15")
            continue
        if abs(dz) > 50:
            print("  At most 50 mm at a time.")
            continue
        p.send("G91")
        p.send(f"G1 Z{dz:g} F600")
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
    ap.add_argument("shape", nargs="?", default="heart", choices=sorted(ART), help="default heart")
    ap.add_argument("--text", default="", help='write words instead of a shape, e.g. --text Jeff')
    ap.add_argument("--font", default="cursive", choices=["cursive", "print"], help="for --text (default cursive)")
    ap.add_argument("--size", type=float, default=40, help="mm across (default 40, max 90)")
    ap.add_argument("--turns", type=float, default=0.75,
                    help="pusher motor turns per second while drawing (default 0.75). Sets how much comes out.")
    ap.add_argument("--flow", type=float,
                    help="instead of --turns: multiply the topping's own amount per mm (1 = 60 mL syringe)")
    ap.add_argument("--precharge", type=float, default=1.0,
                    help="seconds the pusher runs (at --turns speed) at the start point before the head moves, "
                         "so chocolate is already flowing when drawing starts (default 1)")
    ap.add_argument("--restart", type=float, default=0.3,
                    help="seconds of extra push at the start of every later stroke (letters), default 0.3")
    ap.add_argument("--prime", action="store_true",
                    help="before piping, push a quarter turn per Enter until it drips (new syringe, air in it)")
    ap.add_argument("--practice", action="store_true", help="trace the shape 15 mm up in the air only, no piping")
    ap.add_argument("--topping", default="chocolate", choices=sorted(TOPPINGS), help="default chocolate")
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
    if args.flow is not None and not 0.1 <= args.flow <= 60:
        sys.exit("--flow must be 0.1 to 60")
    if not 0.05 <= args.turns <= 3:
        sys.exit("--turns must be 0.05 to 3 turns per second")
    if not 0 <= args.precharge <= 10:
        sys.exit("--precharge must be 0 to 10 seconds")
    assert args.shape in SHAPES

    m0 = Machine.load(topping=args.topping)
    mm_s = m0.feed * args.speed / 100 / 60            # drawing speed, mm of line per second
    e_turn = MICROSTEPS_PER_REV / 424.9                # E per motor turn (stock V3 SE E steps)
    e_mm = m0.e_per_mm * args.flow if args.flow is not None else args.turns * e_turn / mm_s
    m0 = replace(m0, e_per_mm=e_mm, tip_offset=0.0)
    strokes = shape_strokes(args.shape, args.size, args.text, args.font)
    if args.text:
        args.shape = f'"{args.text}"' 
    turns_s = mm_s * m0.e_per_mm / e_turn
    print(f"{args.size:g} mm {args.shape} in {args.topping}: drawing at {mm_s:.1f} mm/s, "
          f"pusher about {turns_s:.2f} turn/s ({turns_s * 2:.2f} mm/s), pushing {args.precharge:g} s before moving.")

    if args.dry:
        m = at_spot(m0, 0.0, 0.0, 0.0, args.size)
        print("\n; practice (in the air)\n" + "\n".join(to_gcode(strokes, m, dry_run=True))
              + "\n\n; real\n" + "\n".join(to_gcode(strokes, m)))
        return


    from pumpkinpi.printer import Printer
    p = Printer(port=args.port or find_port())
    print(f"Connected on {p.port}")
    m = m0
    record = False                   # save where the head ends up, only once we know where it is
    try:
        for cmd in FROSTING_SETUP:
            p.send(cmd)
        p.food_mode = True          # from here on homing/probing/heating is refused
        p.send("M83")
        p.send(f"M220 S{args.speed:g}")   # FROSTING_SETUP slows everything to 15 %; this sets the real speed
        spot = load_spot() or dict(DEFAULT_SPOT)
        cx, cy, cz = position(p)
        if args.save_here:
            if max(abs(cx), abs(cy), abs(cz)) < 1e-6:
                print("The printer reports 0,0,0 (just turned on), so that's not a real position. Move the tip "
                      "with the printer's screen first.")
                return
            save_spot({"x": cx, "y": cy, "pipe_z": cz, "left_x": cx, "left_y": cy, "left_z": cz})
            print(f"Saved: pipe at X{cx:g} Y{cy:g}, tip height Z{cz:g}.")
            return
        esteps = number(p.send("M92"), r"E\s*(\d+(?:\.\d+)?)") or 424.9
        e_per_turn = MICROSTEPS_PER_REV / esteps
        if args.center:
            print("\nLifting 15 mm, homing X and Y only (no Z, no probe, no heat), then over the middle of the bed...")
            p.send("G91")
            p.send("G1 Z15 F600")
            p.send("G90")
            p.send("M400", wait_s=60)
            p.send("G28 X Y", wait_s=120, check=False)
            go(p, f"G0 X{BED_CENTER[0] - SYRINGE_OFFSET[0]:.1f} Y{BED_CENTER[1] - SYRINGE_OFFSET[1]:.1f} F3000")
            jog(p)
            x, y, z = position(p)
            save_spot({"x": x, "y": y, "pipe_z": z})
            print(f"Saved: pipe at X{x:g} Y{y:g}, tip height Z{z:g}.")
            record = True
        else:
            # Nothing is homed, so X/Y/Z only mean the same place while the printer stays on and nothing else
            # moves it. Check it is exactly where the last run left it; a restart or a move from the screen
            # would otherwise send the head into the frame (that was the loud crash).
            left = (spot.get("left_x"), spot.get("left_y"), spot.get("left_z"))
            if None not in left and max(abs(cx), abs(cy), abs(cz)) < 1e-6 and max(map(abs, left)) > 1e-6:
                # Just turned on: it reports 0,0,0 wherever the head is. Switched off, the head stays where the
                # last run left it (unless pushed by hand), so tell the printer that's where it is.
                p.send(f"G92 X{left[0]:.3f} Y{left[1]:.3f} Z{left[2]:.3f}")
                cx, cy, cz = left
                print("Printer was turned off and on: picking up from where the last run left the head.")
            if None not in left and max(abs(cx - left[0]), abs(cy - left[1]), abs(cz - left[2])) > 0.05:
                print(f"\nNOT piping: the printer says X{cx:g} Y{cy:g} Z{cz:g}, but the last run left it at "
                      f"X{left[0]:g} Y{left[1]:g} Z{left[2]:g}. It was moved (screen or hand), so it doesn't know "
                      f"where Z {spot['pipe_z']:g} is any more.\nFix (once): run  pipe_shape.py --center  "
                      "(homes X/Y, then lower the tip to 1 mm above the foil, e.g. type -30, then d / f, Enter).")
                return
            x, y, z = spot["x"], spot["y"], spot["pipe_z"]
            record = True
            print(f"\nGoing to X{x:g} Y{y:g}, piping at Z{z:g}.")
            go(p, f"G0 Z{max(cz, z + m0.lift + 10):.2f} F600")     # up first, never drag across the work
            go(p, f"G0 X{x:.2f} Y{y:.2f} F3000")
            if args.adjust:
                go(p, f"G0 Z{z:.2f} F600")
                jog(p)
                x, y, z = position(p)
                save_spot({"x": x, "y": y, "pipe_z": z})
        if args.prime:
            prime(p, m0.push_sign, e_per_turn)
            p.send(f"G1 E{-m0.push_sign * m0.retract:.3f} F300")   # pull back so it doesn't drip on the way down
            print("Wipe the tip now.")
        z -= m0.gap                  # the shape is piped with the tip at exactly the saved height
        m = at_spot(m0, x, y, z, args.size)
        practice, real = to_gcode(strokes, m, dry_run=True), to_gcode(strokes, m)
        if args.practice:
            run(p, practice, "Practice (in the air, nothing piped)")
            return
        # Close the gap between pusher and plunger left by whatever ran last (this script's pull-back, or
        # push.py's back-off), folded into the first push so the first line isn't empty.
        # At the start point, tip down: close the gap left by the last run, then run the pusher at drawing
        # speed for --precharge seconds so chocolate is flowing before the head moves.
        take = m.push_sign * (read_gap(m.retract) + args.precharge * args.turns * e_per_turn)
        fe = args.turns * e_per_turn * 60 / (args.speed / 100)          # pusher at --turns speed (M220 scales F)
        starts = [i for i, ln in enumerate(real) if ln.startswith("G1 E") and ln.endswith(" F120")]
        for n, i in enumerate(starts):   # each stroke's start push; the later ones get a short top-up too
            extra = take if n == 0 else m.push_sign * args.restart * args.turns * e_per_turn
            real[i] = f"G1 E{float(real[i].split()[1][1:]) + extra:.3f} F{fe:.0f}"
        run(p, real, "Piping")
        write_gap(m.retract)          # every shape ends with one pull-back
        print("Done.")
    except KeyboardInterrupt:
        print("\nStopping.")
        p.ser.write(b"M410\n")      # quick stop: drops whatever is still queued
        time.sleep(0.3)
        p.ser.reset_input_buffer()
        p.send("G91")
        p.send(f"G1 E{-m.push_sign * m.retract:.3f} F300")   # stop the ooze
        p.send("G1 Z10 F600")                              # lift the tip off the work
        write_gap(m.retract)
        p.send("G90")
        p.send("M400", wait_s=60)
        print("Stopped and lifted 10 mm.")
    finally:
        try:      # where the head is now: the next run only trusts the saved spot if it still matches
            spot = load_spot()
            if record:
                spot = load_spot() or dict(DEFAULT_SPOT)
                lx, ly, lz = position(p)
                save_spot({**spot, "left_x": lx, "left_y": ly, "left_z": lz})
        except Exception:
            pass
        try:
            p.send("M302 P0", check=False)
            p.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
