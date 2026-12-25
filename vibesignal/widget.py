"""Always-on-top floating panel (Tkinter, standard library) over the store.

A small borderless window that stays on top and shows active sessions grouped by project and agent,
blocked first, refreshed about once a second. It is the desktop-GUI
sibling of panel.py (the terminal table) and the future physical light: all
three read the same store through resolve_per_session(), so this adds a
renderer without touching the hook layer.

Run with:
  Windows:        pythonw -m vibesignal widget    (no console window)
  macOS / Linux:  vibesignal widget &        (background the GUI)

Drag by the header; right-click to quit. On macOS, Control-click works too
because some Tk builds report the right mouse button as Button-2 rather than
Button-3, and Control-click is the historical single-button right-click chord.
"""
from __future__ import annotations

import sys
import time
import tkinter as tk
import tkinter.font as tkfont

from . import codex_questions, quota, resolve
from .panel import _fmt_age


_AGENT_COLORS = {"cc": "#a24519", "gpt": "#006c60", "agy": "#2259ae", "gk": "#7442a2"}


_AGENT_KEYS = {"claude": "cc", "codex": "gpt", "antigravity": "agy", "gemini": "agy", "grok": "gk"}


def agent_color(name: str) -> str:
    key = name.casefold()
    return _AGENT_COLORS.get(_AGENT_KEYS.get(key, key), _DIM)


def _font_family() -> str:
    """Per-platform UI font family.

    Tk silently substitutes when a family is missing, but the substitute is
    often a poor visual match (Times on macOS, Courier on bare X). Naming the
    platform-native family up front keeps the panel legible without forcing a
    runtime font-list scan.
    """
    if sys.platform == "darwin":
        return "Helvetica Neue"  # ships with every macOS; SF Pro is unreliable via Tk
    if sys.platform == "win32":
        return "Segoe UI"
    return "DejaVu Sans"

# Soft light theme. A left accent bar per row carries the state color.
HEX = {
    "blocked": "#dc2626",  # red (needs you now)
    "done": "#2563eb",     # blue
    "working": "#16a34a",  # green
    "error": "#9333ea",    # violet (manual failure)
    "idle": "#9ca3af",     # grey
}
_BORDER = "#c9ced8"
_BG = "#e9ecf1"      # soft cool grey card (calmer than stark white)
_FG = "#272b31"
_DIM = "#6b7280"
_DIMMER = "#959ba4"
_RULE = "#d6dae1"
_HEADER = "#2b3038"

# When a session needs you, the whole panel goes red (violet for a manual error),
# not just one row, so a blocked session is unmissable across several windows. Other
# states keep the calm grey chrome.
_CALM = {"frame": _BORDER, "header_bg": _BG, "header_fg": _HEADER, "wash": _BG, "alarm": False}


def _palette(agg: str) -> dict:
    if agg == "blocked":
        return {"frame": "#dc2626", "header_bg": "#dc2626", "header_fg": "#ffffff",
                "wash": "#fdecec", "alarm": True}
    if agg == "error":
        return {"frame": "#9333ea", "header_bg": "#9333ea", "header_fg": "#ffffff",
                "wash": "#f5ecfd", "alarm": True}
    return _CALM


def glyph(state: str) -> str:
    """Filled dot for live states, hollow for idle (used in the header)."""
    return "○" if state == "idle" else "●"


_QUOTA_COLORS = {"low": "#b45309", "critical": "#c51b24"}


def session_rows(rows, expanded):
    """Group only working sessions whose directory identity is known."""
    groups = {}
    ordered = []
    for row in rows:
        project_id = row.get("project_id")
        if row["state"] != "working" or not project_id:
            ordered.append((None, [row]))
            continue
        key = (str(project_id), str(row["project"]), str(row["agent"]))
        if key not in groups:
            groups[key] = []
            ordered.append((key, groups[key]))
        groups[key].append(row)

    expanded.intersection_update(k for k, group in groups.items() if len(group) > 1)
    for key, group in ordered:
        if len(group) == 1:
            yield group[0], None, 1
        elif key in expanded:
            for member in group:
                yield member, key, len(group)
        else:
            yield max(group, key=lambda r: r["ts"]), key, len(group)


def row_fields(row: dict, now: float):
    """Pure helper: (glyph, project, agent, state, age) display strings."""
    state = row.get("state", "idle")
    age = _fmt_age(now - row.get("ts", now))
    if state == "working":
        age = f"last {age}"
    project = str(row.get("project") or "?")[:18]
    agent = str(row.get("agent") or "?")[:7]
    return glyph(state), project, agent, state, age


def _macos_all_spaces_behavior():
    """The NSWindow collectionBehavior mask that makes the panel appear on every
    Space, or None without pyobjc. CanJoinAllSpaces only -- deliberately NOT
    FullScreenAuxiliary, so the panel follows you across normal Spaces but does
    not overlay a full-screen app (Keynote, video, a full-screen terminal Space),
    which would have no in-app way to dismiss it."""
    try:
        from AppKit import NSWindowCollectionBehaviorCanJoinAllSpaces
        return NSWindowCollectionBehaviorCanJoinAllSpaces
    except Exception:
        return None


class Widget:
    def __init__(self, interval_ms: int = 1000):
        self.interval_ms = interval_ms
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.97)
        except tk.TclError:
            pass
        # The root acts as a 1px border so the panel reads on a light desktop.
        self.root.configure(bg=_BORDER)
        self.card = tk.Frame(self.root, bg=_BG)
        self.card.pack(fill="both", expand=True, padx=1, pady=1)

        fam = _font_family()
        self._f_title = tkfont.Font(family=fam, size=12, weight="bold")
        self._f_proj = tkfont.Font(family=fam, size=12)
        self._f_dim = tkfont.Font(family=fam, size=11)
        self._f_quota = tkfont.nametofont("TkFixedFont").copy()
        self._f_quota.configure(size=12)
        self._f_agent = self._f_quota.copy()
        self._f_agent.configure(weight="bold")
        self._f_dot = tkfont.Font(family=fam, size=13)

        self.header = tk.Frame(self.card, bg=_BG)
        self.header.pack(fill="x", padx=11, pady=(5, 4))
        self._agg_dot = tk.Label(self.header, text="●", bg=_BG, fg=_DIMMER, font=self._f_dot)
        self._agg_dot.pack(side="left")
        self._title = tk.Label(self.header, text=" vibesignal", bg=_BG, fg=_HEADER,
                               font=self._f_title)
        self._title.pack(side="left")
        self._count = tk.Label(self.header, text="", bg=_BG, fg=_DIMMER, font=self._f_dim)
        self._count.pack(side="right")

        self._rule = tk.Frame(self.card, bg=_RULE, height=1)
        self._rule.pack(fill="x", padx=11)

        self.body = tk.Frame(self.card, bg=_BG)
        self.body.pack(fill="both", expand=True, padx=(8, 12), pady=(5, 8))
        self.body.grid_columnconfigure(0, minsize=4)              # accent bar
        self.body.grid_columnconfigure(1, minsize=118, weight=1)  # project
        self.body.grid_columnconfigure(2, minsize=46)             # agent
        self.body.grid_columnconfigure(3, minsize=54)             # state
        self.body.grid_columnconfigure(4, minsize=40)             # age

        for w in (self.header, self._agg_dot, self._title, self._count):
            w.bind("<Button-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
        self.root.bind("<Button-3>", self._menu)
        if sys.platform == "darwin":
            self.root.bind("<Button-2>", self._menu)
            self.root.bind("<Control-Button-1>", self._menu)

        self._cells: list[tk.Widget] = []
        self._drag = (0, 0)
        self._meter = quota.Quota()
        self._expanded = set()
        self._layout = None
        self._dragged = False
        self._dismissed_at = float("-inf")
        self._tick()
        self.root.after(60, self._reposition)

    def _click_dismiss(self, event):
        # The first click can move another question under the pointer.
        if time.monotonic() - self._dismissed_at < 0.5:
            return
        self._dismiss_question(event.widget.question_token)
        self._dismissed_at = time.monotonic()

    def _dismiss_question(self, token):
        codex_questions.dismiss(token)
        self._render(resolve.resolve_per_session())

    def _menu(self, event):
        m = tk.Menu(self.root, tearoff=0)
        token = getattr(event.widget, "question_token", None)
        if token:
            m.add_command(label="Dismiss oldest question alert",
                          command=lambda: self._dismiss_question(token))
            m.add_separator()
        m.add_command(label="Quit panel", command=self.root.destroy)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _start_drag(self, event):
        self._drag = (event.x, event.y)

    def _on_drag(self, event):
        self._dragged = True
        x = self.root.winfo_x() + (event.x - self._drag[0])
        y = self.root.winfo_y() + (event.y - self._drag[1])
        self.root.geometry(f"+{x}+{y}")

    def _screen_workarea(self):
        """(left, top, right, bottom) of the desktop work area.

        Per-platform: Windows uses SystemParametersInfoW SPI_GETWORKAREA so the
        taskbar is excluded; macOS uses NSScreen.visibleFrame (via pyobjc, if
        installed) so the menu bar and Dock are excluded, falling back to a
        28/80 px heuristic when pyobjc is absent; other systems fall back to
        the full screen.
        """
        if sys.platform == "darwin":
            try:
                from AppKit import NSScreen  # pyobjc; best-effort
                screen = NSScreen.mainScreen()
                if screen is not None:
                    visible = screen.visibleFrame()
                    full = screen.frame()
                    # NSScreen uses bottom-left origin; Tk uses top-left. Flip Y
                    # against the screen's OWN top edge, not against full.size.height
                    # alone, so the math stays correct when mainScreen() resolves
                    # to a non-primary display (origin.y != 0 in a vertical
                    # multi-display layout).
                    screen_top = full.origin.y + full.size.height
                    left = int(visible.origin.x)
                    right = int(visible.origin.x + visible.size.width)
                    top = int(screen_top - (visible.origin.y + visible.size.height))
                    bottom = int(screen_top - visible.origin.y)
                    return left, top, right, bottom
            except Exception:
                pass
            # Heuristic without pyobjc: subtract the menu bar (~28) and a
            # bottom-Dock-sized strip (~80). Assumes a bottom Dock; a left or
            # right Dock will overlap the widget at the default x=14 origin.
            # Install pyobjc-framework-Cocoa for true Dock-aware placement.
            sh = self.root.winfo_screenheight()
            sw = self.root.winfo_screenwidth()
            return 0, 28, sw, sh - 80
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            # SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                return rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _reposition(self):
        self.root.update_idletasks()
        left, _top, _right, bottom = self._screen_workarea()
        height = self.root.winfo_height()
        self.root.geometry(f"+{left + 14}+{bottom - height - 12}")

    def _keep_on_top(self):
        """Re-assert always-on-top each tick, on macOS and Windows.

        A single startup -topmost does not hold for a borderless (overrideredirect)
        window on either OS. macOS Aqua drops it below other apps when they
        activate. On Windows another window that later becomes topmost sits above
        ours in the same topmost band, and re-setting Tk's -topmost to the value it
        already has is a no-op (Tk caches the attribute), so the window stays buried
        until something re-inserts it at the top of the band. Both are fixed by
        re-asserting every tick. Linux window managers hold the startup -topmost, so
        nothing is needed there and a per-tick re-raise would be needless z-order
        churn.

        macOS pins the native NSWindow floating level via pyobjc when present, else
        the stdlib -topmost + lift() re-raise. Windows re-pins HWND_TOPMOST via
        SetWindowPos, else the same stdlib fallback.
        """
        if sys.platform == "darwin":
            if self._macos_float_level():
                return
            self._topmost_reassert_tk()
        elif sys.platform == "win32":
            if self._windows_pin_topmost():
                return
            self._topmost_reassert_tk()

    def _topmost_reassert_tk(self):
        """Stdlib always-on-top re-assert: set -topmost and lift above siblings.

        The shared fallback for macOS without pyobjc and for Windows if the native
        SetWindowPos pin is somehow unavailable. On Windows this is weaker than the
        pin (lift() restacks with HWND_TOP, not HWND_TOPMOST), so it is a last
        resort there, not the primary path.
        """
        try:
            self.root.attributes("-topmost", True)
            self.root.lift()
        except tk.TclError:
            pass

    def _windows_pin_topmost(self) -> bool:
        """Re-pin the window to the top of the Windows topmost band via SetWindowPos,
        without stealing focus. Returns True on success, False to let the caller fall
        back to the Tk re-assert -- and False on any non-Windows box (ctypes.windll
        is absent there), so the method is safe to call on every platform.

        Why raw SetWindowPos and not Tk's -topmost: once another window becomes
        topmost after us it sits above ours, and re-setting -topmost to True (its
        current value) is a Tk no-op, so it never restacks. SetWindowPos with
        HWND_TOPMOST re-inserts us at the top of the band unconditionally.
        SWP_NOACTIVATE keeps input focus where it is, so the panel never grabs your
        keystrokes. GetAncestor(GA_ROOT) resolves the real top-level HWND in case Tk
        wrapped the content window, and argtypes are pinned so a 64-bit HWND is not
        truncated to 32 bits.
        """
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            user32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.UINT,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            GA_ROOT = 2
            hwnd = user32.GetAncestor(self.root.winfo_id(), GA_ROOT) or self.root.winfo_id()
            HWND_TOPMOST = wintypes.HWND(-1)
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOACTIVATE = 0x0010
            ok = user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE,
            )
            return bool(ok)
        except Exception:
            return False

    def _macos_float_level(self) -> bool:
        """Pin the native NSWindow to a floating level so the panel stays above
        normal windows and follows you across Spaces. Returns True if pyobjc was
        available and the level was set, False otherwise (the caller then uses the
        stdlib -topmost + lift() fallback). Install the ``macos`` extra for this
        path."""
        try:
            from AppKit import NSApplication, NSFloatingWindowLevel
        except Exception:
            return False
        behavior = _macos_all_spaces_behavior()
        try:
            for win in NSApplication.sharedApplication().windows():
                win.setLevel_(NSFloatingWindowLevel)
                if behavior is not None:
                    win.setCollectionBehavior_(behavior)
            return True
        except Exception:
            return False

    def _tick(self):
        self._render(resolve.resolve_per_session())
        self._keep_on_top()
        self.root.after(self.interval_ms, self._tick)

    def _toggle(self, event, key, rows):
        if sys.platform == "darwin" and event.state & 0x4:
            return
        self._expanded.symmetric_difference_update({key})
        self._render(rows)

    def _render(self, rows):
        agg = resolve.aggregate([row["state"] for row in rows])
        now = time.time()

        pal = _palette(agg)
        wash, hbg = pal["wash"], pal["header_bg"]

        # Whole-panel alarm: the frame and header go red (violet for error) and the
        # body is tinted, so a blocked session is visible without reading any row.
        self.root.configure(bg=pal["frame"])
        self.card.configure(bg=wash)
        self.card.pack_configure(padx=(3 if pal["alarm"] else 1),
                                 pady=(3 if pal["alarm"] else 1))
        self.body.configure(bg=wash)
        self.header.configure(bg=hbg)
        self._rule.configure(bg=(hbg if pal["alarm"] else _RULE))
        self._title.configure(bg=hbg, fg=pal["header_fg"])
        self._agg_dot.configure(bg=hbg, fg=("#ffffff" if pal["alarm"] else HEX.get(agg, _DIMMER)))
        self._count.configure(text=(f"{len(rows)}" if rows else ""), bg=hbg,
                              fg=("#ffffff" if pal["alarm"] else _DIMMER))

        for w in self._cells:
            w.destroy()
        self._cells = []

        visible = list(session_rows(rows, self._expanded))
        if not rows:
            lbl = tk.Label(self.body, text="no active sessions", bg=wash, fg=_DIM,
                           font=self._f_dim, anchor="w")
            lbl.grid(row=0, column=1, columnspan=4, sticky="w", pady=2)
            self._cells.append(lbl)
        else:
            for i, (r, group, count) in enumerate(visible):
                _g, project, agent, state, age = row_fields(r, now)
                if group:
                    if group in self._expanded:
                        project = f"▾ {project} · {str(r['session'])[-6:]}"
                    else:
                        project = f"▸ {project} ×{count}"
                color = HEX.get(state, _FG)
                name_color = agent_color(str(r.get("agent") or ""))
                bar = tk.Frame(self.body, bg=color)
                bar.grid(row=i, column=0, sticky="nsew", padx=(0, 9), pady=2)
                cells = [
                    bar,
                    tk.Label(self.body, text=project, bg=wash, fg=_FG, font=self._f_proj, anchor="w"),
                    tk.Label(self.body, text=agent, bg=wash, fg=name_color, font=self._f_dim, anchor="w"),
                    tk.Label(self.body, text=state, bg=wash, fg=color, font=self._f_dim, anchor="w"),
                    tk.Label(self.body, text=age, bg=wash, fg=_DIMMER, font=self._f_dim, anchor="e"),
                ]
                cells[1].grid(row=i, column=1, sticky="ew", pady=1)
                cells[2].grid(row=i, column=2, sticky="ew", padx=(8, 0), pady=1)
                cells[3].grid(row=i, column=3, sticky="ew", padx=(8, 0), pady=1)
                cells[4].grid(row=i, column=4, sticky="ew", padx=(8, 0), pady=1)
                if group:
                    for cell in cells:
                        cell.configure(cursor="hand2")
                        cell.bind("<Button-1>", lambda event, k=group: self._toggle(event, k, rows))
                if r.get("question_token"):
                    for cell in cells:
                        cell.question_token = r["question_token"]
                    cells[3].configure(text="blocked ×", cursor="hand2")
                    cells[3].bind("<Button-1>", self._click_dismiss)
                    if sys.platform == "darwin":
                        cells[3].bind("<Control-Button-1>", lambda e: self._menu(e) or "break")
                self._cells.extend(cells)

        reading = self._meter.poll()
        segments = reading.split(" | ") if reading else []
        if segments:
            footer = tk.Frame(self.body, bg=wash)
            footer.grid(row=max(1, len(visible)), column=1, columnspan=4,
                        sticky="ew", pady=(6, 0))
            self._cells.append(footer)
            footer.grid_columnconfigure(1, weight=1)
            tk.Frame(footer, height=1, bg=_RULE).grid(row=0, columnspan=3, sticky="ew", pady=(0, 4))
            for i, segment in enumerate(segments, 1):
                agent, _, details = segment.partition(" ")
                values, sep, age = details.partition(" @")
                tk.Label(footer, text=agent, font=self._f_agent, bg=wash,
                         fg=agent_color(agent)).grid(row=i, column=0, sticky="w")
                amounts = tk.Frame(footer, bg=wash)
                amounts.grid(row=i, column=1, sticky="w", padx=8)
                for part, severity in quota.warning_parts(values):
                    tk.Label(amounts, text=part, bg=wash, fg=_QUOTA_COLORS.get(severity, _FG),
                             font=self._f_agent if severity else self._f_quota,
                             padx=0, borderwidth=0).pack(side="left")
                tk.Label(footer, text=sep.strip() + age, font=self._f_dim, bg=wash,
                         fg=_DIM).grid(row=i, column=2, sticky="e")
        layout = (len(visible), len(segments))
        if layout != self._layout and not self._dragged:
            self._reposition()
        self._layout = layout

    def run(self):
        self.root.mainloop()


def main(interval_ms: int = 1000) -> int:
    Widget(interval_ms=interval_ms).run()
    return 0


if __name__ == "__main__":
    main()
