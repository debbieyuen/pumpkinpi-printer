"""Check the syringe (pancake) motor on E_M before the print head cover goes back on.

    python3 scripts/motor_test.py                 # printer on USB (Pi or Mac)
    python3 scripts/motor_test.py --port /dev/cu.usbserial-1410
    python3 scripts/motor_test.py --dry           # print the G-code only, no printer

Before you run it:
- Wiring is done with the printer OFF. Never plug or unplug a motor while it is on.
- Jumper joints are taped, the loose stock E motor plug is taped out of the way.
- The syringe is out (or the pusher has 10 mm of room both ways). Nothing on the bed.

What it does, asking you what you saw after each step:
1. Heaters off, cold extrusion allowed (M302 P1). Reads the E steps/mm and motor current.
2. Half a turn, slowly: does it turn smoothly, buzz, or do nothing?
3. Half a turn the same way again: which way did the pusher go?
4. Three turns down and three back at piping speed: any skipping or grinding?
5. Holds the motor powered for 60 s so you can feel how warm it gets.
6. Cold-extrusion guard back on (M302 P0), motors released (M84).
No homing, no heating, no X/Y/Z moves. Ctrl+C at any time releases the motor.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

MICROSTEPS_PER_REV = 200 * 16    # 1.8 degree motor, 16 microsteps (V3 SE default)

# Wiring as built (E_M pin -> 1.25 cord -> jumper -> pancake motor wire).
# Fixes are given as jumper swaps at the pancake motor's black Dupont plug.
FIX_BUZZ = ("Power OFF, then swap the WHITE and GRAY jumpers where they plug into the pancake motor's plug "
            "(so pin 2 goes to blue and pin 3 to green). Power on and run this again.")
FIX_DIRECTION = ("Power OFF, then swap the BLACK and WHITE jumpers where they plug into the pancake motor's plug "
                 "(pin 1 to green, pin 2 to black). Power on and run this again.")
FIX_NOTHING = ("Power OFF. Push every jumper in until no metal shows, reseat the 1.25 mm plug in E_M "
               "(top socket, above CR-TOUCH), then run this again.")


def ask(prompt: str, choices: dict[str, str]) -> str:
    opts = "  ".join(f"[{k}] {v}" for k, v in choices.items())
    while True:
        a = input(f"\n{prompt}\n  {opts}\n> ").strip().lower()[:1]
        if a in choices:
            return a


class Dry:
    """Stands in for the printer: prints each line, answers like stock V3 SE firmware."""
    def send(self, line: str, wait_s: float = 30.0) -> list[str]:
        print(f"  >> {line}")
        if line == "M92":
            return ["echo: M92 X80.00 Y80.00 Z400.00 E424.90", "ok"]
        return ["ok"]


def find_port() -> str:
    """PRINTER_PORT (environment or .env), else the printer's CH340 USB chip by id, else the first USB serial device.
    The by-id name matters on the Pi: the printer showed up as /dev/ttyUSB1, not ttyUSB0."""
    import glob
    import os
    port = os.environ.get("PRINTER_PORT")
    env = Path(__file__).resolve().parents[1] / ".env"
    if not port and env.exists():
        m = re.search(r"^\s*PRINTER_PORT\s*=\s*(\S+)", env.read_text(), re.M)
        port = m.group(1).strip("'\"") if m else None
    if port:
        return port
    ch340 = sorted(glob.glob("/dev/serial/by-id/usb-1a86*"))
    if ch340:
        return ch340[0]
    from serial.tools import list_ports
    for p in list_ports.comports():
        if p.device.startswith(("/dev/ttyUSB", "/dev/ttyACM", "/dev/cu.usbserial", "/dev/cu.usbmodem", "/dev/cu.wchusbserial")):
            return p.device
    sys.exit("No printer found on USB. Is it on and plugged in? Or pass --port.")


def number(lines: list[str], pattern: str) -> float | None:
    for ln in lines:
        m = re.search(pattern, ln)
        if m:
            return float(m.group(1))
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port (default: first USB serial device)")
    ap.add_argument("--dry", action="store_true", help="print the G-code, don't connect")
    args = ap.parse_args()

    print(__doc__.split("What it does")[0].split("Before you run it:")[1])
    if ask("All of the above true?", {"y": "yes, go", "n": "no, stop"}) != "y":
        sys.exit("Stopped. Nothing was sent to the printer.")

    if args.dry:
        p = Dry()
    else:
        from pumpkinpi.printer import Printer
        p = Printer(port=args.port or find_port())
        print(f"Connected on {p.port}")

    def send(line: str, wait_s: float = 60.0) -> list[str]:
        return p.send(line, wait_s=wait_s)

    try:
        # 1. Safe state and readings
        for cmd in ("M104 S0", "M140 S0", "M302 P1", "M83", "M84 S0", "M117 Motor test"):
            send(cmd)
        esteps = number(send("M92"), r"E\s*(\d+(?:\.\d+)?)") or number(send("M503", 10), r"M92 .*E(\d+(?:\.\d+)?)")
        if not esteps:
            sys.exit("Couldn't read E steps/mm from the printer (M92). Stopping.")
        cur = number(send("M906"), r"E\s*(\d+)")
        e_per_rev = MICROSTEPS_PER_REV / esteps
        half = round(e_per_rev / 2, 3)
        slow = round(e_per_rev * 60 / 4, 1)      # 1 turn every 4 s
        piping = round(e_per_rev * 60, 1)        # 1 turn per second
        print(f"\nE steps/mm {esteps:g}: one motor turn = E{e_per_rev:.3f} = 2 mm of pusher travel (Tr8x2 screw).")
        if cur is not None:
            print(f"E motor current {cur:g} mA (pancake motor is rated 1000 mA).")
            if cur > 1000:
                print("  That's above the motor's rating. Watch the heat check in step 5.")

        # 2. Does it turn?
        print("\nStep 2: half a turn, slowly (2 s). Watch the coupler.")
        send(f"G1 E{half} F{slow}")
        send("M400")
        a = ask("What did the motor do?", {"s": "turned smoothly", "b": "buzzed/shook, didn't turn",
                                            "n": "nothing at all"})
        if a == "b":
            sys.exit(f"\nCoil pair is split. {FIX_BUZZ}")
        if a == "n":
            sys.exit(f"\nNo power reaching the motor. {FIX_NOTHING}")

        # 3. Which way?
        print("\nStep 3: the same half turn again (positive E = pushing). Watch the pusher.")
        send(f"G1 E{half} F{slow}")
        send("M400")
        a = ask("Which way did the pusher move?", {"d": "down, toward the syringe (pushing)",
                                                   "u": "up, away from the syringe", "?": "couldn't tell"})
        if a == "u":
            send(f"G1 E-{half * 2} F{slow}")
            sys.exit(f"\nMotor runs backwards (put the pusher back where it started). {FIX_DIRECTION}")
        if a == "?":
            print("Mark the coupler with a pen and watch the pusher's nut. Running it again, 1 full turn.")
            send(f"G1 E{e_per_rev:.3f} F{slow}")
            send("M400")
            if ask("Which way?", {"d": "down (pushing)", "u": "up"}) == "u":
                send(f"G1 E-{half * 2 + e_per_rev:.3f} F{slow}")
                sys.exit(f"\nMotor runs backwards. {FIX_DIRECTION}")
            send(f"G1 E-{e_per_rev:.3f} F{slow}")
        send(f"G1 E-{half * 2} F{slow}")   # back to the start
        send("M400")

        # 4. Speed check
        print("\nStep 4: 3 turns down and 3 back at 1 turn/second (6 mm of pusher travel).")
        for _ in range(2):
            send(f"G1 E{e_per_rev * 3:.3f} F{piping}")
            send(f"G1 E-{e_per_rev * 3:.3f} F{piping}")
        send("M400")
        if ask("Did it run smoothly?", {"y": "yes", "n": "clicked, skipped or ground"}) == "n":
            print("\nSkipping means the motor can't keep up or something binds. Check the coupler set screws, "
                  "that the lead screw nut isn't tight in its pocket, and that the pusher doesn't rub. "
                  "Then run this again. If it still skips, tell Claude the current shown above.")
            return

        # 5. Heat
        print("\nStep 5: the motor stays powered for 60 s. Touch the motor's metal case near the end.")
        for s in range(60, 0, -10):
            print(f"  {s} s...")
            time.sleep(0 if args.dry else 10)
        a = ask("How warm is the motor?", {"c": "cool or a bit warm", "w": "warm but holdable",
                                          "h": "too hot to hold"})
        if a == "h":
            print("\nToo hot: the current is set higher than this small motor wants. Don't seal it up yet; "
                  "tell Claude and we'll lower it with M906 (and save it with M500).")
            return

        print("\nAll good: the motor turns, pushes the right way, keeps up at piping speed and runs cool. "
              "Safe to put the cover back on.")
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        for cmd in ("M302 P0", "M84", "M117 Motor test done"):
            try:
                send(cmd)
            except Exception:
                pass


if __name__ == "__main__":
    main()
