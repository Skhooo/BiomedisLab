"""
NTC Data Logger
Install: pip install pyserial matplotlib
Run:     python ntc_logger.py

Close Arduino IDE Serial Monitor/Plotter before connecting.
"""

import csv
import queue
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import serial
from serial.tools import list_ports

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg


# ----------------------------------------------------------------- settings
DEFAULT_BAUDRATE = 115200
DEFAULT_DURATION = 40
RECOMMENDED_DURATION = 40
DURATIONS = ["10", "20", "30", "40", "50", "60"]
LIVE_WINDOW_S = 30          # seconds shown in the live preview
LIVE_BUFFER = 5000          # max samples kept for the live preview
PLOT_INTERVAL_MS = 100      # plot refresh period
QUEUE_INTERVAL_MS = 30      # serial queue polling period

NUMBER_RE = re.compile(r"[-+]?(?:\d*\.\d+|\d+)")

# ------------------------------------------------------------------ palette
BG = "#f4f6f9"
CARD = "#ffffff"
TEXT = "#1f2937"
MUTED = "#6b7280"
ACCENT = "#2563eb"
GREEN = "#16a34a"
RED = "#dc2626"
GRAY = "#9ca3af"
LINE = "#e5e7eb"


class NTCDataLogger:
    def __init__(self, root):
        self.root = root
        self.root.title("NTC Data Logger")
        self.root.geometry("980x680")
        self.root.minsize(820, 580)
        self.root.configure(bg=BG)

        # serial state
        self.serial_conn = None
        self.stop_reader = None
        self.data_queue = queue.Queue()

        # capture state
        self.recording = False
        self.start_time = None
        self.duration = DEFAULT_DURATION
        self.samples = []            # rows for CSV
        self.plot_times = []
        self.plot_values = []

        # live preview state
        self.live = deque(maxlen=LIVE_BUFFER)   # (monotonic, value)
        self.plot_dirty = False
        self.plot_mode = None

        self.setup_style()
        self.build_ui()
        self.refresh_ports()
        self.set_plot_mode("live")

        self.root.after(QUEUE_INTERVAL_MS, self.process_queue)
        self.root.after(PLOT_INTERVAL_MS, self.redraw_plot)
        self.root.protocol("WM_DELETE_WINDOW", self.close_app)

    # ------------------------------------------------------------------ UI
    def setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=BG, foreground=TEXT,
                        font=("Segoe UI", 10))
        style.configure("Card.TFrame", background=CARD)
        style.configure("Card.TLabel", background=CARD, foreground=TEXT)
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED,
                        font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT,
                        font=("Segoe UI", 18, "bold"))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED)
        style.configure("StatName.TLabel", background=CARD, foreground=MUTED,
                        font=("Segoe UI", 9))
        style.configure("StatValue.TLabel", background=CARD, foreground=TEXT,
                        font=("Segoe UI", 13, "bold"))
        style.configure("Big.TLabel", background=CARD, foreground=ACCENT,
                        font=("Segoe UI", 26, "bold"))
        style.configure("Countdown.TLabel", background=BG, foreground=TEXT,
                        font=("Segoe UI", 12, "bold"))
        style.configure("Status.TLabel", background=BG, foreground=MUTED,
                        font=("Segoe UI", 9))

        style.configure("TButton", padding=(12, 6))
        style.configure("Accent.TButton", background=ACCENT, foreground="white",
                        padding=(14, 7), font=("Segoe UI", 10, "bold"))
        style.map("Accent.TButton",
                  background=[("disabled", LINE), ("active", "#1d4ed8")],
                  foreground=[("disabled", GRAY)])
        style.configure("Danger.TButton", background=RED, foreground="white",
                        padding=(14, 7), font=("Segoe UI", 10, "bold"))
        style.map("Danger.TButton",
                  background=[("disabled", LINE), ("active", "#b91c1c")],
                  foreground=[("disabled", GRAY)])
        style.configure("TCombobox", padding=4)
        style.configure("TEntry", padding=4)
        style.configure("Capture.Horizontal.TProgressbar",
                        troughcolor=LINE, background=ACCENT,
                        bordercolor=LINE, lightcolor=ACCENT, darkcolor=ACCENT)

    def card(self, parent):
        frame = tk.Frame(parent, bg=CARD, highlightbackground=LINE,
                         highlightthickness=1)
        inner = ttk.Frame(frame, style="Card.TFrame", padding=12)
        inner.pack(fill="both", expand=True)
        return frame, inner

    def build_ui(self):
        main = ttk.Frame(self.root, padding=(18, 14))
        main.pack(fill="both", expand=True)

        # ---- header
        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 12))
        left = ttk.Frame(header)
        left.pack(side="left")
        ttk.Label(left, text="NTC Data Logger", style="Title.TLabel").pack(anchor="w")
        ttk.Label(left, text="ESP32 / Arduino  •  USB Serial  •  CSV export",
                  style="Subtitle.TLabel").pack(anchor="w")

        status_box = ttk.Frame(header)
        status_box.pack(side="right")
        self.status_dot = tk.Canvas(status_box, width=14, height=14, bg=BG,
                                    highlightthickness=0)
        self.status_dot.pack(side="left", padx=(0, 6))
        self.dot_id = self.status_dot.create_oval(2, 2, 12, 12, fill=GRAY, outline="")
        self.status_var = tk.StringVar(value="Disconnected")
        ttk.Label(status_box, textvariable=self.status_var,
                  font=("Segoe UI", 10, "bold")).pack(side="left")

        # ---- control row (connection + capture)
        row = ttk.Frame(main)
        row.pack(fill="x", pady=(0, 10))
        row.columnconfigure(0, weight=3)
        row.columnconfigure(1, weight=2)

        conn_card, conn = self.card(row)
        conn_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        ttk.Label(conn, text="CONNECTION", style="Muted.TLabel").grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 6))

        ttk.Label(conn, text="Port", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(conn, textvariable=self.port_var,
                                     width=11, state="readonly")
        self.port_box.grid(row=1, column=1, padx=(6, 4))
        ttk.Button(conn, text="⟳", width=3, command=self.refresh_ports).grid(
            row=1, column=2, padx=(0, 12))

        ttk.Label(conn, text="Baud", style="Card.TLabel").grid(row=1, column=3, sticky="w")
        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUDRATE))
        ttk.Entry(conn, textvariable=self.baud_var, width=9).grid(
            row=1, column=4, padx=(6, 12))
        self.connect_button = ttk.Button(conn, text="Connect",
                                         command=self.toggle_connection)
        self.connect_button.grid(row=1, column=5)

        cap_card, cap = self.card(row)
        cap_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        ttk.Label(cap, text="CAPTURE", style="Muted.TLabel").grid(
            row=0, column=0, columnspan=5, sticky="w", pady=(0, 6))

        ttk.Label(cap, text="Duration", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        self.duration_var = tk.StringVar(value=str(DEFAULT_DURATION))
        self.duration_box = ttk.Combobox(cap, textvariable=self.duration_var,
                                         values=DURATIONS, width=4, state="readonly")
        self.duration_box.grid(row=1, column=1, padx=6)
        self.duration_box.bind("<<ComboboxSelected>>", self.on_duration_change)
        ttk.Label(cap, text="s", style="Card.TLabel").grid(row=1, column=2, padx=(0, 12))
        ttk.Label(cap, text=f"Recommended: {RECOMMENDED_DURATION} s",
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=5,
                                             sticky="w", pady=(6, 0))

        self.capture_button = ttk.Button(cap, text="▶  Start",
                                         style="Accent.TButton",
                                         command=self.start_capture,
                                         state="disabled")
        self.capture_button.grid(row=1, column=3, padx=(0, 6))
        self.stop_button = ttk.Button(cap, text="■  Stop", style="Danger.TButton",
                                      command=self.stop_capture, state="disabled")
        self.stop_button.grid(row=1, column=4)

        # ---- readout + statistics
        stats_card, stats = self.card(main)
        stats_card.pack(fill="x", pady=(0, 10))

        live_box = ttk.Frame(stats, style="Card.TFrame")
        live_box.pack(side="left", padx=(0, 28))
        ttk.Label(live_box, text="CURRENT VALUE", style="Muted.TLabel").pack(anchor="w")
        self.value_var = tk.StringVar(value="--")
        ttk.Label(live_box, textvariable=self.value_var, style="Big.TLabel").pack(anchor="w")

        self.stat_vars = {}
        for key, name in (("n", "Samples"), ("rate", "Rate (Hz)"),
                          ("min", "Min"), ("max", "Max"), ("mean", "Mean")):
            box = ttk.Frame(stats, style="Card.TFrame")
            box.pack(side="left", padx=14)
            ttk.Label(box, text=name, style="StatName.TLabel").pack(anchor="w")
            var = tk.StringVar(value="--")
            ttk.Label(box, textvariable=var, style="StatValue.TLabel").pack(anchor="w")
            self.stat_vars[key] = var

        # ---- plot
        plot_card, plot_inner = self.card(main)
        plot_card.pack(fill="both", expand=True)
        plot_inner.configure(padding=4)

        self.figure = Figure(figsize=(7, 4), dpi=100, facecolor=CARD)
        self.ax = self.figure.add_subplot(111)
        (self.line,) = self.ax.plot([], [], linewidth=1.6, color=ACCENT)

        self.canvas = FigureCanvasTkAgg(self.figure, master=plot_inner)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        # ---- bottom: countdown, progress, message
        bottom = ttk.Frame(main)
        bottom.pack(fill="x", pady=(10, 0))
        self.countdown_var = tk.StringVar(
            value=f"Ready: {DEFAULT_DURATION:04.1f} s")
        ttk.Label(bottom, textvariable=self.countdown_var,
                  style="Countdown.TLabel", width=22).pack(side="left")
        self.progress = ttk.Progressbar(bottom, style="Capture.Horizontal.TProgressbar",
                                        mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True, padx=12)
        self.message_var = tk.StringVar(
            value="Connect the device, choose a duration, then start capture.")
        ttk.Label(main, textvariable=self.message_var,
                  style="Status.TLabel").pack(anchor="w", pady=(6, 0))

    # ------------------------------------------------------------- helpers
    def set_status(self, text, color):
        self.status_var.set(text)
        self.status_dot.itemconfig(self.dot_id, fill=color)

    def set_plot_mode(self, mode):
        """Configure axes for 'live' preview or 'capture' view."""
        self.plot_mode = mode
        ax = self.ax
        ax.clear()
        ax.set_facecolor(CARD)
        ax.grid(True, alpha=0.25)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.set_ylabel("NTC value")
        if mode == "live":
            ax.set_title(f"Live preview (last {LIVE_WINDOW_S} s)",
                         fontsize=11, loc="left")
            ax.set_xlabel("Time relative to now (s)")
            ax.set_xlim(-LIVE_WINDOW_S, 0)
        else:
            ax.set_title("Capture in progress", fontsize=11, loc="left")
            ax.set_xlabel("Time (s)")
            ax.set_xlim(0, self.duration)
        (self.line,) = ax.plot([], [], linewidth=1.6, color=ACCENT)
        self.figure.tight_layout()
        self.canvas.draw_idle()

    def on_duration_change(self, _event=None):
        if not self.recording:
            self.progress.config(value=0)
            self.countdown_var.set(f"Ready: {float(self.duration_var.get()):04.1f} s")

    def reset_stats(self):
        for var in self.stat_vars.values():
            var.set("--")

    def update_stats(self, elapsed):
        values = self.plot_values
        if not values:
            self.reset_stats()
            return
        self.stat_vars["n"].set(str(len(values)))
        self.stat_vars["rate"].set(f"{len(values) / elapsed:.1f}" if elapsed > 0 else "--")
        self.stat_vars["min"].set(f"{min(values):g}")
        self.stat_vars["max"].set(f"{max(values):g}")
        self.stat_vars["mean"].set(f"{sum(values) / len(values):.2f}")

    # --------------------------------------------------------------- ports
    def refresh_ports(self):
        ports = list(list_ports.comports())
        names = [p.device for p in ports]
        self.port_box["values"] = names
        if names and self.port_var.get() not in names:
            self.port_var.set(names[0])
        elif not names:
            self.port_var.set("")
        if not self.serial_conn:
            self.message_var.set(
                "Available ports: " + (", ".join(names) if names else "none found"))

    # ---------------------------------------------------------- connection
    def toggle_connection(self):
        if self.serial_conn and self.serial_conn.is_open:
            self.disconnect()
            return

        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning("Port required", "Select a serial port first.")
            return

        try:
            baud = int(self.baud_var.get())
            conn = serial.Serial(port, baud, timeout=0.2)
        except Exception as exc:
            messagebox.showerror("Connection error", str(exc))
            return

        self.serial_conn = conn
        self.connect_button.config(text="Disconnect", state="disabled")
        self.set_status(f"Connecting to {port}...", GRAY)
        self.message_var.set("Waiting for the board to reset...")
        # Many boards reset when the port opens; wait without freezing the UI.
        self.root.after(1500, lambda: self.finish_connect(conn, port))

    def finish_connect(self, conn, port):
        if conn is not self.serial_conn:      # cancelled meanwhile
            return
        try:
            conn.reset_input_buffer()
        except Exception:
            pass
        self.live.clear()
        self.stop_reader = threading.Event()
        threading.Thread(target=self.serial_reader,
                         args=(conn, self.stop_reader), daemon=True).start()

        self.connect_button.config(state="normal")
        self.capture_button.config(state="normal")
        self.set_status(f"Connected: {port}", GREEN)
        self.message_var.set("Waiting for NTC data...")

    def serial_reader(self, conn, stop_event):
        """Runs in a background thread; pushes (monotonic, wall, value)."""
        while not stop_event.is_set():
            try:
                raw = conn.readline()
            except (serial.SerialException, OSError):
                if not stop_event.is_set():
                    self.data_queue.put(("ERROR", None, None))
                break
            if not raw:
                continue
            line = raw.decode("utf-8", errors="ignore").strip()
            numbers = NUMBER_RE.findall(line)
            if numbers:
                self.data_queue.put((
                    time.monotonic(),
                    datetime.now().isoformat(timespec="milliseconds"),
                    float(numbers[-1]),
                ))

    def disconnect(self, force=False):
        if self.recording:
            if not force:
                messagebox.showwarning("Capture in progress",
                                       "Stop the capture before disconnecting.")
                return
            self.finish_capture()

        if self.stop_reader:
            self.stop_reader.set()
        if self.serial_conn:
            try:
                self.serial_conn.close()
            except Exception:
                pass
        self.serial_conn = None
        self.stop_reader = None

        self.connect_button.config(text="Connect", state="normal")
        self.capture_button.config(state="disabled")
        self.value_var.set("--")
        self.set_status("Disconnected", GRAY)
        self.message_var.set("Device disconnected.")

    # ------------------------------------------------------------- capture
    def start_capture(self):
        if not self.serial_conn or not self.serial_conn.is_open or self.recording:
            return

        self.duration = int(self.duration_var.get())
        self.samples = []
        self.plot_times = []
        self.plot_values = []
        self.reset_stats()
        self.progress.config(value=0)

        self.start_time = time.monotonic()
        self.recording = True
        self.set_plot_mode("capture")

        self.capture_button.config(state="disabled")
        self.stop_button.config(state="normal")
        self.duration_box.config(state="disabled")
        self.set_status("Recording", RED)
        self.message_var.set("Recording...")
        self.update_countdown()

    def stop_capture(self):
        if self.recording:
            self.finish_capture()

    def update_countdown(self):
        if not self.recording:
            return
        elapsed = time.monotonic() - self.start_time
        remaining = max(0.0, self.duration - elapsed)
        self.countdown_var.set(f"{remaining:04.1f} s remaining")
        self.progress.config(value=min(100, elapsed / self.duration * 100))

        if elapsed >= self.duration:
            self.finish_capture()
        else:
            self.root.after(100, self.update_countdown)

    def process_queue(self):
        while True:
            try:
                mono, wall, value = self.data_queue.get_nowait()
            except queue.Empty:
                break

            if mono == "ERROR":
                self.set_status("Serial error", RED)
                self.message_var.set("Connection lost. Check the USB cable and port.")
                self.disconnect(force=True)
                continue

            self.value_var.set(f"{value:g}")
            self.live.append((mono, value))
            self.plot_dirty = True

            if self.recording:
                elapsed = mono - self.start_time
                if 0 <= elapsed <= self.duration:
                    self.samples.append([wall, f"{elapsed:.4f}", value])
                    self.plot_times.append(elapsed)
                    self.plot_values.append(value)

        self.root.after(QUEUE_INTERVAL_MS, self.process_queue)

    def redraw_plot(self):
        if self.plot_dirty:
            self.plot_dirty = False
            if self.recording:
                self.line.set_data(self.plot_times, self.plot_values)
                self.ax.set_xlim(0, self.duration)
                self.update_stats(time.monotonic() - self.start_time)
            elif self.live:
                now = self.live[-1][0]
                pts = [(t - now, v) for t, v in self.live if now - t <= LIVE_WINDOW_S]
                self.line.set_data([p[0] for p in pts], [p[1] for p in pts])
                self.ax.set_xlim(-LIVE_WINDOW_S, 0)
            self.ax.relim(visible_only=False)
            self.ax.autoscale_view(scalex=False)
            self.canvas.draw_idle()
        self.root.after(PLOT_INTERVAL_MS, self.redraw_plot)

    def finish_capture(self):
        if not self.recording:
            return
        self.recording = False
        elapsed = time.monotonic() - self.start_time
        self.progress.config(value=min(100, elapsed / self.duration * 100))
        self.countdown_var.set("Capture complete" if elapsed >= self.duration
                               else "Capture stopped")
        self.stop_button.config(state="disabled")
        self.duration_box.config(state="readonly")
        connected = bool(self.serial_conn and self.serial_conn.is_open)
        self.capture_button.config(state="normal" if connected else "disabled")
        if connected:
            self.set_status(f"Connected: {self.port_var.get()}", GREEN)

        if not self.samples:
            self.message_var.set("No data received. Check the ESP32 serial output.")
            messagebox.showwarning(
                "No data", "No NTC samples were received during this capture.")
            return
        self.save_samples()

    def save_samples(self):
        count = len(self.samples)
        default = "NTC_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".csv"
        path = filedialog.asksaveasfilename(
            title="Save NTC data",
            defaultextension=".csv",
            initialfile=default,
            filetypes=[("CSV files", "*.csv")],
        )
        if not path:
            self.message_var.set(f"{count} samples captured; file not saved.")
            return

        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as file:
                writer = csv.writer(file)
                writer.writerow(["pc_timestamp", "elapsed_seconds", "ntc_value"])
                writer.writerows(self.samples)
        except OSError as exc:
            messagebox.showerror("Save error", str(exc))
            return

        self.message_var.set(f"Saved {count} samples: {Path(path).name}")
        messagebox.showinfo(
            "Saved", f"CSV file saved successfully.\n\nSamples: {count}\n{path}")

    # ---------------------------------------------------------------- exit
    def close_app(self):
        if self.recording and not messagebox.askyesno(
                "Exit", "Capture is still running. Stop and exit?"):
            return
        self.recording = False
        if self.stop_reader:
            self.stop_reader.set()
        try:
            if self.serial_conn and self.serial_conn.is_open:
                self.serial_conn.close()
        except Exception:
            pass
        self.root.destroy()


if __name__ == "__main__":
    window = tk.Tk()
    app = NTCDataLogger(window)
    window.mainloop()
