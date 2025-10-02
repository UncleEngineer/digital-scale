#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fresh-Market Scale POS (Mettler Toledo BC30)
--------------------------------------------
- Live weight from serial (COM3 by default), big display
- Add item (name + price/kg) -> uses current weight (kg)
- Cart table (Treeview)
- Auto totals
- Save to CSV / Excel
- Connect/Disconnect with port + baud selection
- Non-blocking serial reader thread with safe UI updates

Requires:
    pip install pyserial pandas openpyxl
Tested on Windows (COM ports). Should also work on Linux/macOS with /dev/tty*.
"""

import re
import sys
import time
import queue
import threading
import datetime as dt
from dataclasses import dataclass, field

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# Optional exports
try:
    import pandas as pd
except Exception:
    pd = None

# ---- Serial (pyserial) ----
try:
    import serial
    from serial.tools import list_ports
except Exception:
    serial = None
    list_ports = None


# ---------------------------
# Config & Helpers
# ---------------------------
DEFAULT_PORT = "COM3"     # Change if needed
DEFAULT_BAUD = 9600       # Many BC scales use 9600 7E1 or 9600 8N1; try 9600 8N1 first
BYTESIZE = 8              # serial.EIGHTBITS
PARITY = "N"              # 'N', 'E', 'O'
STOPBITS = 1
READ_TIMEOUT = 0.5

# Regex: common BC lines look like: "ST,GS,+  1.234 kg" or "US,NT,+ 0.000 kg"
RE_BC = re.compile(
    r"""
    (?P<stable>ST|US)?      # stability flag (optional)
    [,\s]*                  # separators
    (?P<mode>GS|NT|TR|NW)?  # gross/net/tare (optional)
    [,\s]*[+\-]?\s*
    (?P<value>\d+(\.\d+)?)  # number
    \s*(?P<unit>kg|g|lb|lbs)? # unit
    """,
    re.IGNORECASE | re.VERBOSE,
)

def try_parse_weight(line: str):
    """
    Parse a weight (float, kg) and stability flag from a scale message line.
    - Returns (weight_kg: float, stable: bool) or (None, None) if not found.
    - Converts g/lb to kg when unit indicated.
    """
    if not line:
        return None, None
    m = RE_BC.search(line)
    if m:
        val = float(m.group("value"))
        unit = (m.group("unit") or "kg").lower()
        stflag = (m.group("stable") or "").upper() == "ST"
        # Unit convert to kg
        if unit == "kg":
            weight_kg = val
        elif unit == "g":
            weight_kg = val / 1000.0
        elif unit in ("lb", "lbs"):
            weight_kg = val * 0.45359237
        else:
            # Unknown unit -> assume kg
            weight_kg = val
        return weight_kg, stflag

    # Fallback: first float in the line (assume kg)
    m2 = re.search(r"([+-]?\d+(?:\.\d+)?)", line)
    if m2:
        return float(m2.group(1)), None
    return None, None


@dataclass
class CartItem:
    idx: int
    name: str
    weight_kg: float
    price_per_kg: float
    total: float = field(init=False)
    timestamp: str = field(default_factory=lambda: dt.datetime.now().strftime("%H:%M:%S"))

    def __post_init__(self):
        self.total = round(self.weight_kg * self.price_per_kg, 2)


# ---------------------------
# Serial Reader Thread
# ---------------------------
class SerialReader(threading.Thread):
    def __init__(self, port, baud, bytesize, parity, stopbits, q: queue.Queue, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.port = port
        self.baud = baud
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.q = q
        self.stop_event = stop_event
        self.ser = None

    def open_serial(self):
        parity_map = {
            "N": serial.PARITY_NONE,
            "E": serial.PARITY_EVEN,
            "O": serial.PARITY_ODD,
        }
        self.ser = serial.Serial(
            self.port,
            self.baud,
            timeout=READ_TIMEOUT,
            bytesize=serial.EIGHTBITS if self.bytesize == 8 else serial.SEVENBITS,
            parity=parity_map.get(self.parity.upper(), serial.PARITY_NONE),
            stopbits=serial.STOPBITS_ONE if self.stopbits == 1 else serial.STOPBITS_TWO,
        )

    def run(self):
        try:
            self.open_serial()
        except Exception as e:
            self.q.put(("error", f"Serial open error: {e}"))
            return

        self.q.put(("status", f"Connected {self.port} @ {self.baud}"))
        buf = b""
        try:
            while not self.stop_event.is_set():
                try:
                    chunk = self.ser.read(128)
                    if not chunk:
                        continue
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        text = line.decode("utf-8", errors="ignore").strip()
                        wkg, stable = try_parse_weight(text)
                        if wkg is not None:
                            self.q.put(("weight", (wkg, stable, text)))
                        else:
                            # Raw debug
                            self.q.put(("raw", text))
                except Exception as er:
                    self.q.put(("error", f"Serial read error: {er}"))
                    time.sleep(0.2)
        finally:
            try:
                if self.ser and self.ser.is_open:
                    self.ser.close()
            except:
                pass
            self.q.put(("status", "Disconnected"))

    # Optional: send commands (ZERO/TARE) if your BC30 protocol allows
    def write_line(self, cmd: str):
        try:
            if self.ser and self.ser.is_open:
                self.ser.write((cmd + "\r\n").encode("ascii", errors="ignore"))
        except Exception as e:
            self.q.put(("error", f"Write error: {e}"))


# ---------------------------
# Tkinter App
# ---------------------------
class ScalePOS(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Fresh Market Scale POS (Mettler Toledo BC30)")
        self.geometry("980x680")
        self.minsize(900, 620)

        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.reader: SerialReader | None = None

        self.current_weight = 0.0
        self.current_stable = False
        self.cart: list[CartItem] = []
        self.item_counter = 0

        self._build_ui()
        self._after_poll()

    # UI
    def _build_ui(self):
        # --- Top Bar: Port, Baud, Connect ---
        top = ttk.Frame(self, padding=(10, 10))
        top.pack(fill="x")

        ttk.Label(top, text="Port:").pack(side="left")
        self.port_cmb = ttk.Combobox(top, width=12, state="readonly", values=self._list_ports())
        self.port_cmb.set(DEFAULT_PORT)
        self.port_cmb.pack(side="left", padx=(5, 15))

        ttk.Label(top, text="Baud:").pack(side="left")
        self.baud_cmb = ttk.Combobox(top, width=8, state="readonly", values=[1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200])
        self.baud_cmb.set(str(DEFAULT_BAUD))
        self.baud_cmb.pack(side="left", padx=(5, 15))

        self.btn_connect = ttk.Button(top, text="Connect", command=self.on_connect)
        self.btn_connect.pack(side="left", padx=5)
        self.btn_disconnect = ttk.Button(top, text="Disconnect", command=self.on_disconnect, state="disabled")
        self.btn_disconnect.pack(side="left", padx=5)

        self.status_var = tk.StringVar(value="Disconnected")
        ttk.Label(top, textvariable=self.status_var, foreground="#444").pack(side="left", padx=20)

        # --- Live Weight Display ---
        live = ttk.Frame(self, padding=(10, 0, 10, 10))
        live.pack(fill="x")

        self.weight_var = tk.StringVar(value="0.000 kg")
        self.weight_lbl = tk.Label(live, textvariable=self.weight_var, font=("Segoe UI", 48, "bold"), fg="#0c630c")
        self.weight_lbl.pack(side="left", padx=10)

        self.stable_var = tk.StringVar(value="UNSTABLE")
        self.stable_lbl = ttk.Label(live, textvariable=self.stable_var, foreground="#a00")
        self.stable_lbl.pack(side="left", padx=20)

        # --- Item Entry ---
        entry = ttk.LabelFrame(self, text="Add Item", padding=10)
        entry.pack(fill="x", padx=10, pady=(0, 10))

        ttk.Label(entry, text="Item name").grid(row=0, column=0, sticky="w")
        self.name_ent = ttk.Entry(entry, width=30)
        self.name_ent.grid(row=1, column=0, sticky="we", padx=(0, 10))

        ttk.Label(entry, text="Price / kg").grid(row=0, column=1, sticky="w")
        self.price_ent = ttk.Entry(entry, width=12)
        self.price_ent.insert(0, "100.00")
        self.price_ent.grid(row=1, column=1, sticky="w", padx=(0, 10))

        ttk.Label(entry, text="Use weight").grid(row=0, column=2, sticky="w")
        self.use_weight_var = tk.StringVar(value="live")
        use_live = ttk.Radiobutton(entry, text="Live", variable=self.use_weight_var, value="live")
        use_live.grid(row=1, column=2, sticky="w")
        use_manual = ttk.Radiobutton(entry, text="Manual (kg)", variable=self.use_weight_var, value="manual")
        use_manual.grid(row=1, column=3, sticky="w", padx=(10, 0))
        self.manual_ent = ttk.Entry(entry, width=10)
        self.manual_ent.insert(0, "0.000")
        self.manual_ent.grid(row=1, column=4, sticky="w", padx=(5, 10))

        self.btn_add = ttk.Button(entry, text="Add (Enter)", command=self.on_add_item)
        self.btn_add.grid(row=1, column=5, sticky="w", padx=(10, 0))

        for c in range(6):
            entry.grid_columnconfigure(c, weight=1 if c == 0 else 0)

        # --- Cart Table ---
        table = ttk.Frame(self, padding=(10, 0))
        table.pack(fill="both", expand=True)

        columns = ("#","name","wkg","price","total","time")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", height=10)
        self.tree.heading("#", text="#")
        self.tree.heading("name", text="Item")
        self.tree.heading("wkg", text="Weight (kg)")
        self.tree.heading("price", text="Price/kg")
        self.tree.heading("total", text="Line Total")
        self.tree.heading("time", text="Time")

        self.tree.column("#", width=40, anchor="center")
        self.tree.column("name", width=220)
        self.tree.column("wkg", width=110, anchor="e")
        self.tree.column("price", width=110, anchor="e")
        self.tree.column("total", width=110, anchor="e")
        self.tree.column("time", width=90, anchor="center")

        self.tree.pack(side="left", fill="both", expand=True)
        vsb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscroll=vsb.set)
        vsb.pack(side="right", fill="y")

        # --- Bottom Bar: Totals & Actions ---
        bottom = ttk.Frame(self, padding=10)
        bottom.pack(fill="x")

        self.total_var = tk.StringVar(value="0.00")
        ttk.Label(bottom, text="Grand Total:", font=("Segoe UI", 14, "bold")).pack(side="left")
        ttk.Label(bottom, textvariable=self.total_var, font=("Segoe UI", 20, "bold"), foreground="#0a4").pack(side="left", padx=(10, 30))

        self.btn_remove = ttk.Button(bottom, text="Remove Selected (Del)", command=self.on_remove_selected)
        self.btn_remove.pack(side="left", padx=5)
        self.btn_clear = ttk.Button(bottom, text="Clear Cart", command=self.on_clear_cart)
        self.btn_clear.pack(side="left", padx=5)

        self.btn_save_csv = ttk.Button(bottom, text="Save CSV", command=self.on_save_csv)
        self.btn_save_csv.pack(side="right", padx=5)
        self.btn_save_xlsx = ttk.Button(bottom, text="Save Excel", command=self.on_save_xlsx)
        self.btn_save_xlsx.pack(side="right", padx=5)

        # Shortcuts
        self.bind("<Return>", lambda e: self.on_add_item())
        self.bind("<Delete>", lambda e: self.on_remove_selected())
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        # Styling (small improvements)
        style = ttk.Style(self)
        if sys.platform == "win32":
            style.theme_use("clam")

    def _list_ports(self):
        if list_ports is None:
            return [DEFAULT_PORT]
        ports = [p.device for p in list_ports.comports()]
        return ports or [DEFAULT_PORT]

    # ---- Serial connect/disconnect ----
    def on_connect(self):
        if serial is None:
            messagebox.showerror("Missing dependency", "pyserial not installed.\n\npip install pyserial")
            return
        if self.reader is not None:
            return
        port = self.port_cmb.get()
        try:
            baud = int(self.baud_cmb.get())
        except:
            baud = DEFAULT_BAUD

        self.stop_event.clear()
        self.reader = SerialReader(
            port=port,
            baud=baud,
            bytesize=BYTESIZE,
            parity=PARITY,
            stopbits=STOPBITS,
            q=self.queue,
            stop_event=self.stop_event
        )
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

    # ---- Queue Polling from serial thread ----
    def _after_poll(self):
        try:
            while True:
                msg_type, payload = self.queue.get_nowait()
                if msg_type == "weight":
                    wkg, stable, raw = payload
                    self.current_weight = wkg
                    self.current_stable = bool(stable)
                    self._update_live_display()
                elif msg_type == "status":
                    self.status_var.set(payload)
                elif msg_type == "error":
                    self.status_var.set(str(payload))
                elif msg_type == "raw":
                    # Uncomment to debug raw lines:
                    # print("RAW:", payload)
                    pass
        except queue.Empty:
            pass
        # schedule again
        self.after(60, self._after_poll)

    def _update_live_display(self):
        txt = f"{self.current_weight:,.3f} kg"
        self.weight_var.set(txt)
        if self.current_stable:
            self.stable_var.set("STABLE")
            self.stable_lbl.configure(foreground="#0a6")
            self.weight_lbl.configure(fg="#0c630c")
        else:
            self.stable_var.set("UNSTABLE")
            self.stable_lbl.configure(foreground="#a00")
            self.weight_lbl.configure(fg="#888")

    # ---- Cart Operations ----
    def on_add_item(self):
        name = self.name_ent.get().strip() or "Item"
        price_txt = self.price_ent.get().strip()
        try:
            price = float(price_txt)
            if price < 0:
                raise ValueError
        except:
            messagebox.showerror("Invalid price", "Please enter a valid Price/kg (non-negative number).")
            return

        if self.use_weight_var.get() == "manual":
            wtxt = self.manual_ent.get().strip()
            try:
                wkg = float(wtxt)
                if wkg <= 0:
                    raise ValueError
            except:
                messagebox.showerror("Invalid weight", "Please enter a valid manual weight (kg).")
                return
        else:
            wkg = max(0.0, self.current_weight)
            if wkg <= 0:
                if not messagebox.askyesno("Zero weight", "Live weight is 0.000 kg. Add item anyway?"):
                    return

        self.item_counter += 1
        item = CartItem(idx=self.item_counter, name=name, weight_kg=round(wkg, 3), price_per_kg=round(price, 2))
        self.cart.append(item)
        self.tree.insert("", "end", values=(item.idx, item.name, f"{item.weight_kg:.3f}", f"{item.price_per_kg:.2f}", f"{item.total:.2f}", item.timestamp))
        self._update_total()
        # convenience
        self.name_ent.delete(0, "end")
        self.manual_ent.delete(0, "end")
        self.manual_ent.insert(0, "0.000")
        self.name_ent.focus_set()

    def on_remove_selected(self):
        sel = self.tree.selection()
        if not sel:
            return
        ids = set()
        for iid in sel:
            vals = self.tree.item(iid, "values")
            if vals:
                ids.add(int(vals[0]))
        self.tree.delete(*sel)
        self.cart = [c for c in self.cart if c.idx not in ids]
        self._update_total()

    def on_clear_cart(self):
        if not self.cart:
            return
        if messagebox.askyesno("Clear", "Clear the entire cart?"):
            for iid in self.tree.get_children():
                self.tree.delete(iid)
            self.cart.clear()
            self._update_total()
            self.item_counter = 0

    def _update_total(self):
        total = sum(c.total for c in self.cart)
        self.total_var.set(f"{total:,.2f}")

    # ---- Save ----
    def on_save_csv(self):
        if not self.cart:
            messagebox.showwarning("Empty", "Nothing to save.")
            return
        f = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")], initialfile=f"receipt_{dt.datetime.now():%Y%m%d_%H%M%S}.csv")
        if not f:
            return
        try:
            with open(f, "w", encoding="utf-8") as fp:
                fp.write("No,Item,Weight(kg),Price/kg,Line Total,Time\n")
                for c in self.cart:
                    fp.write(f"{c.idx},{c.name},{c.weight_kg:.3f},{c.price_per_kg:.2f},{c.total:.2f},{c.timestamp}\n")
            messagebox.showinfo("Saved", f"Saved CSV:\n{f}")
        except Exception as e:
            messagebox.showerror("Save error", str(e))

    def on_save_xlsx(self):
        if pd is None:
            messagebox.showerror("Missing dependency", "pandas/openpyxl not installed.\n\npip install pandas openpyxl")
            return
        if not self.cart:
            messagebox.showwarning("Empty", "Nothing to save.")
            return
        f = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")], initialfile=f"receipt_{dt.datetime.now():%Y%m%d_%H%M%S}.xlsx")
        if not f:
            return
        try:
            data = [{
                "No": c.idx,
                "Item": c.name,
                "Weight (kg)": c.weight_kg,
                "Price/kg": c.price_per_kg,
                "Line Total": c.total,
                "Time": c.timestamp
            } for c in self.cart]
            df = pd.DataFrame(data)
            # Add grand total row
            grand = round(sum(c.total for c in self.cart), 2)
            df.loc[len(df)] = ["", "Grand Total", "", "", grand, ""]
            df.to_excel(f, index=False)
            messagebox.showinfo("Saved", f"Saved Excel:\n{f}")
        except Exception as e:
            messagebox.showerror("Save error", str(e))

    # ---- Close ----
    def on_close(self):
        self.on_disconnect()
        self.destroy()


# ---------------------------
# Main
# ---------------------------
if __name__ == "__main__":
    app = ScalePOS()
    app.mainloop()
