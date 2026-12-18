"""NCLL Canada Tracker desktop entry point."""

import argparse
import csv
import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from ncll_tracker.comparison import CHANGE_CLASSES
from ncll_tracker.consolidation import MASTER_NAME
from ncll_tracker.run import OperationCancelled, atomic_json
from ncll_tracker.workflow import VERSION, application_directory, initialize, refresh, validated_grid, workspace_state


TITLE = "NCLL Canada Tracker"
METRICS = ("Records", "Licensee names", "Accounts", "Granted", "In progress", "Last successful extraction",
           "Latest snapshot", "Validation")


def local_time(value):
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S UTC%z")


def clock_text(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes:02}:{seconds:02}"


def progress_model(previous, event):
    result = previous | {key: event[key] for key in ("run_id", "completed", "planned", "rows", "retries") if key in event}
    if event.get("search_id"):
        result["search_id"] = event["search_id"]
    if event["event"] == "stage":
        result["stage"] = event["stage"]
    elif event["event"] == "http_request":
        if event["stage"] != "search":
            result["stage"] = "CSV reconciliation"
        else:
            result["stage"] = "Nationwide search" if event.get("search_id") == "3900-nationwide" else "Geographic extraction"
    return result


def tree_widget(parent, columns, widths):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
    for column, width in zip(columns, widths):
        tree.heading(column, text=column)
        tree.column(column, width=width, minwidth=65)
    tree.grid(sticky="nsew")
    scrollbar = ttk.Scrollbar(frame, command=tree.yview)
    scrollbar.grid(row=0, column=1, sticky="ns")
    tree.configure(yscrollcommand=scrollbar.set)
    horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    horizontal.grid(row=1, column=0, sticky="ew")
    tree.configure(xscrollcommand=horizontal.set)
    return tree


class Tracker:
    def __init__(self, window, root, *, init=initialize, workflow=refresh, diagnostics=None):
        self.window, self.root = window, root
        self.init, self.workflow, self.diagnostics = init, workflow, diagnostics
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.exiting = False
        self.active = False
        self.state = {"history": [], "latest": None, "resumable": [], "duration": None, "new_ready": False}
        self.progress = {}
        self.changes = []
        self.started = time.monotonic()
        self.metrics = {key: tk.StringVar(value="—") for key in METRICS}
        self.stage = tk.StringVar(value="Initializing")
        self.progress_text = tk.StringVar()
        self.change_text = tk.StringVar()
        self.change_filter = tk.StringVar(value="All classifications")
        self.license_filter = tk.StringVar()
        self.buttons = {}
        self._build()
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.report_callback_exception = self.report_callback_error
        self.log("Application initialized.")
        self.run_worker(None, startup=True)
        window.after(100, self.drain)

    def report_callback_error(self, error_type, error, traceback):
        logging.error("Desktop control failed", exc_info=(error_type, error, traceback))
        messagebox.showerror(TITLE, f"The desktop operation could not finish. {error}", parent=self.window)

    def _build(self):
        window = self.window
        window.title(TITLE)
        icon = Path(__file__).resolve().parents[1] / "assets" / "tracker.ico"
        if os.name == "nt" and icon.is_file():
            window.iconbitmap(default=str(icon))
        window.geometry("1040x750")
        window.minsize(800, 620)
        window.configure(bg="#eef2f7")
        style = ttk.Style(window)
        style.theme_use("clam")
        style.configure("TFrame", background="#eef2f7")
        style.configure("TLabel", background="#eef2f7", foreground="#142944", font=("Segoe UI", 10))
        style.configure("Value.TLabel", font=("Segoe UI Semibold", 11))
        style.configure("Card.TLabel", background="white", foreground="#38516b")
        style.configure("CardValue.TLabel", background="white", foreground="#142944", font=("Segoe UI Semibold", 11))
        style.configure("TLabelframe", background="white", bordercolor="#c6d3e1", relief="solid")
        style.configure("TLabelframe.Label", background="#eef2f7", foreground="#142944", font=("Segoe UI Semibold", 10))
        style.configure("Accent.TButton", background="#18588b", foreground="white", padding=(10, 6))
        style.map("Accent.TButton", background=[("disabled", "#879aab"), ("active", "#226da5")])
        style.configure("TButton", padding=(7, 5), background="#f7faff", bordercolor="#b8cadc", foreground="#193551")
        style.map("TButton", background=[("active", "#e1edf9")])
        style.configure("TNotebook", background="#eef2f7", bordercolor="#c6d3e1")
        style.configure("TNotebook.Tab", background="#dfe8f1", padding=(11, 6))
        style.map("TNotebook.Tab", background=[("selected", "white")])
        style.configure("Treeview", rowheight=25, fieldbackground="white", background="white", foreground="#142944")
        style.configure("Horizontal.TProgressbar", troughcolor="#dbe5ef", background="#18588b", bordercolor="#c6d3e1")
        header = tk.Frame(window, bg="#142944", padx=20, pady=13)
        header.pack(fill="x")
        tk.Label(header, text=TITLE, bg="#142944", fg="white", font=("Segoe UI Semibold", 21)).pack(anchor="w")
        tk.Label(header, text=f"3900–3980 MHz   |   Star Solutions   |   v{VERSION}", bg="#142944",
                 fg="#bdd6eb", font=("Segoe UI", 10)).pack(anchor="w")
        body = ttk.Frame(window, padding=(16, 10))
        body.pack(fill="both", expand=True)
        overview = ttk.LabelFrame(body, text="Current dataset", padding=(10, 8))
        overview.pack(fill="x")
        for i, key in enumerate(METRICS):
            column, row = i % 4, (i // 4) * 2
            overview.columnconfigure(column, weight=1)
            ttk.Label(overview, text=key, style="Card.TLabel").grid(row=row, column=column, sticky="w", padx=6)
            ttk.Label(overview, textvariable=self.metrics[key], style="CardValue.TLabel", wraplength=250).grid(
                row=row + 1, column=column, sticky="w", padx=6, pady=(1, 5))
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=8)
        for i, (name, command) in enumerate((("Start New Extraction", self.start), ("Resume Extraction", self.resume),
                                            ("Cancel Extraction", self.request_cancel), ("Open Master CSV", self.open_master),
                                            ("View Changes", lambda: self.tabs.select(self.changes_tab)),
                                            ("Open Data Folder", lambda: self.open_path(self.root / "data")),
                                            ("View History", lambda: self.tabs.select(self.history_tab)))):
            button = ttk.Button(actions, text=name, command=command, style="Accent.TButton" if i == 0 else "TButton")
            button.grid(row=i // 4, column=i % 4, sticky="ew", padx=(0, 5), pady=2)
            actions.columnconfigure(i % 4, weight=1)
            self.buttons[name] = button
        ttk.Label(body, textvariable=self.stage, style="Value.TLabel").pack(anchor="w")
        self.bar = ttk.Progressbar(body, maximum=100)
        self.bar.pack(fill="x", pady=(3, 2))
        ttk.Label(body, textvariable=self.progress_text, wraplength=900).pack(anchor="w", pady=(0, 6))
        self.tabs = ttk.Notebook(body)
        self.tabs.pack(fill="both", expand=True)
        activity = ttk.Frame(self.tabs, padding=8)
        self.changes_tab = ttk.Frame(self.tabs, padding=8)
        self.history_tab = ttk.Frame(self.tabs, padding=8)
        for panel, name in ((activity, "Activity"), (self.changes_tab, "Changes"), (self.history_tab, "Snapshot history")):
            self.tabs.add(panel, text=name)
        self.log_button = ttk.Button(activity, text="Open detailed execution log", command=self.open_log)
        self.log_button.pack(anchor="w", pady=(0, 5))
        log_frame = ttk.Frame(activity)
        log_frame.pack(fill="both", expand=True)
        self.activity = tk.Text(log_frame, state="disabled", wrap="word", background="white", foreground="#142944",
                                relief="flat", font=("Consolas", 10), height=6)
        scroll = ttk.Scrollbar(log_frame, command=self.activity.yview)
        self.activity.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.activity.pack(side="left", fill="both", expand=True)
        ttk.Label(self.changes_tab, textvariable=self.change_text, wraplength=940).pack(anchor="w")
        filters = ttk.Frame(self.changes_tab)
        filters.pack(fill="x", pady=5)
        ttk.Label(filters, text="Classification").pack(side="left")
        ttk.Combobox(filters, textvariable=self.change_filter, values=("All classifications", *CHANGE_CLASSES),
                     state="readonly", width=24).pack(side="left", padx=4)
        ttk.Label(filters, text="Licensee name").pack(side="left", padx=(8, 4))
        ttk.Entry(filters, textvariable=self.license_filter, width=24).pack(side="left")
        self.full_changes = ttk.Button(filters, text="Open full change CSV", command=lambda: self.open_latest("changes.csv"))
        self.full_changes.pack(side="right")
        self.change_tree = tree_widget(self.changes_tab, ("Licensee name", "Authorization", "Classification", "Status", "Fields"),
                                       (230, 115, 180, 95, 230))
        self.change_filter.trace_add("write", self.filter_changes)
        self.license_filter.trace_add("write", self.filter_changes)
        history_actions = ttk.Frame(self.history_tab)
        history_actions.pack(fill="x", pady=(0, 5))
        self.history_csv = ttk.Button(history_actions, text="Open archived CSV", command=lambda: self.open_history(MASTER_NAME))
        self.history_report = ttk.Button(history_actions, text="Open change report", command=lambda: self.open_history("change_summary.md"))
        for button in (self.history_csv, self.history_report):
            button.pack(side="left", padx=(0, 5))
        self.history_tree = tree_widget(self.history_tab, ("Extraction time", "Snapshot identifier", "Records", "Licensee names",
                                                           "Comparison", "Validation"), (200, 240, 75, 105, 100, 90))
        self.history_tree.bind("<<TreeviewSelect>>", lambda _: self.update_actions())
        self.update_actions()

    def log(self, message, timestamp=None):
        timestamp = local_time(timestamp) if timestamp else datetime.now().strftime("%H:%M:%S")
        self.activity.configure(state="normal")
        self.activity.insert("end", f"[{timestamp}]  {message}\n")
        self.activity.see("end")
        self.activity.configure(state="disabled")

    def update_actions(self):
        enabled = {"Start New Extraction": not self.busy and self.state["new_ready"],
                   "Resume Extraction": not self.busy and bool(self.state["resumable"]),
                   "Cancel Extraction": self.active and not self.cancel.is_set() and self.progress.get("stage") != "Publishing results",
                   "Open Master CSV": self.state["latest"] is not None, "View Changes": self.state["latest"] is not None,
                   "Open Data Folder": (self.root / "data").is_dir(), "View History": bool(self.state["history"])}
        for name, button in self.buttons.items():
            button.configure(state="normal" if enabled[name] else "disabled")
        self.log_button.configure(state="normal" if self.progress.get("run_id") or self.state["latest"] else "disabled")
        self.full_changes.configure(state="normal" if self.state["latest"] else "disabled")
        selection = bool(self.history_tree.selection())
        for button in (self.history_csv, self.history_report):
            button.configure(state="normal" if selection else "disabled")

    def start(self):
        if self.busy:
            return
        duration = self.state["duration"]
        estimate = f"Recent runs took about {round(duration / 60)} minutes." if duration else "A nationwide run can take more than 20 minutes."
        if messagebox.askyesno(TITLE, f"Start a live nationwide extraction?\n\n{estimate}", parent=self.window):
            self.run_worker(None)

    def resume(self):
        if self.busy or not self.state["resumable"]:
            return
        dialog = tk.Toplevel(self.window)
        dialog.title("Resume Extraction")
        dialog.geometry("720x330")
        dialog.transient(self.window)
        dialog.grab_set()
        tree = tree_widget(dialog, ("Original extraction", "Run ID", "Status", "Searches"), (195, 240, 100, 90))
        for run in self.state["resumable"]:
            tree.insert("", "end", iid=run["run_id"], values=(local_time(run["timestamp"]), run["run_id"], run["status"],
                                                               f"{run['completed']} / {run['planned']}"))

        def select():
            if tree.selection():
                selected = tree.selection()[0]
                dialog.destroy()
                self.run_worker(selected)

        ttk.Button(dialog, text="Resume selected run", command=select).pack(pady=7)
        tree.selection_set(tree.get_children()[0])

    def request_cancel(self):
        self.cancel.set()
        self.log("Cancellation requested. Waiting for the current operation and checkpoint.")
        self.update_actions()

    def close(self):
        if self.active:
            if not self.exiting and messagebox.askyesno(TITLE, "Cancel the extraction and exit after its checkpoint?",
                                                        parent=self.window, default="no"):
                self.exiting = True
                self.request_cancel()
        elif self.busy:
            self.exiting = True
        else:
            self.window.destroy()

    def run_worker(self, run_id, startup=False):
        if self.busy:
            return
        self.busy, self.active = True, not startup
        self.cancel.clear()
        self.progress = {"stage": "Initializing"}
        self.started = time.monotonic()
        self.update_actions()

        def worker():
            state = None
            try:
                if startup:
                    state = self.init(self.root)
                else:
                    self.workflow(self.root, run_id=run_id, cancel=self.cancel, emit=self.events.put)
            except OperationCancelled as error:
                self.events.put({"event": "notice", "message": str(error)})
            except Exception as error:
                logging.exception("Desktop operation failed")
                self.events.put({"event": "failure", "message": str(error)})
            finally:
                if state is None and not startup:
                    try:
                        state = workspace_state(self.root / "data")
                    except Exception as error:
                        logging.exception("Could not reload workspace")
                        self.events.put({"event": "failure", "message": str(error)})
                self.events.put({"event": "worker_finished", "state": state, "startup": startup})

        threading.Thread(target=worker, name="ncll-worker", daemon=False).start()

    def drain(self):
        for _ in range(100):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self.handle_event(event)
            if self.exiting and not self.busy:
                self.window.destroy()
                return
        self.refresh_progress()
        self.window.after(100, self.drain)

    def handle_event(self, event):
        kind = event["event"]
        old_plan = self.progress.get("planned")
        self.progress = progress_model(self.progress, event)
        if self.progress.get("planned") != old_plan:
            self.progress.update(estimate_started=time.monotonic(), estimate_done=self.progress["completed"])
        message = event.get("message")
        if kind == "search_completed":
            message = f"{event['search_id']} — {event['status']}, {event.get('ncll_rows') or 0} NCLL rows."
        elif kind == "attempt_failed":
            message = f"{event['search_id']} — {event['status']}. {event['error']}"
        elif kind == "retry_scheduled":
            message = f"Retry requested in {event['delay_seconds']:.1f} seconds."
        elif kind == "overflow_split":
            message = f"Search overflow. Added {len(event['children'])} searches to the plan."
        if message:
            self.log(message, event.get("timestamp"))
        if kind == "failure":
            self.progress["stage"] = "Failed"
            if not self.exiting and not self.diagnostics:
                messagebox.showerror(TITLE, message, parent=self.window)
        if kind == "worker_finished":
            self.busy = self.active = False
            if event["state"]:
                self.show_state(event["state"])
                if event["startup"]:
                    self.progress["stage"] = "Ready"
            if self.diagnostics:
                self.save_diagnostics()
        if kind in {"worker_finished", "stage"}:
            self.update_actions()

    def refresh_progress(self):
        settings = self.progress
        self.stage.set(settings.get("stage", "Ready"))
        done, planned = settings.get("completed", 0), settings.get("planned", 0)
        self.bar["value"] = 100 * done / planned if planned else 0
        if planned:
            now = time.monotonic()
            elapsed = now - self.started
            since_plan = now - settings.get("estimate_started", now)
            completed_since_plan = done - settings.get("estimate_done", done)
            estimate = "ETA unavailable"
            if self.active and 0 < done < planned and since_plan >= 60 and completed_since_plan >= 10:
                estimate = f"roughly {max(1, round(since_plan * (planned - done) / completed_since_plan / 60))} min remaining at the recent pace"
            self.progress_text.set(f"{settings.get('search_id', '—')}   |   {done}/{planned} searches ({self.bar['value']:.0f}% of current plan)"
                                   f"   |   {settings.get('rows', 0):,} rows   |   {settings.get('retries', 0)} retries"
                                   f"   |   {clock_text(elapsed if self.busy else settings.get('final_elapsed', elapsed))} elapsed"
                                   f"   |   {estimate}")
            if not self.busy:
                settings.setdefault("final_elapsed", elapsed)

    def show_state(self, state):
        self.state = state
        for warning in state["warnings"]:
            self.log(warning)
        latest = state["latest"]
        self.changes = []
        for variable in self.metrics.values():
            variable.set("—")
        self.metrics["Validation"].set("No validated master")
        if latest:
            summary = latest.summary
            current = summary["current_snapshot"]
            statuses = current["authorization_status_counts"]
            values = (current["records"], current["unique_licensee_names"], current["unique_accounts"], statuses.get("Granted", 0),
                      statuses.get("In progress", 0), local_time(latest.metadata["extraction_completion"]), latest.snapshot.run_id, "Validated")
            for key, value in zip(METRICS, values):
                self.metrics[key].set(str(value))
            previous = summary["previous_snapshot"]
            if previous:
                self.change_text.set(f"{summary.get('previous_extraction', previous['month'])} to {latest.metadata['extraction_start']}   |   "
                                     f"{summary['previous_record_count']} → {summary['current_record_count']} records ({summary['net_record_count_change']:+})\n"
                                     f"{len(summary['newly_observed_licensee_names'])} new names · {len(summary['newly_observed_accounts'])} new accounts · "
                                     f"{len(summary['new_authorizations'])} new authorizations · {len(summary['modified_authorizations'])} modified · "
                                     f"{summary['change_counts']['STATUS_CHANGED']} status changes · {summary['records_no_longer_listed']} no longer listed · "
                                     f"{summary['ambiguous_matches']} ambiguous")
            else:
                self.change_text.set(f"Baseline · {current['records']:,} records · Earlier snapshot unavailable.")
            with (latest.path / "changes.csv").open(encoding="utf-8-sig", newline="") as source:
                self.changes = list(csv.DictReader(source))
        else:
            self.change_text.set("A validated published snapshot is required to view changes.")
        self.filter_changes()
        self.history_tree.delete(*self.history_tree.get_children())
        for item in reversed(state["history"]):
            current = item.summary["current_snapshot"]
            self.history_tree.insert("", "end", iid=item.snapshot.run_id,
                                     values=(local_time(item.metadata["extraction_start"]), item.snapshot.run_id,
                                             current["records"], current["unique_licensee_names"], item.summary["mode"], "Validated"))

    def filter_changes(self, *_):
        self.change_tree.delete(*self.change_tree.get_children())
        kind = self.change_filter.get()
        name = self.license_filter.get().casefold()
        for row in self.changes:
            if (kind == "All classifications" or kind in row["Change types"].split(", ")) and name in row["Licensee name"].casefold():
                self.change_tree.insert("", "end", values=(row["Licensee name"], row["Authorization number"], row["Change types"],
                                                            row["Authorization status"], ", ".join(json.loads(row["Changed fields"]))))

    def open_path(self, path):
        try:
            os.startfile(path)
        except OSError as error:
            if path.suffix == ".md" and path.is_file():
                report = tk.Toplevel(self.window)
                report.title(path.name)
                report.geometry("800x530")
                scroll = ttk.Scrollbar(report)
                scroll.pack(side="right", fill="y")
                text = tk.Text(report, wrap="word", padx=12, pady=10, yscrollcommand=scroll.set)
                scroll.configure(command=text.yview)
                text.insert("1.0", path.read_text(encoding="utf-8"))
                text.configure(state="disabled")
                text.pack(fill="both", expand=True)
                return
            messagebox.showerror(TITLE, f"Windows could not open {path.name}.\n{error}", parent=self.window)

    def open_master(self):
        if self.state["latest"]:
            self.open_path(self.root / "data" / "master" / MASTER_NAME)

    def open_latest(self, name):
        if self.state["latest"]:
            self.open_path(self.state["latest"].path / name)

    def open_history(self, name):
        if self.history_tree.selection():
            selected = self.history_tree.selection()[0]
            item = next(item for item in self.state["history"] if item.snapshot.run_id == selected)
            self.open_path(item.path / name)

    def open_log(self):
        identifier = self.progress.get("run_id") or (self.state["latest"].snapshot.run_id if self.state["latest"] else None)
        if identifier:
            self.open_path(self.root / "data" / "runs" / identifier / "extraction.log")

    def save_diagnostics(self):
        import ssl
        import certifi
        from pyproj import CRS
        from shapely import from_wkt

        ssl.create_default_context(cafile=certifi.where())
        grid_verified = bool(validated_grid(self.root))
        atomic_json(self.diagnostics, {"root": str(self.root), "frozen": bool(getattr(os.sys, "frozen", False)),
                                      "tk": self.window.tk.call("info", "patchlevel"), "proj": CRS.from_epsg(4326).name,
                                      "geos": from_wkt("POINT (1 2)").x, "https_ca": Path(certifi.where()).is_file(),
                                      "grid_verified": grid_verified, "stage": self.progress.get("stage"), "version": VERSION,
                                      "metrics": {key: value.get() for key, value in self.metrics.items()}})


def main():
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--diagnostics", type=Path, help="Write offline runtime diagnostics after initialization.")
    args = parser.parse_args()
    root = application_directory()
    try:
        (root / "data").mkdir(exist_ok=True)
        logging.basicConfig(filename=root / "data" / "application.log", encoding="utf-8", level=logging.INFO)
    except OSError:
        # The startup worker will surface an actionable storage error in the window.
        pass
    window = tk.Tk()
    Tracker(window, root, diagnostics=args.diagnostics)
    window.mainloop()
