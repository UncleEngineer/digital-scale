# simple_scale_gui.py
import re
import threading
import queue
import time
import tkinter as tk
from tkinter import ttk, messagebox

# --- serial ---
import serial
from serial.tools import list_ports

PORT   = "COM3"   # change if needed
BAUD   = 9600     # try 9600 first
TO     = 0.5      # read timeout

CTRL_RE = re.compile(r"[\x00-\x1F\x7F]")              # remove control chars
LINE_NUM_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(kg|g|lb|lbs)?", re.I)

def clean_text(b: bytes) -> str:
    s = b.decode("utf-8", errors="ignore")
    s = CTRL_RE.sub("", s)
    return s.strip()

def to_kg(value: float, unit: str | None) -> float:
    u = (unit or "kg").lower()
    if u == "kg":
        return value
    if u == "g":
        return value / 1000.0
    if u in ("lb", "lbs"):
        return value * 0.45359237
    return value  # assume kg if unknown

class SerialReader(threading.Thread):
    def __init__(self, port, baud, out_q: queue.Queue, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.port = port
        self.baud = baud
        self.out_q = out_q
        self.stop_event = stop_event
        self.ser = None
        self.buf = b""

    def run(self):
        try:
            # If your BC30 is 7E1, change bytesize/parity/stopbits accordingly:
            # serial.SEVENBITS, serial.PARITY_EVEN, serial.STOPBITS_ONE
            self.ser = serial.Serial(self.port, self.baud, timeout=TO)
        except Exception as e:
            self.out_q.put(("status", f"Open error: {e}"))
            return

        self.out_q.put(("status", f"Connected {self.port} @ {self.baud}"))

        try:
            while not self.stop_event.is_set():
                chunk = self.ser.read(128)
                if not chunk:
                    continue

                # Accumulate, then try to split on any common terminator
                self.buf += chunk
                # Accept ETX (0x03), CR, or LF as frame boundaries
                for sep in (b"\x03", b"\r", b"\n"):
                    if sep in self.buf:
                        parts = self.buf.split(sep)
                        frames, self.buf = parts[:-1], parts[-1]
                        for fr in frames:
                            self._process_frame(fr)
                        break
                else:
                    # No terminator seen — still try to parse the chunk itself
                    self._process_frame(chunk)
        except Exception as e:
            self.out_q.put(("status", f"Read error: {e}"))
        finally:
            try:
                if self.ser and self.ser.is_open:
                    self.ser.close()
            except:
                pass
            self.out_q.put(("status", "Disconnected"))

    def _process_frame(self, data: bytes):
        # Clean control chars, e.g., strips STX (0x02) and others
        txt = clean_text(data)           # -> e.g., "000.80"
        if not txt:
            return
        m = LINE_NUM_RE.search(txt)
        if not m:
            return
        val = float(m.group(1))
        kg = to_kg(val, m.group(2))
        self.out_q.put(("weight", kg))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Scale Weight (kg)")
        self.geometry("420x220")
        self.minsize(380, 200)

        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.reader: SerialReader | None = None

        # --- top bar: port, baud, connect ---
        top = ttk.Frame(self, padding=10)
        top.pack(fill="x")
        ttk.Label(top, text="Port:").pack(side="left")
        self.port_cmb = ttk.Combobox(top, width=10, state="readonly",
                                     values=[p.device for p in list_ports.comports()] or [PORT])
        self.port_cmb.set(PORT)
        self.port_cmb.pack(side="left", padx=(5, 10))

        ttk.Label(top, text="Baud:").pack(side="left")
        self.baud_cmb = ttk.Combobox(top, width=8, state="readonly",
                                     values=[1200,2400,4800,9600,19200,38400,57600,115200])
        self.baud_cmb.set(str(BAUD))
        self.baud_cmb.pack(side="left", padx=(5, 10))

        self.btn_connect = ttk.Button(top, text="Connect", command=self.on_connect)
        self.btn_connect.pack(side="left", padx=5)
        self.btn_disconnect = ttk.Button(top, text="Disconnect", command=self.on_disconnect, state="disabled")
        self.btn_disconnect.pack(side="left", padx=5)

        self.status_var = tk.StringVar(value="Disconnected")
        ttk.Label(top, textvariable=self.status_var).pack(side="left", padx=10)

        # --- big weight label ---
        self.weight_var = tk.StringVar(value="0.000 kg")
        self.lbl = tk.Label(self, textvariable=self.weight_var, font=("Segoe UI", 48, "bold"))
        self.lbl.pack(expand=True, fill="both", padx=10, pady=10)

        # close hook + poll
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(60, self.poll_queue)

    def on_connect(self):
        if self.reader:  # already running
            return
        port = self.port_cmb.get()
        try:
            baud = int(self.baud_cmb.get())
        except:
            baud = BAUD
        self.stop_event.clear()
        self.reader = SerialReader(port, baud, self.queue, self.stop_event)
        self.reader.start()
        self.btn_connect.config(state="disabled")
        self.btn_disconnect.config(state="normal")
        self.status_var.set("Connecting...")

    def on_disconnect(self):
        if self.reader:
            self.stop_event.set()
            self.reader = None
        self.btn_connect.config(state="normal")
        self.btn_disconnect.config(state="disabled")
        self.status_var.set("Disconnected")

    def poll_queue(self):
        try:
            while True:
                typ, payload = self.queue.get_nowait()
                if typ == "weight":
                    self.weight_var.set(f"{payload:,.3f} kg")
                elif typ == "status":
                    self.status_var.set(payload)
        except queue.Empty:
            pass
        self.after(60, self.poll_queue)

    def on_close(self):
        self.on_disconnect()
        self.destroy()

if __name__ == "__main__":
    try:
        app = App()
        app.mainloop()
    except serial.SerialException as e:
        messagebox.showerror("Serial error", str(e))
