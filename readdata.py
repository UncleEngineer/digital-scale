# read_serial_com3_clean.py
import re
import serial
from serial.tools import list_ports

print("Available ports:")
for p in list_ports.comports():
    print(" ", p.device)

PORT = "COM3"
BAUD = 9600
TIMEOUT = 1

# precompile: remove ASCII control chars 0x00–0x1F and 0x7F
CTRL_RE = re.compile(r"[\x00-\x1F\x7F]")
NUM_RE  = re.compile(r"([+-]?\d+(?:\.\d+)?)")  # first number

def clean_text(b: bytes) -> str:
    s = b.decode("utf-8", errors="ignore")
    s = CTRL_RE.sub("", s)           # strip control chars (e.g., \x02)
    return s.strip()

try:
    with serial.Serial(PORT, BAUD, timeout=TIMEOUT) as ser:
        print(f"Opened {PORT} at {BAUD} baud. Waiting for data...")
        while True:
            raw = ser.readline()                 # ends on \n or timeout
            if not raw:
                continue
            txt = clean_text(raw)                # e.g., "000.80"
            print("RAW repr:", repr(raw))        # debug: shows control chars
            print("CLEAN  :", txt)

            m = NUM_RE.search(txt)
            if m:
                value = float(m.group(1))
                print("VALUE :", value)          # -> 0.8 if scale sends kilograms
            else:
                print("No numeric value found.")
except serial.SerialException as e:
    print("Serial error:", e)
except KeyboardInterrupt:
    print("\nStopped by user.")
