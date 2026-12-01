"""Turn the syringe motor until you press Ctrl+C. For flow tests, priming, and moving the pusher to load.

    python3 scripts/push.py              # push the plunger down (frosting comes out), 1 turn every 2 s
    python3 scripts/push.py --speed 1    # 1 turn per second
    python3 scripts/push.py --down       # same as no flag: lower the pusher onto the plunger
    python3 scripts/push.py --up         # raise the pusher (to load or unload the syringe)
    python3 scripts/push.py --dry        # print the G-code only, no printer

Ctrl+C stops it: the printer is told to stop at once (M410), and after a push the plunger backs off
half a millimetre so the frosting stops oozing. Heaters stay off; no homing, no X/Y/Z moves.
Stop the PumpkinPi server first if it is running (sudo systemctl stop pumpkinpi): only one program
can hold the printer's port.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from motor_test import MICROSTEPS_PER_REV, Dry, find_port, number  # noqa: E402

CHUNK_S = 0.5           # each move lasts about half a second, so Ctrl+C stops it within ~1 s
MAX_SPEED = 5.0         # turns per second (10 mm/s of pusher travel); the pancake motor loses torque above this
BACKOFF_MM = 0.5        # plunger travel undone after a push (pusher cup holds the pad for ~1 mm)
LEAD_MM = 2.0           # Tr8x2: 2 mm of pusher travel per motor turn


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--speed", type=float, default=0.5, help="motor turns per second, 0.05 to 5 (default 0.5)")
    way = ap.add_mutually_exclusive_group()
    way.add_argument("--up", action="store_true", help="raise the pusher instead of pushing")
    way.add_argument("--down", action="store_true", help="lower the pusher / push (the default)")
    ap.add_argument("--port", help="serial port (default: the printer's USB id)")
    ap.add_argument("--dry", action="store_true", help="print the G-code, don't connect")
    args = ap.parse_args()
    if not 0.05 <= args.speed <= MAX_SPEED:
        sys.exit(f"--speed must be between 0.05 and {MAX_SPEED:g} turns per second")

    if args.dry:
        p = Dry()
    else:
        from pumpkinpi.printer import Printer
        p = Printer(port=args.port or find_port())

    for cmd in ("M104 S0", "M140 S0", "M302 P1", "M83", "M84 S0"):
        p.send(cmd)
    esteps = number(p.send("M92"), r"E\s*(\d+(?:\.\d+)?)")
    if not esteps:
        sys.exit("Couldn't read E steps/mm from the printer (M92).")
    e_per_turn = MICROSTEPS_PER_REV / esteps
    # The firmware caps E speed (M203). Above it the printer silently runs slower, so say so.
    e_max = number(p.send("M203"), r"E\s*(\d+(?:\.\d+)?)")
    if e_max and args.speed * e_per_turn > e_max:
        top = e_max / e_per_turn
        print(f"Note: the printer limits E to {e_max:g} mm/s, so the motor tops out at {top:.2f} turn/s. "
              f"To lift that limit: M203 E{args.speed * e_per_turn:.0f} (add M500 to keep it).")
    CHUNK_TURNS = max(0.25, args.speed * CHUNK_S)
    # Which way pushes comes from machine.json (push_sign), the same setting the piping uses.
    from pumpkinpi.toolpath import Machine
    push_sign = Machine.load().push_sign
    sign = -push_sign if args.up else push_sign
    chunk = sign * e_per_turn * CHUNK_TURNS
    feed = e_per_turn * args.speed * 60
    chunk_s = CHUNK_TURNS / args.speed
    word = "Raising the pusher" if args.up else "Pushing"
    print(f"{word} at {args.speed:g} turn/s ({args.speed * LEAD_MM:g} mm/s of pusher travel). "
          f"E steps/mm {esteps:g}. Ctrl+C to stop.")

    turns, start = 0.0, time.time()
    try:
        while True:
            p.send(f"G1 E{chunk:.4f} F{feed:.1f}")
            turns += CHUNK_TURNS
            print(f"\r  {turns:6.2f} turns, {turns * LEAD_MM:6.1f} mm of pusher travel", end="", flush=True)
            # Wait for most of this move so only ~1 more is queued behind it.
            time.sleep(chunk_s * 0.8 if not args.dry else 0.05)
            if args.dry and turns >= 1:
                raise KeyboardInterrupt
    except KeyboardInterrupt:
        print("\nStopping.")
        if not args.dry:
            p.ser.write(b"M410\n")        # quick stop: drops whatever is still queued
            time.sleep(0.3)
            p.ser.reset_input_buffer()
        if not args.up:
            try:   # tell pipe_shape.py how far the pusher now sits off the plunger
                (Path(__file__).resolve().parents[1] / "pusher_gap.json").write_text(
                    '{"e": %.4f}\n' % (BACKOFF_MM / LEAD_MM * e_per_turn))
            except OSError:
                pass
            p.send(f"G1 E{-push_sign * BACKOFF_MM / LEAD_MM * e_per_turn:.4f} F{feed:.1f}")
        p.send("M400")
        print(f"Stopped after {turns:.2f} turns ({turns * LEAD_MM:.1f} mm of pusher travel, "
              f"about {time.time() - start:.0f} s).")
    finally:
        try:
            p.send("M302 P0")
        except Exception:
            pass


if __name__ == "__main__":
    main()
