#!/usr/bin/env python3
"""Inkly Desktop: a windowed companion for Gaussian file handoffs."""

import argparse
import ctypes
import gc
import json
import os
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk
import webbrowser

# Source launches and the packaged app use the same stdlib-only diagnostic code.
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tensor_desktop_jobs as jobs
import tensor_desktop_notify as notify
import tensor_desktop_preferences as preferences
import tensor_desktop_script as job_script
import tensor_desktop_setup as hpc_setup
import tensor_desktop_status as status
import tensor_desktop_updates as updates
import tensor_picker as picker
from tensor_desktop_backend import DesktopController, resource_text


# pip's upgrade advice and already-installed packages are noise for researchers;
# setup's own log on the HPC keeps every line.
PIP_NOTICES = (
    "WARNING: You are using pip version",
    "You should consider upgrading via",
    "Requirement already satisfied:",
)

SHARED_LOGGING_NOTICE = (
    "In a new install, Inkly's default configuration shares your Inkly chats "
    "with your lab's Unix group in a folder on scratch, to help improve Inkly. "
    "Chats may contain personal details, cluster information and unpublished "
    "work, so never enter passwords, credentials, tokens or private keys. You "
    "can change this later in ~/.inkly/config.toml. An existing config.toml is "
    "kept as it is, and this choice does not change it."
)


def setup_summary(host, mode, release):
    """Exactly what Set up, Update or Repair does on the HPC."""
    return (
        f"Inkly Desktop will sign in to {host} once and install Inkly "
        f"{release['version']} (commit {release['commit'][:12]}) from "
        + hpc_setup.REPOSITORY.removeprefix("https://").removesuffix(".git")
        + ", the same as a manual install:\n\n"
        "  •  Download that commit into ~/.inkly/src/hpc-ink-setup and run its setup.sh.\n"
        "  •  Create or reuse ~/.inkly: the Python environment (venv), Inkly itself "
        "(lib), the ink launcher (bin), and your settings and history.\n"
        "  •  Install Python packages from PyPI, and the Gaussian docs scraper in "
        "~/.inkly/src/gaussian-docs-scraper.\n"
        "  •  Add ~/.inkly/bin to PATH in ~/.bashrc if it is not there, so ink "
        "works in an HPC terminal after a new login.\n\n"
        + (
            "Repair runs setup.sh again even if Inkly is already up to date.\n\n"
            if mode == "repair"
            else "If Inkly is already up to date, nothing is changed.\n\n"
        )
        + "No Slurm commands are run and nothing is deleted. It never downgrades "
        "and never overwrites your own changes. It usually takes under a minute; "
        "if it stops, running it again is safe."
    )


def memory_text(mib):
    """Slurm MiB as the GB figure the CPUs and memory window shows."""
    return f"{round(mib / 1024, 2):g}"


def parse_resource_entries(cpus_text, memory_text_value, prefill):
    """New CPUs and total Slurm memory (MiB) from the CPUs and memory window.

    An empty box, or one still showing the value it was opened with, keeps the
    current value. Memory is typed in GB (1 GB = 1024 MiB).
    """
    cpus_text, memory_value = cpus_text.strip(), memory_text_value.strip()
    if memory_value.lower().endswith("gb"):
        memory_value = memory_value[:-2].strip()
    cpus = memory = None
    if cpus_text and cpus_text != prefill.get("cpus"):
        if not re.fullmatch(r"[0-9]+", cpus_text):
            raise ValueError("CPUs must be a whole number, for example 8.")
        cpus = int(cpus_text)
    if memory_value and memory_value != prefill.get("memory"):
        try:
            gb = Decimal(memory_value)
        except InvalidOperation:
            raise ValueError(
                "Memory must be a number of GB, for example 16 or 7.5."
            ) from None
        if not gb.is_finite() or gb <= 0:
            raise ValueError("Memory must be a number of GB, for example 16 or 7.5.")
        memory = int((gb * 1024).to_integral_value(rounding=ROUND_HALF_UP))
    if cpus is None and memory is None:
        raise ValueError("Change the CPUs, the memory or both first.")
    return picker.resource_changes({"cpus": cpus, "memory_mib": memory})


def bundled_askpass():
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1] / "build"))
    path = root / "InklySshAskpass.exe"
    return path if path.is_file() else None


# How often the Tk thread runs Python's cyclic garbage collector (see DesktopApp).
GC_INTERVAL_SECONDS = 10
# Stop watching waits this long for the watch to end before disconnecting.
STOP_GRACE_MS = 20000


class DesktopApp:
    def __init__(
        self,
        root,
        controller_factory=DesktopController,
        settings_path=None,
        check_updates=None,
    ):
        # Tk objects may only be freed on the thread that created them. Python's
        # cyclic garbage collector runs on whichever thread triggers it, and here
        # the worker and diagnostics threads allocate constantly; Tcl aborts the
        # whole process if one of them frees a Tk object. So automatic
        # collection stays off while the window exists, and drain() collects
        # on the Tk thread instead. Reference counting still frees most memory
        # immediately.
        gc.disable()
        self.next_collection = time.monotonic() + GC_INTERVAL_SECONDS
        self.root = root
        self.root.title("Inkly Desktop")
        self.root.geometry("1120x760")
        self.root.minsize(940, 640)
        self.path = settings_path or picker.config_path()
        self.settings = {
            "host": "",
            "ink_path": "~/.inkly/bin/ink",
            "auth": "keyboard-interactive",
            "hours": 1,
        }
        self.load_error = None
        if self.path.exists():
            try:
                self.settings.update(
                    picker.validate_settings(
                        json.loads(self.path.read_text(encoding="utf-8"))
                    )
                )
            except (OSError, ValueError, TypeError, KeyError) as error:
                self.load_error = str(error)
        self.files = []
        self.rows = {}
        self.review = None
        self.recovery_request = None
        self.action = None
        # PREPARED rows displayed before an interrupted submission may be stale.
        self.unconfirmed = set()
        self.busy = False
        self.closed = False
        # Each started action gets a number, so a delayed disconnect after Stop
        # watching can never hit an action started later.
        self.run_id = 0
        self.stop_deadline = None
        # Load my jobs runs in steps (find, copy, preview); the next step starts
        # once the current action is done, or at once while watching.
        self.after_done = None
        # Load my jobs, between its steps: the connection and whether any
        # job was added to the list (then it ends with one preview).
        self.load_context = {"settings": None, "added": False}
        self.jobs_index = jobs.Index()
        # Watched jobs that returned or ended without a result since the last
        # notification; one notification covers each batch of events.
        self.notifier = notify.Notifier(self.root)
        self.finished = {"returned": [], "failed": []}
        self.history_window = None
        self.history_listing = None
        self.script_window = None
        # Learned when a save reaches an HPC copy without revise_script.
        self.script_unsupported = False
        # Inkly on the HPC: what Test connection last found, and the offers
        # (set up, switch the launcher, first sign-in) shown once idle.
        self.hpc_state = None
        self.setup_window = None
        self.setup_offer = None
        self.setup_done = None
        self.host_untrusted = False
        self.events = queue.Queue()
        self.commands = queue.Queue()
        # Packaged apps check for new releases. Source runs and the packaged
        # smoke test stay offline unless a test explicitly enables the check.
        self.release_checks_allowed = (
            getattr(sys, "frozen", False) if check_updates is None else check_updates
        )
        self.check_releases = tk.BooleanVar(
            value=preferences.load(self.path.parent, updates.PREFERENCE)
        )
        self.release_worker = None
        self.release_url = None
        self.controller = controller_factory(
            lambda kind, data: self.events.put((kind, data)), askpass=bundled_askpass()
        )
        self.worker = threading.Thread(target=self.work, daemon=True)
        self.worker.start()
        self.build()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.timer = self.root.after(80, self.drain)
        if self.load_error:
            self.log("Saved connection needs attention: " + self.load_error)
        self.start_release_check()

    def build(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f3f6fa")
        style.configure(
            "TLabel", background="#f3f6fa", foreground="#25334a", font=("Segoe UI", 10)
        )
        style.configure("TButton", font=("Segoe UI", 10), padding=(12, 8))
        # Framed sections and checkboxes match the window instead of the theme grey.
        style.configure("TLabelframe", background="#f3f6fa", bordercolor="#c9d3dd")
        style.configure(
            "TLabelframe.Label",
            background="#f3f6fa",
            foreground="#25334a",
            font=("Segoe UI", 10, "bold"),
        )
        style.configure(
            "TCheckbutton",
            background="#f3f6fa",
            foreground="#25334a",
            font=("Segoe UI", 10),
        )
        style.map("TCheckbutton", background=[("active", "#f3f6fa")])
        style.configure("Accent.TButton", background="#147c8a", foreground="white")
        style.map(
            "Accent.TButton",
            background=[("active", "#126b78"), ("disabled", "#d1dbe0")],
            foreground=[("disabled", "#6b7685")],
        )
        style.configure(
            "Treeview",
            font=("Segoe UI", 10),
            rowheight=30,
            background="white",
            fieldbackground="white",
        )
        style.configure(
            "Treeview.Heading", font=("Segoe UI", 10, "bold"), padding=(6, 8)
        )
        self.root.configure(background="#f3f6fa")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)
        # Slightly tighter padding offsets most of the added contact line height.
        banner = tk.Frame(self.root, background="#142b45", padx=24, pady=14)
        banner.grid(row=0, column=0, sticky="ew")
        self.banner = banner
        tk.Label(
            banner,
            text="Inkly Desktop",
            background="#142b45",
            foreground="white",
            font=("Segoe UI", 24, "bold"),
        ).pack(anchor="w")
        self.subtitle = tk.Label(
            banner,
            text="Gaussian and ORCA calculations on your HPC cluster",
            background="#142b45",
            foreground="#bed6e8",
            font=("Segoe UI", 11),
        )
        self.subtitle.pack(anchor="w", pady=(4, 0))
        # The full address stays readable even when no email app is configured.
        self.contact = tk.Label(
            banner,
            text=status.SUPPORT_TEXT,
            background="#142b45",
            foreground="#dcefff",
            font=("Segoe UI", 10, "underline"),
            cursor="hand2",
            takefocus=1,
            highlightthickness=1,
            highlightbackground="#142b45",
            highlightcolor="white",
        )
        self.contact.pack(anchor="w", pady=(2, 0))
        for sequence in ("<Button-1>", "<Return>", "<space>"):
            self.contact.bind(sequence, self.contact_support)
        self.release_notice = tk.Label(
            banner,
            background="#142b45",
            foreground="#ffdb8a",
            font=("Segoe UI", 10, "underline"),
            cursor="hand2",
            takefocus=1,
            highlightthickness=1,
            highlightbackground="#142b45",
            highlightcolor="white",
        )
        for sequence in ("<Button-1>", "<Return>", "<space>"):
            self.release_notice.bind(sequence, self.open_release)
        tools = ttk.Frame(self.root, padding=(22, 14))
        tools.grid(row=1, column=0, sticky="ew")
        tools.columnconfigure(0, weight=1)
        self.connection = ttk.Label(tools, text=self.connection_text())
        self.connection.grid(row=0, column=0, sticky="w")
        self.settings_button = ttk.Button(
            tools, text="Connection settings", command=self.configure
        )
        self.settings_button.grid(row=0, column=1, rowspan=2)
        self.test_connection_button = ttk.Button(
            tools, text="Test connection", command=self.test_connection
        )
        self.test_connection_button.grid(row=0, column=2, rowspan=2, padx=(8, 0))
        # These fill the list from the HPC instead of choosing files. The top
        # bar's text column gives way first, so its buttons stay whole at 150%.
        self.load_button = ttk.Button(
            tools, text="Load my jobs", command=self.load_my_jobs
        )
        self.load_button.grid(row=0, column=3, rowspan=2, padx=(8, 0))
        self.history_button = ttk.Button(
            tools, text="Job history", command=self.job_history
        )
        self.history_button.grid(row=0, column=4, rowspan=2, padx=(8, 0))
        ttk.Label(
            tools,
            text="1  Choose inputs     →     2  Preview resources     →     3  Submit and return results",
        ).grid(row=1, column=0, sticky="w", pady=(9, 0))

        content = ttk.Frame(self.root, padding=(22, 0, 22, 12))
        content.grid(row=2, column=0, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(2, weight=3)
        content.rowconfigure(6, weight=1)
        bar = ttk.Frame(content)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.add_button = ttk.Button(bar, text="+ Add files", command=self.add_files)
        self.add_button.pack(side="left")
        self.folder_button = ttk.Button(bar, text="Add folder", command=self.add_folder)
        self.folder_button.pack(side="left", padx=8)
        self.remove_button = ttk.Button(
            bar, text="Remove selected", command=self.remove
        )
        self.remove_button.pack(side="left")
        self.clear_button = ttk.Button(bar, text="Clear list", command=self.clear)
        self.clear_button.pack(side="left", padx=8)
        # These act on the HPC jobs of the selected rows, not on the list itself.
        self.cancel_button = ttk.Button(
            bar, text="Cancel job", command=self.cancel_jobs
        )
        self.cancel_button.pack(side="left", padx=(16, 0))
        self.rerun_button = ttk.Button(bar, text="Run again", command=self.run_again)
        self.rerun_button.pack(side="left", padx=8)
        self.resources_button = ttk.Button(
            bar, text="CPUs & memory…", command=self.change_resources
        )
        self.resources_button.pack(side="left")
        # Packed last so the file count gives way first in narrow windows.
        self.count = ttk.Label(bar, text="No files added")
        self.count.pack(side="right")
        self.hint = ttk.Label(
            content,
            text=(
                "Add .gjf, .com or .inp inputs, or Load my jobs from the HPC. Preview, "
                "Submit and Check use the whole list; Cancel job, Run again and "
                "CPUs & memory use selected rows."
            ),
            wraplength=1000,
        )
        self.hint.grid(row=1, column=0, sticky="w", pady=(0, 8))
        frame = ttk.Frame(content)
        frame.grid(row=2, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        columns = (
            "file",
            "cpus",
            "gaussian",
            "slurm",
            "hours",
            "stages",
            "state",
            "job",
        )
        self.table = ttk.Treeview(
            frame, columns=columns, show="headings", selectmode="extended"
        )
        heading_font = font.Font(family="Segoe UI", size=10, weight="bold")
        for column, title, width in zip(
            columns,
            (
                "Input file",
                "CPUs",
                "Program MB",
                "Slurm MiB",
                "Hours",
                "Stages",
                "Status",
                "Job ID",
            ),
            (250, 55, 110, 100, 55, 60, 140, 90),
        ):
            self.table.heading(column, text=title)
            self.table.column(
                column,
                width=max(width, heading_font.measure(title) + 26),
                minwidth=50,
                stretch=column in {"file", "state"},
                anchor="w" if column in {"file", "state"} else "center",
            )
        self.table.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.table.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.table.configure(
            yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set
        )
        self.table.bind("<<TreeviewSelect>>", lambda event: self.buttons())
        self.overview = ttk.Label(
            content,
            text="Preview reads exported CPU/memory settings and adds the cluster's memory headroom.",
            wraplength=1000,
        )
        self.overview.grid(row=3, column=0, sticky="w", pady=(12, 8))

        # Wrap the summary inside narrower or scaled windows instead of clipping it.
        def wrap(event):
            for label in (self.hint, self.overview):
                label.configure(wraplength=max(300, event.width - 44))

        content.bind("<Configure>", wrap, add="+")
        actions = ttk.Frame(content)
        actions.grid(row=4, column=0, sticky="ew")
        self.preview_button = ttk.Button(
            actions,
            text="Preview files",
            style="Accent.TButton",
            command=self.preview_files,
        )
        self.preview_button.pack(side="left")
        self.submit_button = ttk.Button(
            actions, text="Submit prepared jobs", command=self.submit
        )
        self.submit_button.pack(side="left", padx=8)
        self.monitor_button = ttk.Button(
            actions,
            text="Check & return results",
            command=lambda: self.start("monitor"),
        )
        self.monitor_button.pack(side="left")
        self.stop_button = ttk.Button(actions, text="Stop watching", command=self.stop)
        self.stop_button.pack(side="left", padx=8)
        self.script_button = ttk.Button(
            actions, text="View script", command=self.show_script
        )
        self.script_button.pack(side="right")
        activity_bar = ttk.Frame(content)
        activity_bar.grid(row=5, column=0, sticky="ew", pady=(16, 5))
        ttk.Label(activity_bar, text="Activity", font=("Segoe UI", 11, "bold")).pack(
            side="left"
        )
        self.notify_jobs = tk.BooleanVar(value=notify.load_preference(self.path.parent))
        self.notify_button = ttk.Checkbutton(
            activity_bar,
            text="Notify me when watched jobs finish",
            variable=self.notify_jobs,
            command=self.save_notify_choice,
        )
        self.notify_button.pack(side="left", padx=(16, 0))
        self.results_button = ttk.Button(
            activity_bar, text="Open results folder", command=self.open_results
        )
        self.results_button.pack(side="right")
        self.details_button = ttk.Button(
            activity_bar, text="Job details", command=self.job_details
        )
        self.details_button.pack(side="right", padx=8)
        self.cluster_button = ttk.Button(
            activity_bar, text="Cluster", command=self.cluster
        )
        self.cluster_button.pack(side="right")
        self.activity = tk.Text(
            content,
            height=6,
            wrap="word",
            state="disabled",
            font=("Consolas", 10),
            background="white",
            foreground="#34445a",
            relief="flat",
            padx=10,
            pady=8,
        )
        self.activity.grid(row=6, column=0, sticky="nsew")
        footer = ttk.Frame(self.root, padding=(22, 8, 22, 12))
        footer.grid(row=3, column=0, sticky="ew")
        self.status = ttk.Label(
            footer, text="Ready. Add inputs to begin; preview does not submit jobs."
        )
        self.status.pack(side="left")
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=140)
        self.progress.pack(side="right")
        self.buttons()

    def test_connection(self):
        if not self.busy and self.settings_ready():
            self.start("test_connection", dict(self.settings))

    def connection_text(self):
        return f"HPC: {self.settings['host'] or 'Set up your connection'}   •   New jobs: up to {self.settings['hours']} hour(s) each"

    def work(self):
        while True:
            action, args = self.commands.get()
            self.controller.execute(action, *args)
            if action == "close":
                return

    def start(self, action, *args):
        if self.busy:
            return
        self.busy = True
        self.action = action
        self.run_id += 1
        self.controller.cancelled.clear()
        self.controller.paused.clear()
        self.status.configure(
            text={
                "test_connection": "Testing the configured connection...",
                "preview": "Preparing preview…",
                "submit": "Submitting approved jobs and watching results…",
                "monitor": "Checking recorded jobs…",
                "job_details": "Reading job details…",
                "cluster_info": "Reading what Inkly knows about the cluster…",
                "cancel_jobs": "Cancelling the selected pending jobs…",
                "rerun": "Preparing the selected files again (nothing is submitted)…",
                "change_resources": "Preparing the selected files again with new CPUs "
                "and memory (nothing is submitted)…",
                "revise_script": "Saving the job script on the HPC (nothing is submitted)…",
                "check_submissions": "Checking unconfirmed submissions on the HPC "
                "(nothing is submitted)…",
                "load_jobs": "Finding your recent jobs on the HPC…",
                "restore_jobs": "Copying jobs that are not on this computer…",
                "search_jobs": "Looking for your input files in the chosen folder…",
                "history": "Reading your job history…",
                "setup_hpc": "Setting up Inkly on the HPC (one sign-in; usually under a minute)…",
            }[action]
        )
        self.progress.start(12)
        self.buttons()
        self.commands.put((action, args))

    def drain(self):
        while not self.events.empty():
            kind, data = self.events.get_nowait()
            if kind == "message":
                self.log(data)
            elif kind == "release":
                self.show_release(data)
            elif kind == "job_details":
                self.show_job_details(data)
            elif kind == "cluster":
                self.show_cluster(data)
            elif kind == "jobs_found":
                self.jobs_found(data)
            elif kind == "jobs_restored":
                self.jobs_restored(data)
            elif kind == "jobs_searched":
                self.jobs_searched(data)
            elif kind == "history":
                self.show_history(data)
            elif kind == "row":
                previous = self.rows.get(data["path"])
                self.rows[data["path"]] = data
                if self.watching():
                    finished = notify.outcome(
                        previous.get("state") if previous else None, data["state"]
                    )
                    if finished == "returned":
                        self.finished["returned"].append(data["name"])
                    elif finished == "failed":
                        self.finished["failed"].append(
                            (data["name"], notify.state_name(data["state"]))
                        )
                if self.table.exists(data["path"]):
                    r = {
                        key: "—" if value is None else value
                        for key, value in data["resources"].items()
                    }
                    self.table.item(
                        data["path"],
                        values=(
                            data["name"],
                            r["cpus"],
                            r["gaussian_memory_mb"],
                            r["slurm_memory_mib"],
                            r["hours"],
                            data["stages"],
                            data["state"]
                            + (" (input edited)" if data.get("input_changed") else "")
                            + (" (script edited)" if data.get("script_edited") else ""),
                            data["job_id"],
                        ),
                    )
                # A fresh HPC status read replaces any interrupted-submit doubt.
                self.unconfirmed.discard(data["path"])
                self.refresh_overview()
            elif kind == "review":
                self.review = data
                self.refresh_overview()
            elif kind == "script_result":
                self.script_result(data)
            elif kind == "recovery_required":
                self.recovery_request = data
            elif kind == "target":
                self.log(
                    f"Using {data['host']} with {data['ink_path']}. Saved handoffs retain their original connection and settings."
                )
            elif kind == "hpc_install":
                self.hpc_state = data
                if data.get("offer"):
                    self.setup_offer = data
            elif kind == "host_untrusted":
                self.host_untrusted = True
            elif kind == "setup_progress":
                if not data["line"].startswith(PIP_NOTICES):
                    self.log("HPC setup: " + data["line"])
            elif kind == "setup_result":
                self.setup_done = data
                self.script_unsupported = False
                if self.settings["ink_path"] == data["launcher"]:
                    self.hpc_state = {
                        "state": "current",
                        "version": data["version"],
                        "desktop": data["version"],
                        "launcher": data["launcher"],
                        "offer": False,
                    }
            elif kind == "request_error":
                # Something asked for during the watch was not done; watching continues.
                if self.script_window:
                    self.script_window.finished()
                self.log(data)
                messagebox.showerror("Not done", data, parent=self.root)
            elif kind == "notice":
                # Expected outcomes (for example a job that already completed),
                # not failures; the connection stays open.
                messagebox.showinfo("Inkly Desktop", data, parent=self.root)
            elif kind == "error":
                self.after_done = None  # A failed step never starts the next one.
                self.review = None
                if self.action == "submit":
                    self.mark_unconfirmed()
                self.refresh_overview()
                self.log(data)
                self.status.configure(
                    text="Stopped. See the message below; recorded jobs are preserved."
                )
                if self.setup_offer or self.host_untrusted:
                    pass  # The offer that follows explains what happened.
                elif self.action == "setup_hpc":
                    messagebox.showerror(
                        "HPC setup stopped",
                        data + "\n\nNothing was deleted. Running setup again is safe.",
                        parent=self.root,
                    )
                else:
                    messagebox.showerror("Handoff stopped", data, parent=self.root)
            elif kind == "done":
                if data == "revise_script" and self.script_window:
                    self.script_window.finished()
                if self.stop_deadline:
                    self.root.after_cancel(self.stop_deadline)
                    self.stop_deadline = None
                self.busy = False
                self.action = None
                self.progress.stop()
                self.refresh_overview()
                if data != "close" and self.review:
                    self.status.configure(
                        text="Preview ready. Review each row before submitting."
                    )
                elif data != "close":
                    self.status.configure(
                        text="Operation finished. See Activity for results or recovery instructions."
                    )
            self.buttons()
            if not self.busy and self.after_done and not self.closed:
                step, self.after_done = self.after_done, None
                step()
        self.announce()
        if (
            self.recovery_request
            and (not self.busy or self.watching())
            and not self.closed
        ):
            request, self.recovery_request = self.recovery_request, None
            files = "\n".join(f"  • {name}" for name in request["files"])
            prompt = (
                "Inkly found saved recovery receipts, but the matching prepared "
                "bundles are missing on the HPC:\n\n"
                + files
                + "\n\nYou can re-prepare these inputs in their original "
                "locations. Inkly will archive each old receipt and create a new "
                "one. Your input files will not be moved or changed. "
                "This step only creates a preview; it does not submit a Slurm job."
                + "\n\nIMPORTANT: If you previously submitted any of these "
                "calculations, check your Slurm jobs before submitting a replacement. "
                "A missing bundle does not prove that an earlier job has stopped."
                + "\n\nRe-prepare these inputs now?"
            )
            if messagebox.askyesno(
                "Recover missing HPC handoff",
                prompt,
                parent=self.root,
                default="no",
            ):
                arguments = (request["paths"], request["settings"], request["bundles"])
                if self.watching():
                    self.controller.request("preview", *arguments)
                else:
                    self.start("preview", *arguments)
            else:
                self.log(
                    "Recovery declined. The original inputs and recovery receipts were preserved."
                )
                self.status.configure(
                    text="Recovery declined. Saved inputs and receipts are unchanged."
                )
                self.buttons()
        if not self.busy and not self.closed:
            if self.setup_done:
                result, self.setup_done = self.setup_done, None
                self.offer_launcher(result)
            elif self.host_untrusted:
                self.host_untrusted = False
                self.setup_offer = None
                self.offer_first_sign_in()
            elif self.setup_offer:
                offer, self.setup_offer = self.setup_offer, None
                self.offer_setup(offer)
        if time.monotonic() >= self.next_collection:
            gc.collect()
            self.next_collection = time.monotonic() + GC_INTERVAL_SECONDS
        if not self.closed:
            self.timer = self.root.after(80, self.drain)

    def log(self, text):
        self.activity.configure(state="normal")
        self.activity.insert("end", text + "\n")
        if int(self.activity.index("end-1c").split(".")[0]) > 300:
            self.activity.delete("1.0", "50.0")
        self.activity.see("end")
        self.activity.configure(state="disabled")

    def refresh_overview(self):
        """Summarize the latest displayed rows, or the unconsumed preview approval."""
        rows = [self.rows[str(path)] for path in self.files if str(path) in self.rows]
        text = status.overview_text(
            self.review,
            rows,
            self.unconfirmed,
            submitting=self.busy and self.action == "submit",
        )
        waiting = sum(str(path) not in self.rows for path in self.files)
        if waiting:
            note = f"{waiting} file(s) not previewed yet: choose Preview files to check them."
            text = f"{text}\n{note}" if text else note
        if text:
            self.overview.configure(text=text)

    def mark_unconfirmed(self):
        # An interrupted submit may have reached sbatch, so a PREPARED row
        # shown before it is no longer proof that nothing was submitted.
        self.unconfirmed = {
            path
            for path, row in self.rows.items()
            if status.state_name(row.get("state")) == "PREPARED"
        }

    def contact_support(self, event=None):
        opened = False
        try:
            opened = webbrowser.open(status.SUPPORT_URL)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(status.SUPPORT_EMAIL)
                copied = " The address was copied to the clipboard."
            except tk.TclError:
                copied = ""
            messagebox.showinfo(
                "Contact Inkly support",
                f"No email app opened. Write to {status.SUPPORT_EMAIL} "
                f"from any email service.{copied}",
                parent=self.root,
            )
        return "break"

    def start_release_check(self):
        """Check in the background and deliver the result on the Tk thread."""
        if (
            not self.release_checks_allowed
            or not self.check_releases.get()
            or not updates.enabled()
            or self.closed
            or (self.release_worker and self.release_worker.is_alive())
        ):
            return
        directory, events = self.path.parent, self.events

        def check():
            # No Tk objects are read or written by this worker.
            try:
                release = updates.check(directory)
            except Exception:
                release = None
            events.put(("release", release))

        self.release_worker = threading.Thread(target=check, daemon=True)
        self.release_worker.start()

    def hide_release(self):
        self.release_url = None
        self.release_notice.pack_forget()

    def show_release(self, release):
        info = updates.newer(
            updates.release_info(release.get("tag")) if release else None,
            updates.__version__,
        )
        if (
            self.closed
            or not self.check_releases.get()
            or not updates.enabled()
            or not info
        ):
            self.hide_release()
            return
        changed = self.release_url != info["url"]
        self.release_url = info["url"]
        self.release_notice.configure(
            text=f"Inkly Desktop {info['version']} is available: open the download page"
        )
        self.release_notice.pack(anchor="w", pady=(2, 0))
        if changed:
            self.log(
                f"Inkly Desktop {info['version']} is available (this Desktop is "
                f"{updates.__version__}). After downloading it, Connection settings "
                "can update Inkly on the HPC."
            )

    def open_release(self, event=None):
        if not self.release_url:
            return "break"
        try:
            opened = webbrowser.open(self.release_url)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(self.release_url)
                self.log(
                    "The release download page address was copied to the clipboard."
                )
            except tk.TclError:
                self.log(f"Open the release page: {self.release_url}")
        return "break"

    def save_release_choice(self):
        try:
            preferences.save(
                self.path.parent, updates.PREFERENCE, self.check_releases.get()
            )
        except OSError as error:
            self.log(f"Could not save the release-check choice: {error}")
        if self.check_releases.get():
            self.start_release_check()
        else:
            self.hide_release()

    def layout_report(self):
        """Geometry evidence for the packaged smoke test and scaled-font tests."""
        self.root.update_idletasks()
        left, top = self.root.winfo_rootx(), self.root.winfo_rooty()
        width, height = self.root.winfo_width(), self.root.winfo_height()

        def box(widget):
            x, y = widget.winfo_rootx() - left, widget.winfo_rooty() - top
            return x, y, x + widget.winfo_width(), y + widget.winfo_height()

        def fits(widget):
            # Children are clipped by every parent frame, not only by the window.
            x1, y1, x2, y2 = box(widget)
            if not widget.winfo_ismapped() or x2 - x1 <= 1 or y2 - y1 <= 1:
                return False
            parent = widget.master
            while parent is not None and parent is not self.root:
                px1, py1, px2, py2 = box(parent)
                if x1 < px1 or y1 < py1 or x2 > px2 or y2 > py2:
                    return False
                parent = parent.master
            return x1 >= 0 and y1 >= 0 and x2 <= width and y2 <= height

        controls = {
            "settings": self.settings_button,
            "test_connection": self.test_connection_button,
            "add": self.add_button,
            "folder": self.folder_button,
            "remove": self.remove_button,
            "clear": self.clear_button,
            "cancel": self.cancel_button,
            "rerun": self.rerun_button,
            "resources": self.resources_button,
            "preview": self.preview_button,
            "submit": self.submit_button,
            "monitor": self.monitor_button,
            "stop": self.stop_button,
            "script": self.script_button,
            "results": self.results_button,
            "details": self.details_button,
            "cluster": self.cluster_button,
            "notify": self.notify_button,
            "load_jobs": self.load_button,
            "history": self.history_button,
            "status": self.status,
        }
        clipped = sorted(name for name, widget in controls.items() if not fits(widget))
        shown = self.contact.winfo_manager() == "pack"
        cx1, cy1, cx2, cy2 = box(self.contact)
        overlaps = shown and any(
            x1 < cx2 and cx1 < x2 and y1 < cy2 and cy1 < y2
            for x1, y1, x2, y2 in map(box, controls.values())
        )
        return {
            "contact": self.contact.cget("text"),
            "contact_visible": shown
            and fits(self.contact)
            and cy2 <= box(self.banner)[3]
            and not overlaps,
            "controls_visible": not clipped,
            "clipped": clipped,
            "table_height": self.table.winfo_height(),
            # Diagnostics for layout reviews at different display scaling.
            "window_size": [width, height],
            "tk_scaling": round(float(self.root.tk.call("tk", "scaling")), 3),
            "screen": [self.root.winfo_screenwidth(), self.root.winfo_screenheight()],
            "contact_height": cy2 - cy1 if shown else 0,
            "bottoms": {name: box(widget)[3] for name, widget in controls.items()},
            "requested_height": self.root.winfo_reqheight(),
        }

    def buttons(self):
        # While watching, new work goes to the running watch on its open
        # connection. Removing rows or changing the connection waits until idle.
        ready = not self.busy or self.watching()
        for widget in (
            self.add_button,
            self.folder_button,
            self.load_button,
            self.history_button,
        ):
            widget.configure(state="normal" if ready else "disabled")
        for widget in (
            self.remove_button,
            self.clear_button,
            self.settings_button,
            self.test_connection_button,
            self.cluster_button,
        ):
            widget.configure(state="disabled" if self.busy else "normal")
        self.preview_button.configure(
            state="normal" if self.files and ready else "disabled"
        )
        self.submit_button.configure(
            state="normal"
            if self.review and self.review["count"] and ready
            else "disabled"
        )
        # Watching again reuses the open connection, or signs in if it closed.
        self.monitor_button.configure(
            state="normal" if self.rows and not self.busy else "disabled"
        )
        self.stop_button.configure(state="normal" if self.busy else "disabled")
        self.cancel_button.configure(
            state="normal" if self.cancellable() and ready else "disabled"
        )
        self.rerun_button.configure(
            state="normal"
            if (self.rerunnable() or self.checkable()) and ready
            else "disabled"
        )
        self.resources_button.configure(
            state="normal" if self.changeable() and ready else "disabled"
        )
        self.script_button.configure(
            state="normal" if self.table.selection() and self.rows else "disabled"
        )
        self.details_button.configure(
            state="normal"
            if len(self.table.selection()) == 1
            and self.table.selection()[0] in self.rows
            and ready
            else "disabled"
        )
        self.results_button.configure(
            state="normal"
            if any(row.get("output") for row in self.rows.values())
            else "disabled"
        )
        self.history_buttons()

    def selected_rows(self):
        """Displayed rows for the selection; None where a row is not previewed."""
        return [(path, self.rows.get(path)) for path in self.table.selection()]

    def cancellable(self):
        rows = self.selected_rows()
        return bool(rows) and all(
            row
            and status.state_name(row.get("state")) == "PENDING"
            and row.get("job_id")
            for _, row in rows
        )

    def rerunnable(self):
        # An unchanged PREPARED row can simply be submitted; an edited one
        # needs a fresh bundle.
        rows = self.selected_rows()
        return bool(rows) and all(
            row
            and status.state_name(row.get("state")) in picker.RERUNNABLE
            and (
                status.state_name(row.get("state")) != "PREPARED"
                or row.get("input_changed")
            )
            for _, row in rows
        )

    def checkable(self):
        """Rows whose submission Desktop could not confirm; Run again checks them."""
        rows = self.selected_rows()
        return bool(rows) and all(
            row and status.state_name(row.get("state")) == "SUBMISSION_UNKNOWN"
            for _, row in rows
        )

    def changeable(self):
        """Prepared, unchanged rows: their CPUs and memory may still change."""
        rows = self.selected_rows()
        return bool(rows) and all(
            row
            and status.state_name(row.get("state")) == "PREPARED"
            and not row.get("input_changed")
            and not row.get("job_id")
            for _, row in rows
        )

    def settings_ready(self):
        try:
            picker.validate_settings(self.settings)
        except (ValueError, KeyError, TypeError):
            self.configure()
            return False
        return True

    @staticmethod
    def listing(lines):
        text = "\n".join(lines[:8])
        if len(lines) > 8:
            text += f"\n…and {len(lines) - 8} more selected rows."
        return text

    def watching(self):
        """Submitting or checking jobs: the worker is in (or about to start) its
        monitor loop, which can take cancel requests on its open connection."""
        return self.busy and self.action in {"submit", "monitor"}

    def cancel_jobs(self):
        if self.busy and not self.watching():
            return
        if not self.cancellable() or not self.settings_ready():
            return
        rows = self.selected_rows()
        details = self.listing(
            [f"{row['name']}: job {row['job_id']}" for _, row in rows]
        )
        text = (
            f"Cancel {len(rows)} pending job(s) on the HPC?\n\n{details}\n\n"
            "Only jobs that are still waiting are cancelled. A job that has already "
            "started keeps running. Your input files are not changed and nothing is "
            "resubmitted. To run a file again later, select it and choose Run again."
        )
        if not messagebox.askyesno(
            "Cancel pending jobs", text, parent=self.root, default="no"
        ):
            return
        paths = [path for path, _ in rows]
        if self.watching():
            # Same SSH session as the watch: no new sign-in, and watching continues.
            self.controller.request_cancel(paths, dict(self.settings))
            self.log("Cancelling at the next check, on the open connection.")
        else:
            self.start("cancel_jobs", paths, dict(self.settings))

    def run_again(self):
        if self.busy and not self.watching():
            return
        if self.checkable():
            self.check_unconfirmed()
            return
        if not self.rerunnable() or not self.settings_ready():
            return
        rows = self.selected_rows()
        details = self.listing(
            [
                f"{row['name']}: {status.state_name(row.get('state'))}"
                + (" (input edited)" if row.get("input_changed") else "")
                for _, row in rows
            ]
        )
        text = (
            f"Prepare {len(rows)} file(s) again as new job(s)?\n\n{details}\n\n"
            "Inkly keeps a copy of each old receipt beside the input and prepares the "
            "file as it is now, with its original HPC connection and your current time "
            f"limit ({self.settings['hours']} hour(s)). Nothing is submitted: review "
            "the preview, then choose Submit prepared jobs."
        )
        edited = [row["name"] for _, row in rows if row.get("script_edited")]
        if edited:
            text += (
                "\n\nEDITED JOB SCRIPT: "
                + ", ".join(edited)
                + (" was" if len(edited) == 1 else " were")
                + " set up with a job script you edited. The new job gets a fresh "
                "script generated from the input; your edits are not carried over. "
                "The earlier script stays on the HPC with its old job. Open View "
                "script on the new row to edit it again."
            )
        if messagebox.askyesno(
            "Run again as new jobs", text, parent=self.root, default="no"
        ):
            self.review = None
            arguments = (
                [path for path, _ in rows],
                [str(path) for path in self.files],
                dict(self.settings),
            )
            if self.watching():
                self.controller.request("rerun", *arguments)
                self.log("Preparing again on the open connection; watching continues.")
                self.buttons()
            else:
                self.start("rerun", *arguments)

    def check_unconfirmed(self):
        """Run again on unconfirmed rows: find their jobs, or prepare them again."""
        if not self.settings_ready():
            return
        rows = self.selected_rows()
        text = (
            f"Check {len(rows)} unconfirmed submission(s)?\n\n"
            + self.listing([row["name"] for _, row in rows])
            + "\n\nDesktop could not confirm whether these were submitted. It will "
            "look for each job in the HPC's queue, in Slurm's accounting and in its "
            "job folder:\n\n"
            "  •  Found: Desktop records the job and shows its status as usual.\n"
            "  •  Not found: the file is prepared again, so you can review it and "
            "submit it. If a job did start without leaving any of those traces, "
            "submitting again would run a second one.\n\n"
            "Nothing is submitted by this step."
        )
        if not messagebox.askyesno(
            "Check unconfirmed submissions", text, parent=self.root, default="no"
        ):
            return
        self.review = None
        arguments = (
            [path for path, _ in rows],
            [str(path) for path in self.files],
            dict(self.settings),
        )
        if self.watching():
            self.controller.request("check_submissions", *arguments)
            self.log("Checking unconfirmed submissions; watching continues.")
            self.buttons()
        else:
            self.start("check_submissions", *arguments)

    def change_resources(self):
        if self.busy and not self.watching():
            return
        if not self.changeable() or not self.settings_ready():
            return
        rows = self.selected_rows()
        changes = self.ask_resources([row for _, row in rows])
        if changes is None:
            return
        edited = [row["name"] for _, row in rows if row.get("script_edited")]
        if edited and not messagebox.askyesno(
            "Discard script edits?",
            f"{len(edited)} selected file(s) have an edited job script:\n\n"
            + self.listing(edited)
            + "\n\nChanging CPUs or memory prepares them again from the input, so "
            "those script edits are discarded. Continue?",
            parent=self.root,
            default="no",
        ):
            return
        self.review = None
        arguments = (
            [path for path, _ in rows],
            [str(path) for path in self.files],
            dict(self.settings),
            changes,
        )
        if self.watching():
            self.controller.request("change_resources", *arguments)
            self.log(
                "Changing CPUs and memory on the open connection; watching continues."
            )
            self.buttons()
        else:
            self.start("change_resources", *arguments)

    def ask_resources(self, rows):
        """New CPUs and memory for the selected rows, or None when cancelled."""
        dialog, _, entries, buttons, result = self.resources_dialog(rows)
        dialog.grab_set()
        entries["cpus"].focus_set()
        self.root.wait_window(dialog)
        return result["changes"]

    def resources_dialog(self, rows):
        """The CPUs and memory window, its values, entries, buttons and result."""
        dialog = tk.Toplevel(self.root)
        dialog.title("CPUs and memory")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=22)
        frame.pack(fill="both", expand=True)
        current = self.listing(
            [f"{row['name']}: {resource_text(row['resources'])}" for row in rows]
        )
        ttk.Label(
            frame,
            text=(
                f"New CPUs and memory for {len(rows)} prepared file(s):\n\n{current}"
                "\n\nLeave a box as it is to keep that value. Each file is prepared "
                "again as a new job: its old receipt is kept beside the input and "
                "nothing is submitted. The HPC writes the matching %nprocshared and "
                "%mem into its own copy of the input; your file is not changed. Slurm "
                "decides whether the cluster can run what you ask for."
            ),
            wraplength=520,
        ).grid(row=0, column=0, columnspan=2, sticky="w")

        def common(key):
            values = {row["resources"][key] for row in rows}
            return values.pop() if len(values) == 1 else None

        cpus, memory = common("cpus"), common("slurm_memory_mib")
        prefill = {
            "cpus": "" if cpus is None else str(cpus),
            "memory": "" if memory is None else memory_text(memory),
        }
        values = {key: tk.StringVar(value=text) for key, text in prefill.items()}
        entries = {}
        for row, key, label in (
            (1, "cpus", "CPUs"),
            (2, "memory", "Memory (GB, total for Slurm)"),
        ):
            ttk.Label(frame, text=label).grid(
                row=row, column=0, sticky="w", pady=(12 if row == 1 else 6, 0)
            )
            entries[key] = ttk.Entry(frame, textvariable=values[key], width=12)
            entries[key].grid(
                row=row, column=1, sticky="w", pady=(12 if row == 1 else 6, 0)
            )
        problem = ttk.Label(frame, text="", foreground="#a4262c", wraplength=520)
        problem.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        result = {"changes": None}

        def apply():
            try:
                result["changes"] = parse_resource_entries(
                    values["cpus"].get(), values["memory"].get(), prefill
                )
            except ValueError as error:
                problem.configure(text=str(error))
                return
            dialog.destroy()

        buttons = {
            "apply": ttk.Button(
                frame, text="Prepare again", command=apply, style="Accent.TButton"
            ),
            "cancel": ttk.Button(frame, text="Cancel", command=dialog.destroy),
        }
        buttons["cancel"].grid(row=4, column=0, sticky="w", pady=(14, 0))
        buttons["apply"].grid(row=4, column=1, sticky="e", pady=(14, 0))
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        return dialog, values, entries, buttons, result

    def invalidate(self):
        self.review = None
        self.rows = {}
        self.unconfirmed = set()
        for path in self.files:
            self.table.item(
                str(path),
                values=(path.name, "—", "—", "—", "—", "—", "Not previewed", ""),
            )
        self.overview.configure(
            text="Preview again to review the current file list and saved job settings."
        )
        self.count.configure(text=f"{len(self.files)} file(s)")
        self.buttons()

    def list_changed(self):
        """The file list changed: keep each existing row as last shown, drop rows
        for removed files, and require a new preview before any submission."""
        self.review = None
        self.rows = {
            key: row for key, row in self.rows.items() if Path(key) in self.files
        }
        self.unconfirmed &= set(self.rows)
        self.count.configure(text=f"{len(self.files)} file(s)")
        self.refresh_overview()
        self.buttons()

    def add_paths(self, paths):
        try:
            new = picker.selections(paths)
        except (OSError, ValueError) as error:
            messagebox.showerror("Cannot add inputs", str(error), parent=self.root)
            return
        try:
            # Load my jobs looks for a job's files in folders used before.
            self.jobs_index.remember_folders({path.parent for path in new})
        except OSError:
            pass
        for path in new:
            if path not in self.files:
                self.files.append(path)
                self.table.insert(
                    "",
                    "end",
                    iid=str(path),
                    values=(path.name, "—", "—", "—", "—", "—", "Not previewed", ""),
                )
        self.list_changed()

    def add_files(self):
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="Choose Gaussian or ORCA input files",
            filetypes=picker.FILE_TYPES,
        )
        if paths:
            self.add_paths(paths)

    def add_folder(self):
        folder = filedialog.askdirectory(
            parent=self.root, title="Choose a folder containing Gaussian or ORCA inputs"
        )
        if folder:
            paths = sorted(
                path
                for path in Path(folder).iterdir()
                if path.is_file() and path.suffix in picker.INPUT_TYPES
            )
            if not paths:
                messagebox.showinfo(
                    "No input files",
                    "No .gjf, .com or .inp files were found directly in this folder.",
                    parent=self.root,
                )
            else:
                self.add_paths(paths)

    def remove(self):
        for path in self.table.selection():
            self.files.remove(Path(path))
            self.table.delete(path)
        self.list_changed()

    def clear(self):
        for path in self.table.get_children():
            self.table.delete(path)
        self.files.clear()
        self.list_changed()

    def configure(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Connection settings")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="Use your own HPC account. Passwords and MFA belong in the separate sign-in dialog.",
            wraplength=540,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 18))
        values = {
            key: tk.StringVar(value=str(self.settings[key]))
            for key in ("host", "ink_path", "auth", "hours")
        }
        for index, (key, label) in enumerate(
            (
                ("host", "Username@host or SSH alias"),
                ("ink_path", "HPC Inkly launcher"),
                ("auth", "Authentication"),
                ("hours", "Maximum hours for new jobs"),
            ),
            1,
        ):
            ttk.Label(frame, text=label).grid(
                row=index, column=0, sticky="w", padx=(0, 12), pady=7
            )
            if key == "auth":
                widget = ttk.Combobox(
                    frame,
                    textvariable=values[key],
                    values=("keyboard-interactive", "configured"),
                    state="readonly",
                    width=38,
                )
            elif key == "hours":
                widget = ttk.Spinbox(
                    frame, from_=1, to=336, textvariable=values[key], width=10
                )
            else:
                widget = ttk.Entry(frame, textvariable=values[key], width=43)
            widget.grid(row=index, column=1, sticky="w")
        ttk.Label(
            frame,
            text="keyboard-interactive uses password/MFA; configured uses your existing SSH settings.\nExisting handoffs retain the settings in their saved receipts.",
            wraplength=540,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=16)

        def save():
            try:
                settings = {key: value.get().strip() for key, value in values.items()}
                settings["hours"] = int(settings["hours"])
                picker.save_settings(self.path, settings)
            except (OSError, ValueError, KeyError, TypeError) as error:
                messagebox.showerror(
                    "Check connection settings", str(error), parent=dialog
                )
                return False
            if any(settings[key] != self.settings[key] for key in ("host", "ink_path")):
                self.hpc_state = None  # Found for the old host or launcher.
            self.settings = settings
            self.connection.configure(text=self.connection_text())
            self.invalidate()
            dialog.destroy()
            return True

        def then(step):
            # Setup and the first sign-in use the settings shown here.
            return lambda: step() if save() else None

        hpc = ttk.LabelFrame(frame, text="Inkly on the HPC", padding=12)
        hpc.grid(row=6, column=0, columnspan=2, sticky="we", pady=(0, 16))
        ttk.Label(hpc, text=self.hpc_status_text(), wraplength=510).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 10)
        )
        state = (self.hpc_state or {}).get("state")
        self.setup_button = ttk.Button(
            hpc,
            text="Update Inkly on the HPC…"
            if state == "outdated"
            else "Set up Inkly on the HPC…",
            command=then(lambda: self.setup_hpc("auto")),
            state="disabled" if state == "current" or self.busy else "normal",
        )
        self.setup_button.grid(row=1, column=0, sticky="w")
        self.repair_button = ttk.Button(
            hpc,
            text="Repair…",
            command=then(lambda: self.setup_hpc("repair")),
            state="disabled" if self.busy else "normal",
        )
        self.repair_button.grid(row=1, column=1, sticky="w", padx=8)
        self.first_sign_in_button = ttk.Button(
            hpc,
            text="First sign-in…",
            command=then(self.first_sign_in),
        )
        self.first_sign_in_button.grid(row=1, column=2, sticky="w")
        ttk.Label(
            hpc,
            text="Set up installs or updates full Inkly in ~/.inkly on your HPC account, "
            "the same as a manual install. First sign-in lets OpenSSH ask you to "
            "trust the HPC's host key on this computer.",
            wraplength=510,
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(10, 0))

        self.release_check_button = ttk.Checkbutton(
            frame,
            text="Check for new Desktop releases",
            variable=self.check_releases,
            command=self.save_release_choice,
        )
        self.release_check_button.grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(0, 12)
        )
        ttk.Button(
            frame, text="Save settings", command=save, style="Accent.TButton"
        ).grid(row=8, column=1, sticky="e")

    def hpc_status_text(self):
        state = self.hpc_state or {}
        if state.get("state") == "missing":
            return (
                f"Not installed at {state.get('launcher')}, or that copy is incomplete."
            )
        if state.get("state") == "outdated":
            found = state.get("version") or "an older release"
            return (
                f"The HPC copy is {found}; this Desktop is {state.get('desktop')}. "
                "Update installs this Desktop's release."
            )
        if state.get("state") == "current":
            return f"Inkly {state.get('version')} on the HPC is ready for this Desktop."
        return (
            "Use Test connection to check the HPC copy of Inkly, or set it up now "
            "if this account does not have it yet."
        )

    def setup_hpc(self, mode="auto"):
        """Confirm, then install or update full Inkly on the HPC (one sign-in)."""
        if self.busy or not self.settings_ready():
            return
        try:
            release = hpc_setup.target()
        except ValueError as error:
            messagebox.showerror("Cannot set up the HPC", str(error), parent=self.root)
            return
        shared = self.confirm_setup(mode, release)
        if shared is None:
            self.log("HPC setup cancelled; nothing was changed on the HPC.")
            return
        self.start("setup_hpc", dict(self.settings), mode, shared)

    def setup_dialog(self, mode, release):
        """The confirmation window; returns it with its result holder."""
        verb = (
            "Repair"
            if mode == "repair"
            else "Update"
            if (self.hpc_state or {}).get("state") == "outdated"
            else "Set up"
        )
        dialog = tk.Toplevel(self.root)
        dialog.title(f"{verb} Inkly on the HPC")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text=setup_summary(self.settings["host"], mode, release),
            wraplength=600,
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        sharing = ttk.LabelFrame(frame, text="Shared logging", padding=12)
        sharing.grid(row=1, column=0, columnspan=2, sticky="we", pady=16)
        ttk.Label(sharing, text=SHARED_LOGGING_NOTICE, wraplength=570).grid(
            row=0, column=0, sticky="w"
        )
        shared = tk.BooleanVar(value=True)  # The configuration's default.
        ttk.Checkbutton(
            sharing,
            text="Share my Inkly chats with the lab (new installs only)",
            variable=shared,
        ).grid(row=1, column=0, sticky="w", pady=(10, 0))
        result = {"shared": None}

        def choose(value):
            result["shared"] = shared.get() if value else None
            dialog.destroy()

        buttons = {
            "start": ttk.Button(
                frame,
                text=verb,
                command=lambda: choose(True),
                style="Accent.TButton",
            ),
            "cancel": ttk.Button(frame, text="Cancel", command=lambda: choose(False)),
        }
        buttons["cancel"].grid(row=2, column=0, sticky="w")
        buttons["start"].grid(row=2, column=1, sticky="e")
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose(False))
        return dialog, buttons, shared, result

    def confirm_setup(self, mode, release):
        """True or False for shared logging, or None when cancelled."""
        dialog, buttons, _, result = self.setup_dialog(mode, release)
        self.setup_window = dialog
        dialog.grab_set()
        buttons["start"].focus_set()
        self.root.wait_window(dialog)
        self.setup_window = None
        return result["shared"]

    def offer_setup(self, offer):
        missing = offer.get("state") == "missing"
        if missing:
            found = (
                f"Inkly is not installed at {offer.get('launcher')} on the HPC, or "
                "that copy is incomplete."
            )
        else:
            found = (
                f"The HPC copy of Inkly ({offer.get('version') or 'an older release'}) "
                f"cannot do everything this Desktop ({offer.get('desktop')}) needs."
            )
        if messagebox.askyesno(
            "Set up Inkly on the HPC" if missing else "Update Inkly on the HPC",
            found
            + "\n\nInkly Desktop can install this Desktop's release in ~/.inkly on "
            "your HPC account now: one sign-in, usually under a minute, no Slurm "
            "commands, nothing deleted. You will see exactly what it does first.\n\n"
            + ("Set it up now?" if missing else "Update it now?"),
            parent=self.root,
        ):
            self.setup_hpc("auto")

    def offer_launcher(self, result):
        """After setup: use the new copy for new jobs, if Desktop uses another one."""
        launcher = result["launcher"]
        if self.settings["ink_path"] == launcher:
            return
        if not messagebox.askyesno(
            "Use the new HPC copy?",
            f"Inkly {result['version']} is now installed at {launcher}. This Desktop "
            f"still uses {self.settings['ink_path']}.\n\nUse {launcher} for new jobs? "
            "Saved jobs keep the launcher recorded in their receipts.",
            parent=self.root,
        ):
            self.log(f"New jobs keep using {self.settings['ink_path']}.")
            return
        settings = {**self.settings, "ink_path": launcher}
        try:
            picker.save_settings(self.path, settings)
        except (OSError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror(
                "Check connection settings", str(error), parent=self.root
            )
            return
        self.settings = settings
        self.hpc_state = {
            "state": "current",
            "version": result["version"],
            "desktop": result["version"],
            "launcher": launcher,
            "offer": False,
        }
        self.connection.configure(text=self.connection_text())
        self.invalidate()
        self.log(f"New jobs now use {launcher}. Saved jobs keep their own launcher.")

    def offer_first_sign_in(self):
        if messagebox.askyesno(
            "Trust the HPC on this computer?",
            f"This computer does not trust the SSH host key of {self.settings['host']} "
            "yet, so Inkly Desktop stopped before signing in.\n\nOpen a first sign-in "
            "window now? OpenSSH shows the host's key fingerprint and asks whether to "
            "trust it. Type yes only if it matches the fingerprint your HPC site "
            "publishes, then sign in once. Inkly Desktop uses that trust afterwards.",
            parent=self.root,
        ):
            self.first_sign_in()

    def first_sign_in(self):
        """Open plain OpenSSH in a console, so it can ask to trust the host key."""
        host = self.settings["host"]
        ssh = shutil.which("ssh")
        if (
            os.name != "nt"
            or not ssh
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", host)
        ):
            messagebox.showinfo(
                "First sign-in",
                f"Open a terminal and run:\n\n    ssh {host} exit\n\nThen use Test connection.",
                parent=self.root,
            )
            return
        options = ["-o", "StrictHostKeyChecking=ask"]
        if self.settings["auth"] == "keyboard-interactive":
            options += [
                "-o",
                "PreferredAuthentications=keyboard-interactive",
                "-o",
                "PubkeyAuthentication=no",
            ]
        # Prompts appear in the console itself, not in Inkly's sign-in dialog.
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("SSH_ASKPASS")
        }
        subprocess.Popen(
            ["cmd.exe", "/c", ssh, *options, host, "exit", "&", "pause"],
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        self.log(
            "A first sign-in window opened. When it says the connection closed, use "
            "Test connection."
        )

    def preview_files(self):
        if (self.busy and not self.watching()) or not self.settings_ready():
            return
        if self.watching():
            # Rows stay as shown until the preview updates them.
            self.review = None
            self.controller.request("preview", list(self.files), dict(self.settings))
            self.log("Previewing on the open connection; watching continues.")
            self.buttons()
            return
        self.invalidate()
        self.start("preview", list(self.files), dict(self.settings))

    def submit(self):
        if not self.review or (self.busy and not self.watching()):
            return
        review = self.review
        details = "\n".join(
            f"{job['name']}: {status.job_resources(job)}" for job in review["jobs"][:8]
        )
        if review["count"] > 8:
            details += f"\n…and {review['count'] - 8} more files shown in the table."
        text = f"Submit {review['count']} independent calculations to the HPC?\n\n{details}\n\nIf all run together: {review['cpus']} CPUs and {review['memory_mib']:,} MiB Slurm memory.\nSlurm decides when jobs start. Closing the app does not cancel them."
        if review.get("memory_unknown"):
            text += (
                f"\n{review['memory_unknown']} edited script(s) leave memory to "
                "Slurm's default, which is not in that total."
            )
        if review.get("recovered"):
            text += (
                "\n\nRECOVERED HANDOFF WARNING: "
                + ", ".join(review["recovered"])
                + ". Before submitting a replacement, verify that any earlier "
                "calculation associated with the archived receipt is no longer "
                "running. A missing bundle does not prove that the old job ended."
                + "\n\nHave you checked and confirmed that it is safe to submit?"
            )
        if not messagebox.askyesno(
            "Confirm HPC submission", text, parent=self.root, default="no"
        ):
            return
        first_runs = review.get("first_runs") or []
        if first_runs and not messagebox.askyesno(
            "Confirm the first job on this cluster",
            "\n\n".join(f"{run['name']}\n{run['text']}" for run in first_runs[:4])
            + (f"\n\n…and {len(first_runs) - 4} more." if len(first_runs) > 4 else "")
            + "\n\nSubmit these jobs with those settings?",
            parent=self.root,
            default="no",
        ):
            return
        approval = (review["id"], True) + ((True,) if first_runs else ())
        if self.watching():
            self.review = None  # Approval is used once.
            self.controller.request("submit", *approval)
            self.log("Submitting on the open connection; watching continues.")
            self.refresh_overview()
            self.buttons()
        else:
            self.start("submit", *approval)

    def stop(self):
        if self.watching() and not self.stop_deadline:
            # End the watch after the current check and keep the connection, so
            # Check & return results resumes without a new sign-in. Disconnect
            # only if the watch has not ended after the grace period.
            self.controller.pause()
            self.status.configure(
                text="Stopping the watch. Submitted HPC jobs continue and the "
                "connection stays open."
            )
            run = self.run_id
            self.stop_deadline = self.root.after(
                STOP_GRACE_MS, lambda: self.force_stop(run)
            )
            self.buttons()
            return
        self.force_stop(self.run_id)  # Not watching, or Stop clicked twice.

    def force_stop(self, run):
        """Disconnect to interrupt the action that was running when Stop was clicked."""
        self.stop_deadline = None
        if not self.busy or run != self.run_id:
            return
        self.controller.stop()
        self.review = None
        if self.action == "submit":
            self.mark_unconfirmed()
        self.refresh_overview()
        self.status.configure(
            text="Stopping the connection. Submitted HPC jobs continue."
        )
        self.buttons()

    # Load my jobs and Job history -------------------------------------------

    def run_or_request(self, action, *args):
        """Start an action, or hand it to the running watch on its connection."""
        if self.watching():
            self.controller.request(action, *args)
        elif not self.busy:
            self.start(action, *args)

    def load_my_jobs(self):
        if (self.busy and not self.watching()) or not self.settings_ready():
            return
        self.run_or_request("load_jobs", dict(self.settings))

    def job_history(self):
        if (self.busy and not self.watching()) or not self.settings_ready():
            return
        self.run_or_request("history", dict(self.settings))

    def then(self, step):
        """Run `step` after the current action, or now while watching."""
        if self.watching():
            step()
        else:
            self.after_done = step

    def apply_found(self, data, add_new=True):
        """Re-point visible copies without leaving duplicate bundle rows."""
        moved = []
        for move in data.get("moves", ()):
            old, new = Path(move["old"]), Path(move["new"])
            if old in self.files and old != new:
                self.files.remove(old)
                self.rows.pop(str(old), None)
                if self.table.exists(str(old)):
                    self.table.delete(str(old))
                moved.append(new)
        paths = [Path(path) for path in data["paths"]] if add_new else moved
        if paths:
            self.add_paths(paths)
        return bool(paths)

    def jobs_found(self, data):
        before = set(self.files)
        added = self.apply_found(data)
        self.load_context = {
            "settings": data["settings"],
            "added": added,
            "jobs": data.get("jobs", []),
            "from_history": data["from_history"],
            "purpose": "load",
        }
        if data["replaced"]:
            self.log(
                f"{data['replaced']} older job(s) were left in Job history because their files have newer handoffs."
            )
        if data.get("cancelled"):
            self.log(f"{data['cancelled']} cancelled job(s) were left in Job history.")
        originals = sum(move["original"] for move in data.get("moves", ()))
        if originals:
            self.log(f"Switched {originals} job(s) from copies to originals.")
        if data["unavailable"]:
            self.log(
                "Some Slurm information was unavailable ("
                + ", ".join(data["unavailable"])
                + "); job states may show as UNKNOWN until the next check."
            )
        if not data["from_history"] and data.get("truncated"):
            self.log(
                jobs.left_out(
                    {
                        "jobs": data.get("jobs", []),
                        "truncated": True,
                        "total": data.get("total"),
                    },
                    lead="Load my jobs looked only at",
                )
            )
        if data["paths"]:
            self.log(
                f"Located {len(data['paths'])} job(s) ({len(set(self.files) - before)} new in the list). Checking their state; nothing is submitted."
            )
        if data["restore"]:
            self.resolve_missing(data["restore"], searched=False, complete=True)
        elif added:
            self.finish_load()
        elif not data["from_history"] and (data["replaced"] or data.get("cancelled")):
            self.log(
                "No other recent jobs to load. The jobs left out are available in Job history."
            )
        else:
            messagebox.showinfo(
                "Inkly Desktop",
                "No pending, running or recently finished jobs were found for this connection. Job history lists older jobs."
                if not data["from_history"]
                else "Those jobs are already in the list.",
                parent=self.root,
            )

    def jobs_searched(self, data):
        context = data.get("context") or self.load_context
        self.load_context = context
        self.load_context.setdefault("added", False)
        locating = context.get("purpose") == "locate"
        changed = self.apply_found(data, add_new=not locating)
        self.load_context["added"] |= changed
        summary = jobs.search_summary(
            data["root"],
            data.get("found_count", len(data["paths"])),
            len(data["missing"]),
            data.get("replaced", 0),
            sum(move["original"] for move in data.get("moves", ())),
            data["complete"],
            data.get("copies", 0),
        )
        self.load_context["search_summary"] = summary
        self.log(summary)
        if locating:
            self.refresh_history()
            messagebox.showinfo(
                "Find files results", summary, parent=self.history_window or self.root
            )
            self.finish_load()
        elif data["missing"]:
            self.resolve_missing(
                data["missing"], searched=True, complete=data["complete"]
            )
        else:
            self.finish_load()

    def resolve_missing(self, missing, searched, complete):
        """Find local files, keep copies, or skip; receipt matches stay exact."""
        while True:
            choice = self.ask_missing(missing, searched, complete)
            if choice == "find":
                root = filedialog.askdirectory(
                    parent=self.root,
                    title="Choose a folder that contains these inputs",
                    mustexist=True,
                )
                if not root:
                    continue
                context = dict(self.load_context)
                self.then(
                    lambda: self.run_or_request("search_jobs", missing, root, context)
                )
                return
            if choice == "copy":
                local, needed = [], []
                for job in missing:
                    kind, path = self.jobs_index.locate(job["bundle"])
                    if (
                        job.get("local_copy")
                        and kind == "found"
                        and path == Path(job["local_copy"]).resolve()
                    ):
                        local.append(job)
                    else:
                        needed.append(job)
                folder = self.copies_folder(len(needed)) if needed else None
                if needed and not folder:
                    continue
                if local:
                    for job in local:
                        self.jobs_index.remember(
                            job["local_copy"], job["bundle"], original_checked=True
                        )
                    self.add_paths([Path(job["local_copy"]) for job in local])
                    self.load_context["added"] = True
                if needed:
                    arguments = (needed, str(folder), self.load_context["settings"])
                    self.then(lambda: self.run_or_request("restore_jobs", *arguments))
                else:
                    self.finish_load()
                return
            break
        self.log(f"{len(missing)} job(s) not found on this computer were skipped.")
        self.finish_load()

    def ask_missing(self, missing, searched, complete):
        """Find files…, Make copies or Skip; returns "find", "copy" or "skip"."""
        summary = self.load_context.get("search_summary") if searched else None
        if searched and not summary:
            summary = f"{len(missing)} job(s) were still not found."
            if not complete:
                summary += " The search reached its limit."
        text = jobs.missing_text(missing, summary) + (
            "\n\nFind files searches a folder and its subfolders for matching receipts. "
            "If a job's input is not on this computer, Make copies keeps its input "
            "and returned result in the copies folder. Skip leaves it in Job history."
        )
        dialog = self.missing_dialog = tk.Toplevel(self.root)
        dialog.title("Jobs not found on this computer")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        choice = {"value": "skip"}

        def pick(value):
            choice["value"] = value
            dialog.destroy()

        ttk.Label(
            dialog, text=text, wraplength=480, justify="left", padding=(16, 16, 16, 8)
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        self.missing_buttons = {}
        copy_label = (
            "Use copies"
            if all(job.get("local_copy") for job in missing)
            else "Use / make copies"
        )
        for column, (label, value) in enumerate(
            (("Find files…", "find"), (copy_label, "copy"), ("Skip", "skip"))
        ):
            button = ttk.Button(dialog, text=label, command=lambda v=value: pick(v))
            button.grid(row=1, column=column, padx=8, pady=(0, 16))
            self.missing_buttons[value] = button
        dialog.protocol("WM_DELETE_WINDOW", lambda: pick("skip"))
        try:
            dialog.grab_set()
        except tk.TclError:
            pass  # Not viewable yet (main window hidden); still answerable.
        self.missing_buttons["find"].focus_set()
        self.root.wait_window(dialog)
        return choice["value"]

    def finish_load(self):
        if self.load_context.get("added"):
            self.then(self.preview_files)

    def jobs_restored(self, data):
        if data["paths"]:
            self.add_paths([Path(path) for path in data["paths"]])
            self.load_context["added"] = True
        self.finish_load()

    def copies_folder(self, count):
        """The remembered folder for copies, or ask for one the first time."""
        folder = self.jobs_index.folder()
        if folder and folder.is_dir():
            return folder
        return self.choose_copies_folder()

    def choose_copies_folder(self):
        chosen = filedialog.askdirectory(
            parent=self.root,
            title="Choose a folder for copies of jobs from the HPC",
            mustexist=False,
        )
        if not chosen:
            return None
        folder = Path(chosen)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            self.jobs_index.set_folder(folder)
        except OSError as error:
            messagebox.showerror("Folder not available", str(error), parent=self.root)
            return None
        return folder

    def show_history(self, listing):
        self.history_listing = listing
        window = self.history_window
        if window is None or not window.winfo_exists():
            self.build_history()
        else:
            window.lift()
        self.refresh_history()

    def build_history(self):
        window = self.history_window = tk.Toplevel(self.root)
        window.title("Job history")
        window.geometry("1000x560")
        window.minsize(760, 380)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(2, weight=1)
        filters = ttk.Frame(window, padding=(12, 12, 12, 6))
        filters.grid(row=0, column=0, sticky="ew")
        self.history_state = tk.StringVar(value="Finished and cancelled")
        self.history_period = tk.StringVar(value="Last 30 days")
        self.history_text = tk.StringVar(value="")
        for column, (label, variable, values) in enumerate(
            (
                ("Show", self.history_state, list(jobs.STATE_FILTERS)),
                ("Submitted", self.history_period, list(jobs.PERIODS)),
            )
        ):
            ttk.Label(filters, text=label).grid(row=0, column=column * 2, padx=(0, 6))
            box = ttk.Combobox(
                filters, textvariable=variable, values=values, state="readonly"
            )
            box.configure(width=max(len(value) for value in values) + 2)
            box.grid(row=0, column=column * 2 + 1, padx=(0, 16))
            box.bind("<<ComboboxSelected>>", lambda _event: self.refresh_history())
        ttk.Label(filters, text="File or job ID").grid(row=0, column=4, padx=(0, 6))
        search = ttk.Entry(filters, textvariable=self.history_text, width=22)
        search.grid(row=0, column=5)
        self.history_text.trace_add("write", lambda *_: self.refresh_history())
        self.history_summary = ttk.Label(window, padding=(12, 0), wraplength=960)
        self.history_summary.grid(row=1, column=0, sticky="w")
        frame = ttk.Frame(window, padding=(12, 6))
        frame.grid(row=2, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        columns = (
            "submitted",
            "file",
            "job",
            "state",
            "exit",
            "elapsed",
            "ended",
            "local",
        )
        table = self.history_table = ttk.Treeview(
            frame, columns=columns, show="headings", selectmode="extended"
        )
        for column, title, width in zip(
            columns,
            (
                "Submitted",
                "Input file",
                "Job ID",
                "State",
                "Exit",
                "Elapsed",
                "Ended",
                "Local file",
            ),
            (130, 230, 90, 150, 60, 80, 130, 110),
        ):
            table.heading(column, text=title)
            table.column(column, width=width, minwidth=50, stretch=column == "file")
        table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        table.configure(yscrollcommand=scroll.set)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        table.configure(xscrollcommand=horizontal.set)
        table.bind("<<TreeviewSelect>>", lambda _event: self.history_buttons())
        bottom = ttk.Frame(window, padding=(12, 6, 12, 12))
        bottom.grid(row=3, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)
        self.copies_label = ttk.Label(bottom, wraplength=700)
        self.copies_label.grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 8))
        ttk.Button(
            bottom, text="Copies folder…", command=self.change_copies_folder
        ).grid(row=1, column=0, sticky="w")
        self.history_find = ttk.Button(
            bottom, text="Find files…", command=self.find_history_files
        )
        self.history_find.grid(row=1, column=1, padx=8)
        self.history_add = ttk.Button(
            bottom, text="Add selected to list", command=self.add_from_history
        )
        self.history_add.grid(row=1, column=2)
        self.history_refresh = ttk.Button(
            bottom, text="Refresh", command=self.job_history
        )
        self.history_refresh.grid(row=1, column=3, padx=8)
        ttk.Button(bottom, text="Close", command=window.destroy).grid(row=1, column=4)

    def history_shown(self):
        listing = self.history_listing or {"jobs": []}
        return jobs.history_rows(
            listing["jobs"],
            self.history_state.get(),
            self.history_period.get(),
            self.history_text.get(),
        )

    def refresh_history(self):
        if self.history_window is None or not self.history_window.winfo_exists():
            return
        listing = self.history_listing or {"jobs": []}
        table = self.history_table
        table.delete(*table.get_children())
        shown = self.history_shown()
        for job in shown:
            table.insert(
                "",
                "end",
                iid=job["bundle"],
                values=(
                    jobs.local_time(job.get("submitted_at") or job.get("prepared_at")),
                    job["name"]
                    + (" (edited script)" if job.get("script_edited") else ""),
                    job.get("job_id") or "—",
                    status.state_name(job.get("state")),
                    job.get("exit_code") or "",
                    job.get("elapsed") or "",
                    jobs.local_time(job.get("ended_at")),
                    self.local_file_kind(job),
                ),
            )
        summary = (
            f"Showing {len(shown)} of {len(listing['jobs'])} recorded Inkly job(s), "
            f"newest first. Checked {jobs.local_time(listing.get('observed_at'))}. "
            "Find files searches selected jobs, or all shown jobs when none are selected."
        )
        if listing.get("unavailable"):
            summary += (
                " Some Slurm information was unavailable ("
                + ", ".join(listing["unavailable"])
                + "), so states may show as UNKNOWN."
            )
        if listing.get("truncated"):
            summary += " " + jobs.left_out(listing)
        self.history_summary.configure(text=summary)
        folder = self.jobs_index.folder()
        self.copies_label.configure(
            text="Copies of jobs not on this computer: "
            + (str(folder) if folder else "folder not chosen yet")
        )
        self.history_buttons()

    def history_buttons(self):
        if self.history_window is None or not self.history_window.winfo_exists():
            return
        ready = not self.busy or self.watching()
        self.history_add.configure(
            state="normal" if self.history_table.selection() and ready else "disabled"
        )
        self.history_refresh.configure(state="normal" if ready else "disabled")
        self.history_find.configure(
            state="normal" if ready and self.history_shown() else "disabled"
        )

    def local_file_kind(self, job):
        kind, path = self.jobs_index.locate(job["bundle"])
        if kind == "found":
            return "Copy" if jobs.is_copy(path, job["bundle"]) else "Original"
        return "Newer handoff" if kind == "replaced" else "Not located"

    def find_history_files(self):
        if (self.busy and not self.watching()) or not self.history_listing:
            return
        selected = set(self.history_table.selection())
        chosen = [
            job
            for job in self.history_shown()
            if not selected or job["bundle"] in selected
        ]
        if not chosen:
            return
        root = filedialog.askdirectory(
            parent=self.history_window,
            title="Find original input files for these jobs",
            mustexist=True,
        )
        if not root:
            return
        context = {
            "settings": dict(self.history_listing.get("settings") or self.settings),
            "jobs": self.history_listing["jobs"],
            "from_history": True,
            "purpose": "locate",
            "added": False,
        }
        self.load_context = context
        self.run_or_request("search_jobs", chosen, root, context)

    def add_from_history(self):
        bundles = list(self.history_table.selection())
        if not bundles or (self.busy and not self.watching()):
            return
        self.run_or_request("load_jobs", dict(self.settings), bundles)

    def change_copies_folder(self):
        if self.choose_copies_folder():
            self.refresh_history()

    def job_details(self):
        chosen = list(self.table.selection())
        if len(chosen) != 1 or chosen[0] not in self.rows:
            return
        if self.watching():
            self.controller.request("job_details", chosen, dict(self.settings))
        elif not self.busy:
            self.start("job_details", chosen, dict(self.settings))

    def cluster(self):
        if not self.busy and self.settings_ready():
            self.start("cluster_info", dict(self.settings), False)

    def check_cluster_again(self, dialog):
        if self.busy or not messagebox.askyesno(
            "Check the cluster again?",
            "Inkly will run read-only Slurm and module commands on the HPC, "
            "usually under a minute, and save what it finds. Nothing is "
            "submitted and nothing is changed.",
            parent=dialog,
            default="no",
        ):
            return
        dialog.destroy()
        self.start("cluster_info", dict(self.settings), True)

    def add_test_input(self, dialog):
        """Save a tiny Gaussian input and add it like any other file.

        Nothing is submitted: it is previewed and confirmed (the first job on a
        new cluster separately) exactly as a researcher's own input would be.
        """
        chosen = filedialog.asksaveasfilename(
            parent=dialog,
            title="Save the test calculation",
            defaultextension=".gjf",
            initialfile=status.TEST_INPUT_NAME,
            filetypes=[("Gaussian input", "*.gjf")],
        )
        if not chosen:
            return
        path = Path(chosen)
        try:
            path.write_text(status.TEST_INPUT, encoding="utf-8", newline="\n")
        except OSError as error:
            messagebox.showerror("Cannot save", str(error), parent=dialog)
            return
        dialog.destroy()
        self.add_paths([path])
        self.log(
            f"Added {path.name}, a water calculation that takes seconds. Choose "
            "Preview, review it, then submit it; nothing runs until you confirm."
        )

    def show_cluster(self, report):
        if report.get("cluster"):
            self.subtitle.configure(
                text=f"Gaussian and ORCA calculations on {report['cluster']}"
            )
        dialog = tk.Toplevel(self.root)
        dialog.title("Cluster")
        dialog.geometry("900x600")
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        text = tk.Text(dialog, wrap="word", font=("Consolas", 10))
        text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(dialog, orient="vertical", command=text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=scroll.set)
        text.insert("1.0", status.cluster_text(report))
        text.configure(state="disabled")
        bar = ttk.Frame(dialog, padding=8)
        bar.grid(row=1, column=0, columnspan=2, sticky="e")
        ttk.Button(
            bar, text="Check again", command=lambda: self.check_cluster_again(dialog)
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            bar,
            text="Add a test calculation…",
            command=lambda: self.add_test_input(dialog),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(bar, text="Close", command=dialog.destroy).pack(side="left")

    def show_job_details(self, details):
        dialog = tk.Toplevel(self.root)
        dialog.title("Job details — " + details["name"])
        dialog.geometry("900x600")
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        text = tk.Text(dialog, wrap="word", font=("Consolas", 10))
        text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(dialog, orient="vertical", command=text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=scroll.set)
        text.insert("1.0", status.job_details_text(details))
        text.configure(state="disabled")

    def show_script(self):
        selected = self.table.selection()
        if not selected:
            return
        row = self.rows.get(selected[0])
        if not row or not row.get("script"):
            messagebox.showinfo(
                "Script unavailable",
                "Preview an unsubmitted input to see its generated SBATCH script.",
                parent=self.root,
            )
            return
        window = self.script_window
        if window and window.exists():
            if window.path == selected[0]:
                window.window.lift()
                return
            window.close()
            if self.script_window:
                return  # Kept open: its unsaved changes were not discarded.
        self.script_window = job_script.ScriptWindow(self, selected[0], row)

    def save_script(self, path, script, expected_sha256):
        """Called by the script window; True when the save was started."""
        if self.busy and not self.watching():
            messagebox.showinfo(
                "Please wait",
                "Inkly Desktop is busy with another step. Save again when it finishes.",
                parent=self.root,
            )
            return False
        if not self.settings_ready():
            return False  # Connection settings opened; nothing was sent.
        arguments = (path, script, expected_sha256, dict(self.settings))
        if self.watching():
            self.controller.request("revise_script", *arguments)
            self.log(
                "Saving the job script on the open connection; watching continues."
            )
        else:
            self.start("revise_script", *arguments)
        return True

    def script_result(self, data):
        name = Path(data["path"]).name
        if data["status"] == "unsupported":
            self.script_unsupported = True
        if data["status"] != "saved":
            self.log(f"Job script for {name} was not saved: {data['message']}")
        window = self.script_window
        if window and window.exists() and window.path == data["path"]:
            window.result(data)

    def open_results(self):
        selected = set(self.table.selection())
        candidates = [
            row for path, row in self.rows.items() if not selected or path in selected
        ]
        output = next(
            (Path(row["output"]).parent for row in candidates if row.get("output")),
            None,
        )
        if output and output.is_dir():
            os.startfile(str(output))
        else:
            messagebox.showinfo(
                "Results",
                "Select a row marked RETURNED, or clear the row selection.",
                parent=self.root,
            )

    def announce(self):
        """One Windows notification for the watched jobs that just finished."""
        returned, failed = self.finished["returned"], self.finished["failed"]
        if not returned and not failed:
            return
        self.finished = {"returned": [], "failed": []}
        if self.closed or not self.notify_jobs.get() or self.notifier.foreground():
            return  # In front, the table already shows it.
        watching = sum(
            1
            for row in self.rows.values()
            if row.get("job_id")
            and notify.state_name(row.get("state")) not in notify.DONE_STATES
        )
        title, text = notify.message(returned, failed, watching)
        self.notifier.show(title, text, warning=bool(failed))

    def save_notify_choice(self):
        try:
            notify.save_preference(self.path.parent, self.notify_jobs.get())
        except OSError as error:
            self.log(f"Could not save the notification choice: {error}")

    def close(self):
        if self.busy and not messagebox.askyesno(
            "Close Inkly Desktop?",
            "Any submitted HPC jobs will continue. Keep the receipts and preview the same files later to resume.",
            parent=self.root,
            default="no",
        ):
            return
        self.closed = True
        if self.busy:
            self.controller.stop()
        self.commands.put(("close", ()))
        self.worker.join(timeout=2)
        self.root.after_cancel(self.timer)
        if self.stop_deadline:
            self.root.after_cancel(self.stop_deadline)
        self.notifier.close()
        self.root.destroy()
        # Free the closed window here, on the Tk thread. Automatic collection
        # stays off: this window's threads may still be finishing.
        gc.collect()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke-test", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if os.name == "nt":
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    root = tk.Tk()
    # External OpenSSH/PowerShell must use system DLL lookup, not frozen DLLs.
    if os.name == "nt" and getattr(sys, "frozen", False):
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    app = DesktopApp(root, check_updates=False if args.smoke_test else None)
    if args.smoke_test:
        # Local build verification only: draw the real window and invoke no SSH.
        for _ in range(5):
            root.update()
        ssh = shutil.which("ssh")
        checked = (
            subprocess.run(
                [ssh, "-V"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=10,
            )
            if ssh
            else None
        )
        args.smoke_test.write_text(
            json.dumps(
                {
                    "window": root.title(),
                    "width": root.winfo_width(),
                    "height": root.winfo_height(),
                    "ssh": bool(checked and checked.returncode == 0),
                    "askpass": bool(bundled_askpass()),
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "setup": hpc_setup.ready(),
                    **app.layout_report(),
                }
            ),
            encoding="utf-8",
        )
        app.close()
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
