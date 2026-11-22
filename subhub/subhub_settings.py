"""SubHub Settings window.

Shows the configured subtitle services, lets the user add, edit, delete,
reorder, turn on/off and test them. Uses only tkinter (part of Python).

SECURITY:
- Stored passwords and API keys are never shown. The table shows "stored".
- A new value is encrypted (Windows DPAPI) as soon as the user clicks OK.
- The test runs in a background thread and shows only safe error messages.
"""
from __future__ import annotations

import copy
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
import json
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))
import subhub  # noqa: E402
import subhub_backup as backupmod  # noqa: E402
import subhub_config as cfgmod  # noqa: E402

TYPE_BY_LABEL = {v["label"]: k for k, v in cfgmod.TYPES.items()}


class PasswordDialog(tk.Toplevel):
    """Ask for the backup password. confirm=True: type it twice (new backup)."""

    def __init__(self, master, title: str, text: str, confirm: bool):
        super().__init__(master)
        self.title(title)
        self.transient(master)
        self.resizable(False, False)
        self.result: str | None = None
        frm = ttk.Frame(self, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=text, wraplength=380, justify="left").grid(row=0, column=0, columnspan=2, sticky="w")
        self.pw1 = tk.StringVar()
        self.pw2 = tk.StringVar()
        ttk.Label(frm, text="Password:").grid(row=1, column=0, sticky="w", pady=(10, 2))
        e1 = ttk.Entry(frm, textvariable=self.pw1, show="*", width=32)
        e1.grid(row=1, column=1, sticky="we", pady=(10, 2))
        self.confirm = confirm
        if confirm:
            ttk.Label(frm, text="Type it again:").grid(row=2, column=0, sticky="w", pady=2)
            ttk.Entry(frm, textvariable=self.pw2, show="*", width=32).grid(row=2, column=1, sticky="we", pady=2)
        self.msg = ttk.Label(frm, text="", foreground="#b42318")
        self.msg.grid(row=3, column=0, columnspan=2, sticky="w")
        btns = ttk.Frame(frm)
        btns.grid(row=4, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(btns, text="OK", command=self.ok).pack(side="left", padx=4)
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left")
        self.bind("<Return>", lambda e: self.ok())
        self.bind("<Escape>", lambda e: self.destroy())
        e1.focus_set()
        self.grab_set()

    def ok(self):
        pw = self.pw1.get()
        if len(pw) < backupmod.MIN_PASSWORD:
            self.msg.config(text=f"At least {backupmod.MIN_PASSWORD} characters.")
            return
        if self.confirm and pw != self.pw2.get():
            self.msg.config(text="The two passwords are not the same.")
            return
        self.result = pw
        self.destroy()


def install_cryptography(master) -> bool:
    """Backup with keys needs the 'cryptography' package. Ask, then pip install it."""
    if backupmod.crypto_available():
        return True
    if not messagebox.askyesno(
            "SubHub", "A backup with keys needs the Python package 'cryptography' (about 4 MB, "
            "from PyPI, for your user only).\n\nInstall it now?", parent=master):
        return False
    import importlib
    import site
    import subprocess
    flags = 0x08000000 if sys.platform == "win32" else 0      # CREATE_NO_WINDOW
    try:
        # SECURITY: argument list, no shell; the official package index only.
        proc = subprocess.run([sys.executable, "-m", "pip", "install", "--user", "--upgrade", "cryptography"],
                              capture_output=True, timeout=300, creationflags=flags)
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is None or proc.returncode != 0:
        messagebox.showerror("SubHub", "Could not install 'cryptography'. In PowerShell run:\n\n"
                             "python -m pip install --user cryptography", parent=master)
        return False
    user_site = site.getusersitepackages()
    if user_site not in sys.path:
        sys.path.append(user_site)
    importlib.invalidate_caches()
    return backupmod.crypto_available()


def run_test_async(root: tk.Misc, svc: dict, done) -> None:
    """Run subhub.test_service in a thread and call done(ok, message) in the UI thread."""
    q: queue.Queue = queue.Queue()

    def work():
        try:
            q.put((True, subhub.test_service(svc)))
        except (subhub.SubHubError, cfgmod.ConfigError) as e:
            q.put((False, str(e)))
        except Exception as e:  # noqa: BLE001
            q.put((False, f"Unexpected error ({type(e).__name__})"))

    def poll():
        try:
            ok, msg = q.get_nowait()
        except queue.Empty:
            root.after(200, poll)
            return
        done(ok, msg)

    threading.Thread(target=work, daemon=True).start()
    root.after(200, poll)


class ServiceDialog(tk.Toplevel):
    """Add or edit one service."""

    def __init__(self, master, svc: dict, is_new: bool):
        super().__init__(master)
        self.title("Add service" if is_new else f"Edit - {svc.get('name')}")
        self.transient(master)
        self.resizable(False, False)
        self.result: dict | None = None
        self.svc = copy.deepcopy(svc)
        self.is_new = is_new
        g = dict(cfgmod.GENERIC_DEFAULTS)
        g.update(self.svc.get("generic") or {})

        self.v = {
            "type": tk.StringVar(value=cfgmod.TYPES[self.svc["type"]]["label"]),
            "name": tk.StringVar(value=self.svc.get("name", "")),
            "enabled": tk.BooleanVar(value=self.svc.get("enabled", True)),
            "url": tk.StringVar(value=self.svc.get("url", "")),
            "username": tk.StringVar(value=self.svc.get("username", "")),
            "password": tk.StringVar(), "clear_password": tk.BooleanVar(),
            "api_key": tk.StringVar(), "clear_api_key": tk.BooleanVar(),
            "model": tk.StringVar(value=self.svc.get("model", "")),
        }
        self.gv = {k: (tk.BooleanVar(value=bool(val)) if isinstance(val, bool) else tk.StringVar(value=str(val)))
                   for k, val in g.items()}

        frm = ttk.Frame(self, padding=12)
        frm.grid(sticky="nsew")
        r = 0

        def row(label, widget, note=""):
            nonlocal r
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=3)
            widget.grid(row=r, column=1, sticky="we", pady=3)
            if note:
                ttk.Label(frm, text=note, foreground="#666").grid(row=r, column=2, sticky="w", padx=6)
            r += 1
            return widget

        types = [cfgmod.TYPES[t]["label"] for t in cfgmod.TYPES]
        self.type_box = row("Type:", ttk.Combobox(frm, textvariable=self.v["type"], values=types,
                                                  state="readonly" if is_new else "disabled", width=48))
        self.type_box.bind("<<ComboboxSelected>>", self._type_changed)
        self.help = ttk.Label(frm, text="", foreground="#1f5fa8", wraplength=520, justify="left")
        self.help.grid(row=r, column=0, columnspan=3, sticky="w", pady=(0, 6))
        r += 1
        row("Name:", ttk.Entry(frm, textvariable=self.v["name"], width=50))
        row("", ttk.Checkbutton(frm, text="Enabled", variable=self.v["enabled"]))
        self.url_entry = row("Site link (URL):", ttk.Entry(frm, textvariable=self.v["url"], width=50))
        self.user_label = ttk.Label(frm, text="User:")
        self.user_label.grid(row=r, column=0, sticky="w", pady=3)
        self.user_entry = ttk.Entry(frm, textvariable=self.v["username"], width=50)
        self.user_entry.grid(row=r, column=1, sticky="we", pady=3)
        r += 1
        self.pw_label = ttk.Label(frm, text="Password:")
        self.pw_label.grid(row=r, column=0, sticky="w", pady=3)
        self.pw_entry = ttk.Entry(frm, textvariable=self.v["password"], show="•", width=50)
        self.pw_entry.grid(row=r, column=1, sticky="we", pady=3)
        self.pw_clear = ttk.Checkbutton(frm, text="Delete stored", variable=self.v["clear_password"])
        self.pw_clear.grid(row=r, column=2, sticky="w", padx=6)
        r += 1
        self.key_label = ttk.Label(frm, text="API key:")
        self.key_label.grid(row=r, column=0, sticky="w", pady=3)
        self.key_entry = ttk.Entry(frm, textvariable=self.v["api_key"], show="•", width=50)
        self.key_entry.grid(row=r, column=1, sticky="we", pady=3)
        self.key_clear = ttk.Checkbutton(frm, text="Delete stored", variable=self.v["clear_api_key"])
        self.key_clear.grid(row=r, column=2, sticky="w", padx=6)
        r += 1
        self.secret_note = ttk.Label(frm, text="", foreground="#666")
        self.secret_note.grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1
        self.model_label = ttk.Label(frm, text="Model (optional):")
        self.model_label.grid(row=r, column=0, sticky="w", pady=3)
        self.model_entry = ttk.Entry(frm, textvariable=self.v["model"], width=50)
        self.model_entry.grid(row=r, column=1, sticky="we", pady=3)
        r += 1

        # Generic site settings
        self.gen = ttk.LabelFrame(frm, text="Generic site: how to search", padding=8)
        self.gen.grid(row=r, column=0, columnspan=3, sticky="we", pady=(8, 0))
        r += 1
        gr = 0

        def grow(label, widget, note=""):
            nonlocal gr
            ttk.Label(self.gen, text=label).grid(row=gr, column=0, sticky="w", padx=(0, 8), pady=2)
            widget.grid(row=gr, column=1, sticky="we", pady=2)
            if note:
                ttk.Label(self.gen, text=note, foreground="#666", wraplength=220,
                          justify="left").grid(row=gr, column=2, sticky="w", padx=6)
            gr += 1

        grow("Search URL:", ttk.Entry(self.gen, textvariable=self.gv["search_url"], width=52),
             "Use {title} {year} {season} {episode} {imdb} {lang}")
        loc = ttk.Combobox(self.gen, textvariable=self.gv["key_location"],
                           values=["header", "query", "none"], state="readonly", width=12)
        loc.bind("<<ComboboxSelected>>", lambda e: self._update_warning())
        grow("API key goes in:", loc)
        grow("Header name:", ttk.Entry(self.gen, textvariable=self.gv["header_name"], width=52))
        grow("Header value:", ttk.Entry(self.gen, textvariable=self.gv["header_value"], width=52),
             "{api_key} is replaced by the key")
        grow("", ttk.Checkbutton(self.gen, text="Send user + password as HTTP Basic auth",
                                 variable=self.gv["basic_auth"]))
        grow("Response format:", ttk.Combobox(self.gen, textvariable=self.gv["format"],
                                              values=["json", "html"], state="readonly", width=12))
        grow("JSON list path:", ttk.Entry(self.gen, textvariable=self.gv["items_path"], width=52),
             "Example: data.subtitles (empty = root list)")
        grow("JSON link field:", ttk.Entry(self.gen, textvariable=self.gv["link_field"], width=52),
             "Example: url or file.link")
        grow("JSON name field:", ttk.Entry(self.gen, textvariable=self.gv["release_field"], width=52))
        grow("JSON language field:", ttk.Entry(self.gen, textvariable=self.gv["lang_field"], width=52))
        grow("HTML link regex:", ttk.Entry(self.gen, textvariable=self.gv["link_regex"], width=52),
             "One group = the link")
        grow("Fixed language:", ttk.Entry(self.gen, textvariable=self.gv["fixed_lang"], width=12),
             "Example: he. Empty = from search")
        self.warn = ttk.Label(self.gen, text="", foreground="#b00020", wraplength=520, justify="left")
        self.warn.grid(row=gr, column=0, columnspan=3, sticky="w")

        # Buttons
        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=3, sticky="e", pady=(12, 0))
        self.test_status = ttk.Label(frm, text="", wraplength=520, justify="left")
        self.test_status.grid(row=r + 1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.test_btn = ttk.Button(btns, text="Test", command=self._test)
        self.test_btn.pack(side="left", padx=4)
        ttk.Button(btns, text="OK", command=self._ok).pack(side="left", padx=4)
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=4)

        self._apply_type()
        self.grab_set()
        self.wait_visibility()
        self.focus()

    # ---- helpers -------------------------------------------------------
    def _type(self) -> str:
        return TYPE_BY_LABEL[self.v["type"].get()]

    def _type_changed(self, _event=None):
        t = self._type()
        fresh = cfgmod.new_service(t)
        self.svc["type"] = t
        self.svc.setdefault("id", fresh["id"])
        self.svc["id"] = fresh["id"]
        self.svc["secrets"] = {}
        self.v["url"].set(fresh["url"])
        if not self.v["name"].get() or self.v["name"].get() in TYPE_BY_LABEL:
            self.v["name"].set(fresh["name"])
        self._apply_type()

    def _apply_type(self):
        t = self._type()
        info = cfgmod.TYPES[t]
        self.help.config(text=info.get("help", ""))
        fields = set(info["fields"])

        def toggle(widgets, on):
            for w in widgets:
                w.configure(state="normal" if on else "disabled")

        toggle([self.user_entry], "username" in fields)
        toggle([self.pw_entry, self.pw_clear], "password" in fields)
        toggle([self.key_entry, self.key_clear], "api_key" in fields)
        for w in (self.model_label, self.model_entry):
            w.grid() if t == "anthropic" else w.grid_remove()
        self.user_label.config(text=cfgmod.field_label(t, "username") + ":")
        self.pw_label.config(text=cfgmod.field_label(t, "password") + ":")
        notes = []
        for f in ("password", "api_key"):
            if cfgmod.has_secret(self.svc, f):
                notes.append(f"{cfgmod.field_label(t, f)} is stored")
        self.secret_note.config(text=("  ·  ".join(notes) + ". Leave empty to keep it.") if notes
                                else "Secrets are encrypted for your Windows user.")
        if t == "generic":
            self.gen.grid()
        else:
            self.gen.grid_remove()
        self._update_warning()

    def _update_warning(self):
        if self._type() == "generic" and self.gv["key_location"].get() == "query":
            self.warn.config(text="⚠ SECURITY: the API key will be part of the URL. Use this only "
                                  "if the site does not accept a header. The URL is HTTPS and SubHub "
                                  "never logs it.")
        else:
            self.warn.config(text="")

    def _collect(self) -> dict:
        """Build a service dict from the form. Secrets are encrypted here."""
        svc = copy.deepcopy(self.svc)
        t = self._type()
        svc.update({"type": t, "name": self.v["name"].get().strip(),
                    "enabled": bool(self.v["enabled"].get()), "url": self.v["url"].get().strip(),
                    "username": self.v["username"].get().strip()})
        if t == "anthropic":
            svc["model"] = self.v["model"].get().strip()
        if t == "generic":
            svc["generic"] = {k: (bool(v.get()) if isinstance(v, tk.BooleanVar) else v.get().strip())
                              for k, v in self.gv.items()}
        fields = cfgmod.TYPES[t]["fields"]
        for f in ("password", "api_key"):
            if f not in fields:
                svc.get("secrets", {}).pop(f, None)
                continue
            if self.v[f"clear_{f}"].get():
                cfgmod.set_secret(svc, f, "")
            value = self.v[f].get()
            if value:
                cfgmod.set_secret(svc, f, value)
        return svc

    def _test(self):
        try:
            svc = self._collect()
        except cfgmod.ConfigError as e:
            self.test_status.config(text=f"✗ {e}", foreground="#b00020")
            return
        errors = cfgmod.validate_service(svc)
        if errors:
            self.test_status.config(text="✗ " + "; ".join(errors), foreground="#b00020")
            return
        self.test_btn.config(state="disabled")
        self.test_status.config(text="Testing... (search for 'Inception', 2010)", foreground="#333")

        def done(ok, msg):
            if not self.winfo_exists():
                return
            self.test_btn.config(state="normal")
            self.test_status.config(text=("✓ " if ok else "✗ ") + msg,
                                    foreground="#1b7f3b" if ok else "#b00020")

        run_test_async(self, svc, done)

    def _ok(self):
        try:
            svc = self._collect()
        except cfgmod.ConfigError as e:
            messagebox.showerror("SubHub", str(e), parent=self)
            return
        errors = cfgmod.validate_service(svc)
        if errors:
            messagebox.showerror("SubHub", "Please fix:\n\n• " + "\n• ".join(errors), parent=self)
            return
        # SECURITY: clear the plain values from the form.
        self.v["password"].set("")
        self.v["api_key"].set("")
        self.result = svc
        self.destroy()


class SettingsApp(ttk.Frame):
    COLUMNS = ("on", "name", "type", "url", "user", "password", "api_key")

    def __init__(self, master: tk.Tk):
        super().__init__(master, padding=10)
        self.master = master
        master.title("SubHub - Subtitle services")
        master.minsize(900, 420)
        self.grid(sticky="nsew")
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.dirty = False

        try:
            self.cfg, imported = cfgmod.load()
        except cfgmod.ConfigError as e:
            messagebox.showerror("SubHub", str(e))
            master.destroy()
            return

        self.banner = ttk.Frame(self)
        self.banner.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 8))
        if cfgmod.ENV_PATH.is_file():
            text = ("Keys from the .env file were imported and encrypted." if imported
                    else "A .env file with plain-text keys is still in the SubHub folder.")
            ttk.Label(self.banner, text="⚠ " + text, foreground="#8a5a00").pack(side="left")
            ttk.Button(self.banner, text="Delete .env", command=self.delete_env).pack(side="left", padx=8)

        self.tree = ttk.Treeview(self, columns=self.COLUMNS, show="headings", selectmode="browse", height=12)
        heads = {"on": ("On", 36), "name": ("Name", 150), "type": ("Type", 150), "url": ("Site link", 210),
                 "user": ("User", 110), "password": ("Password", 75), "api_key": ("API key", 75)}
        for col, (text, width) in heads.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="center" if col in ("on", "password", "api_key") else "w")
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree.bind("<Double-1>", lambda e: self.edit())
        sb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        sb.grid(row=1, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)

        side = ttk.Frame(self, padding=(10, 0, 0, 0))
        side.grid(row=1, column=2, sticky="n")
        for text, cmd in (("Add...", self.add), ("Edit...", self.edit), ("Delete", self.delete),
                          (None, None), ("Move up", lambda: self.move(-1)),
                          ("Move down", lambda: self.move(1)), (None, None),
                          ("On / Off", self.toggle), ("Test", self.test), (None, None),
                          ("Export...", self.export), ("Import...", self.import_), (None, None),
                          ("Backup...", self.backup), ("Restore...", self.restore)):
            if text is None:
                ttk.Separator(side).pack(fill="x", pady=6)
            else:
                ttk.Button(side, text=text, command=cmd, width=14).pack(pady=2)

        bottom = ttk.Frame(self)
        bottom.grid(row=2, column=0, columnspan=3, sticky="we", pady=(10, 0))
        self.status = ttk.Label(bottom, text="Order = search priority. Double-click a row to edit.")
        self.status.pack(side="left")
        ttk.Button(bottom, text="Close", command=self.close).pack(side="right", padx=4)
        ttk.Button(bottom, text="Save", command=self.save).pack(side="right", padx=4)
        master.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    # ---- table ---------------------------------------------------------
    def refresh(self, select: str | None = None):
        self.tree.delete(*self.tree.get_children())
        for svc in self.cfg["services"]:
            t = svc.get("type", "")
            fields = cfgmod.TYPES.get(t, {}).get("fields", [])

            def mark(f):
                if f not in fields:
                    return "-"
                return "stored" if cfgmod.has_secret(svc, f) else "empty"
            self.tree.insert("", "end", iid=svc["id"], values=(
                "✓" if svc.get("enabled", True) else "✗", svc.get("name", ""),
                cfgmod.TYPES.get(t, {}).get("label", t), svc.get("url", ""), svc.get("username", ""),
                mark("password"), mark("api_key")))
        if select and self.tree.exists(select):
            self.tree.selection_set(select)
            self.tree.see(select)

    def selected(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            self.status.config(text="Select a service first.")
            return None
        return next((s for s in self.cfg["services"] if s["id"] == sel[0]), None)

    def mark_dirty(self, text: str):
        self.dirty = True
        self.status.config(text=text + "  (not saved yet)")

    # ---- actions -------------------------------------------------------
    def add(self):
        dlg = ServiceDialog(self.master, cfgmod.new_service("generic", ""), is_new=True)
        self.master.wait_window(dlg)
        if dlg.result:
            self.cfg["services"].append(dlg.result)
            self.refresh(dlg.result["id"])
            self.mark_dirty(f"Added {dlg.result['name']}.")

    def edit(self):
        svc = self.selected()
        if not svc:
            return
        dlg = ServiceDialog(self.master, svc, is_new=False)
        self.master.wait_window(dlg)
        if dlg.result:
            i = self.cfg["services"].index(svc)
            self.cfg["services"][i] = dlg.result
            self.refresh(dlg.result["id"])
            self.mark_dirty(f"Changed {dlg.result['name']}.")

    def delete(self):
        svc = self.selected()
        if not svc:
            return
        if messagebox.askyesno("SubHub", f"Delete '{svc['name']}' and its stored secrets?", parent=self.master):
            self.cfg["services"].remove(svc)
            self.refresh()
            self.mark_dirty(f"Deleted {svc['name']}.")

    def move(self, step: int):
        svc = self.selected()
        if not svc:
            return
        items = self.cfg["services"]
        i = items.index(svc)
        j = i + step
        if 0 <= j < len(items):
            items[i], items[j] = items[j], items[i]
            self.refresh(svc["id"])
            self.mark_dirty("Order changed.")

    def toggle(self):
        svc = self.selected()
        if not svc:
            return
        svc["enabled"] = not svc.get("enabled", True)
        self.refresh(svc["id"])
        self.mark_dirty(f"{svc['name']} is {'on' if svc['enabled'] else 'off'}.")

    def test(self):
        svc = self.selected()
        if not svc:
            return
        self.status.config(text=f"Testing {svc['name']}...")

        def done(ok, msg):
            self.status.config(text=f"{svc['name']}: " + ("✓ " if ok else "✗ ") + msg)
        run_test_async(self.master, svc, done)

    def export(self):
        path = filedialog.asksaveasfilename(parent=self.master, title="Export SubHub settings",
                                            defaultextension=".json", initialfile="subhub-settings.json",
                                            filetypes=[("SubHub settings", "*.json")])
        if not path:
            return
        try:
            Path(path).write_text(json.dumps(cfgmod.export_config(self.cfg), indent=2, ensure_ascii=False),
                                  encoding="utf-8")
        except OSError as e:
            messagebox.showerror("SubHub", f"Could not export: {e}", parent=self.master)
            return
        self.status.config(text="Exported without passwords and keys. Add them again on the other computer.")

    def import_(self):
        path = filedialog.askopenfilename(parent=self.master, title="Import SubHub settings",
                                          filetypes=[("SubHub settings", "*.json")])
        if not path:
            return
        try:
            if Path(path).stat().st_size > 1024 * 1024:
                raise cfgmod.ConfigError("The file is too large")
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            updated, added, problems = cfgmod.import_config(self.cfg, data)
        except (OSError, ValueError, cfgmod.ConfigError) as e:
            messagebox.showerror("SubHub", f"Could not import: {e}", parent=self.master)
            return
        self.refresh()
        note = f"Imported: {updated} updated, {added} added."
        if problems:
            note += " Notes: " + "; ".join(problems[:3])
        self.mark_dirty(note)

    # ---- backup and restore (all settings, optional keys with a password) ----
    def backup(self):
        ans = messagebox.askyesnocancel(
            "SubHub backup", "Include the passwords and API keys?\n\n"
            "Yes: they are encrypted with a password that you choose. Use this to move SubHub to "
            "another computer.\nNo: settings only; type the keys again on the other computer.",
            parent=self.master)
        if ans is None:
            return
        password = None
        if ans:
            if not install_cryptography(self.master):
                return
            dlg = PasswordDialog(self.master, "Backup password",
                                 "Choose a password for the keys in the backup. Keep it: without it the "
                                 "keys cannot be restored. SubHub does not save it.", confirm=True)
            self.master.wait_window(dlg)
            if dlg.result is None:
                return
            password = dlg.result
        import time as _time
        path = filedialog.asksaveasfilename(
            parent=self.master, title="Save SubHub backup", defaultextension=".subhub",
            initialfile=f"SubHub-backup-{_time.strftime('%Y-%m-%d')}.subhub",
            filetypes=[("SubHub backup", "*.subhub")])
        if not path:
            return
        try:
            data = backupmod.make_backup(self.cfg, cfgmod.SCRIPT_DIR / "data", password, subhub.VERSION)
            Path(path).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        except (backupmod.BackupError, cfgmod.ConfigError, OSError) as e:
            messagebox.showerror("SubHub", f"Could not make the backup: {e}", parent=self.master)
            return
        finally:
            password = None
        keys = f", {data.get('secret_count', 0)} keys (encrypted)" if ans else ", without keys"
        self.status.config(text=f"Backup saved: {Path(path).name}{keys}.")

    def restore(self):
        path = filedialog.askopenfilename(parent=self.master, title="Restore SubHub backup",
                                          filetypes=[("SubHub backup", "*.subhub"), ("All files", "*.*")])
        if not path:
            return
        try:
            data = backupmod.read_backup(Path(path))
        except backupmod.BackupError as e:
            messagebox.showerror("SubHub", str(e), parent=self.master)
            return
        password = None
        if backupmod.has_keys(data):
            if not install_cryptography(self.master):
                if not messagebox.askyesno("SubHub", "Restore without the keys?", parent=self.master):
                    return
            else:
                dlg = PasswordDialog(self.master, "Backup password",
                                     f"This backup ({data.get('created', '?')}) has encrypted keys. "
                                     "Type its password. Cancel = restore without the keys.", confirm=False)
                self.master.wait_window(dlg)
                password = dlg.result
        n = len(data["settings"].get("services") or [])
        if not messagebox.askyesno(
                "SubHub restore", f"Restore {n} services, preferences, glossary and series memory "
                f"from {Path(path).name}?\n\nThe current settings are copied first to "
                "data\\settings_backup.", parent=self.master):
            return
        try:
            snap = backupmod.snapshot(cfgmod.SCRIPT_DIR / "data", cfgmod.CONFIG_PATH)
            new_cfg, notes = backupmod.restore(self.cfg, data, cfgmod.SCRIPT_DIR / "data", password)
        except (backupmod.BackupError, cfgmod.ConfigError, OSError) as e:
            messagebox.showerror("SubHub", f"Could not restore: {e}", parent=self.master)
            return
        finally:
            password = None
        self.cfg = new_cfg
        self.refresh()
        if self.save():
            self.status.config(text="Restored: " + "; ".join(notes) + f". Old settings: {snap.name}. "
                               "Close and open the SubHub window in VLC.")

    def save(self) -> bool:
        problems = []
        for svc in self.cfg["services"]:
            if svc.get("enabled", True):
                errs = cfgmod.validate_service(svc)
                if errs:
                    problems.append(f"{svc['name']}: {errs[0]}")
        if problems and not messagebox.askyesno(
                "SubHub", "Some enabled services have problems:\n\n• " + "\n• ".join(problems) +
                "\n\nSave anyway?", parent=self.master):
            return False
        try:
            cfgmod.save(self.cfg)
        except (cfgmod.ConfigError, OSError) as e:
            messagebox.showerror("SubHub", f"Could not save: {e}", parent=self.master)
            return False
        self.dirty = False
        self.status.config(text="Saved. VLC uses the new settings in the next search.")
        return True

    def delete_env(self):
        if not messagebox.askyesno("SubHub", "Delete the .env file? Your keys stay encrypted in "
                                   "services.json.", parent=self.master):
            return
        if self.dirty and not self.save():
            return
        try:
            cfgmod.ENV_PATH.unlink()
        except OSError as e:
            messagebox.showerror("SubHub", f"Could not delete .env: {e}", parent=self.master)
            return
        for w in self.banner.winfo_children():
            w.destroy()
        self.status.config(text=".env was deleted.")

    def close(self):
        if self.dirty:
            ans = messagebox.askyesnocancel("SubHub", "Save the changes?", parent=self.master)
            if ans is None or (ans and not self.save()):
                return
        self.master.destroy()


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if sys.platform == "win32" else "clam")
    except tk.TclError:
        pass
    SettingsApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
