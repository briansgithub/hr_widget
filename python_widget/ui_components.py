"""Reusable dark-themed Tkinter components for the Windows HR widget."""

from __future__ import annotations

import tkinter as tk

from discord_guilds import is_valid_guild_id


class ModernSlider(tk.Frame):
    """Sleek horizontal integer slider bound to a ``tk.IntVar``."""

    def __init__(
        self,
        parent,
        *,
        variable: tk.IntVar,
        label: str,
        from_: int,
        to: int,
        colors: dict[str, str],
        value_formatter=None,
        accent_color: str | None = None,
        show_ticks: bool = False,
    ):
        self._colors = colors
        self._variable = variable
        self._from = int(from_)
        self._to = int(to)
        self._value_formatter = value_formatter or (lambda v: str(v))
        self._accent_color = accent_color or colors.get("accent", "#5EA1FF")
        self._show_ticks = bool(show_ticks)
        self._dimmed = False
        self._hovered = False
        self._dragging = False
        self._trace_id = None

        bg = colors["surface"]
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0)

        header = tk.Frame(self, bg=bg, highlightthickness=0, bd=0)
        header.pack(fill="x", padx=2, pady=(2, 0))

        self._label_widget = tk.Label(
            header,
            text=label,
            bg=bg,
            fg=colors["secondary"],
            font=("Segoe UI", 8),
            anchor="w",
        )
        self._label_widget.pack(side="left")

        self._value_widget = tk.Label(
            header,
            text="",
            bg=bg,
            fg=colors["text"],
            font=("Segoe UI", 8, "bold"),
            anchor="e",
        )
        self._value_widget.pack(side="right")

        self._track = tk.Canvas(
            self,
            bg=bg,
            height=24,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            takefocus=True,
        )
        self._track.pack(fill="x", expand=True, padx=2, pady=(0, 2))

        self._track.bind("<Configure>", lambda _e: self._redraw())
        self._track.bind("<ButtonPress-1>", self._on_press)
        self._track.bind("<B1-Motion>", self._on_drag)
        self._track.bind("<ButtonRelease-1>", self._on_release)
        self._track.bind("<Enter>", self._on_enter)
        self._track.bind("<Leave>", self._on_leave)
        self._track.bind("<Left>", lambda _e: self._step(-1))
        self._track.bind("<Right>", lambda _e: self._step(1))

        self._trace_id = self._variable.trace_add("write", self._on_var_changed)
        self.bind("<Destroy>", self._on_destroy)
        self._sync_value_label()

    def set_dimmed(self, dimmed: bool) -> None:
        dimmed_bool = bool(dimmed)
        if self._dimmed == dimmed_bool:
            return
        self._dimmed = dimmed_bool
        fg = self._colors["muted"] if self._dimmed else self._colors["secondary"]
        val_fg = self._colors["secondary"] if self._dimmed else self._colors["text"]
        self._label_widget.config(fg=fg)
        self._value_widget.config(fg=val_fg)
        self._redraw()

    def _on_destroy(self, event) -> None:
        if event.widget is self and self._trace_id is not None:
            try:
                self._variable.trace_remove("write", self._trace_id)
            except Exception:
                pass
            self._trace_id = None

    def _on_var_changed(self, *_args) -> None:
        self._sync_value_label()
        self._redraw()

    def _clamped_value(self) -> int:
        try:
            value = int(self._variable.get())
        except Exception:
            value = self._from
        return max(self._from, min(self._to, value))

    def _sync_value_label(self) -> None:
        self._value_widget.config(text=self._value_formatter(self._clamped_value()))

    def _step(self, delta: int) -> None:
        new_val = max(self._from, min(self._to, self._clamped_value() + delta))
        if new_val != self._clamped_value():
            self._variable.set(new_val)

    def _x_to_value(self, x: float) -> int:
        width = max(1, self._track.winfo_width())
        pad = 10
        usable = max(1, width - (2 * pad))
        ratio = max(0.0, min(1.0, (x - pad) / usable))
        span = self._to - self._from
        return self._from + round(ratio * span)

    def _on_press(self, event) -> None:
        self._dragging = True
        self._track.focus_set()
        self._variable.set(self._x_to_value(event.x))
        self._redraw()

    def _on_drag(self, event) -> None:
        if not self._dragging:
            return
        new_val = self._x_to_value(event.x)
        if new_val != self._clamped_value():
            self._variable.set(new_val)

    def _on_release(self, _event) -> None:
        self._dragging = False
        self._redraw()

    def _on_enter(self, _event) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _event) -> None:
        self._hovered = False
        self._redraw()

    def _redraw(self) -> None:
        canvas = self._track
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width <= 4 or height <= 4:
            return

        canvas.delete("all")
        pad = 10
        cy = height // 2
        left = pad
        right = max(left + 1, width - pad)
        span = max(1, self._to - self._from)
        ratio = (self._clamped_value() - self._from) / span
        thumb_x = left + (right - left) * ratio

        trough_color = self._colors["trough"]
        fill_color = self._colors["muted"] if self._dimmed else self._accent_color
        thumb_fill = self._colors["secondary"] if self._dimmed else self._colors["text"]
        thumb_outline = fill_color if (self._hovered or self._dragging) else self._colors["border"]

        # Track groove
        canvas.create_line(
            left, cy, right, cy,
            fill=trough_color,
            width=5,
            capstyle=tk.ROUND,
        )

        # Optional discrete tick marks for small ranges (e.g., brightness 0..4)
        if self._show_ticks and span <= 10:
            for step in range(span + 1):
                tx = left + (right - left) * (step / span)
                canvas.create_oval(
                    tx - 1.5, cy + 6, tx + 1.5, cy + 9,
                    fill=self._colors["border"],
                    outline="",
                )

        # Active fill
        if thumb_x > left + 1:
            canvas.create_line(
                left, cy, thumb_x, cy,
                fill=fill_color,
                width=5,
                capstyle=tk.ROUND,
            )

        # Circular thumb
        radius = 7 if (self._hovered or self._dragging) else 5.5
        canvas.create_oval(
            thumb_x - radius,
            cy - radius,
            thumb_x + radius,
            cy + radius,
            fill=thumb_fill,
            outline=thumb_outline,
            width=2 if (self._hovered or self._dragging) else 1,
        )


class DiscordServersDialog(tk.Toplevel):
    """Dark-themed window for toggling BPMsworth per Discord server."""

    def __init__(
        self,
        parent,
        *,
        guild_settings,
        colors: dict[str, str],
        is_discord_enabled_fn,
        on_toggle,
        on_set_all,
        on_remove_id,
        on_refresh,
        on_close=None,
    ):
        super().__init__(parent)
        self._guild_settings = guild_settings
        self._colors = colors
        self._is_discord_enabled_fn = is_discord_enabled_fn
        self._on_toggle = on_toggle
        self._on_set_all = on_set_all
        self._on_remove_id = on_remove_id
        self._on_refresh = on_refresh
        self._on_close = on_close
        self._status_message = ""
        self._loading = False

        self.title("BPMsworth — Discord Servers")
        self.configure(bg=colors["backdrop"])
        self.resizable(True, True)
        self.minsize(430, 420)
        self.geometry("480x520")
        self.transient(parent)
        try:
            self.attributes("-topmost", True)
        except Exception:
            pass

        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())

        self._build_ui()
        self.refresh_list()
        self._center_near_parent(parent)

    def _center_near_parent(self, parent) -> None:
        try:
            self.update_idletasks()
            pw = max(1, parent.winfo_width())
            ph = max(1, parent.winfo_height())
            px = parent.winfo_rootx()
            py = parent.winfo_rooty()
            w = self.winfo_width()
            h = self.winfo_height()
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            x = max(24, min(sw - w - 24, px + (pw - w) // 2))
            y = max(24, min(sh - h - 48, py + (ph - h) // 2))
            self.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass

    def _make_button(self, parent, text, command, *, primary=False, subtle=False, padx=10, pady=4):
        c = self._colors
        if primary:
            bg = c["selected"]
            fg = c["selected_text"]
            hover = c["selected_hover"]
        elif subtle:
            bg = c["surface"]
            fg = c["secondary"]
            hover = c["control_hover"]
        else:
            bg = c["control"]
            fg = c["text"]
            hover = c["control_hover"]

        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=c["text"],
            font=("Segoe UI", 9, "bold" if primary else "normal"),
            padx=padx,
            pady=pady,
            bd=0,
            relief="flat",
            overrelief="flat",
            cursor="hand2",
            highlightthickness=0,
        )
        btn.bind("<Enter>", lambda _e: btn.config(bg=hover))
        btn.bind("<Leave>", lambda _e: btn.config(bg=bg))
        return btn

    def _build_ui(self) -> None:
        c = self._colors

        # Header
        header = tk.Frame(self, bg=c["backdrop"], padx=18, pady=14)
        header.pack(fill="x")

        title_row = tk.Frame(header, bg=c["backdrop"])
        title_row.pack(fill="x")

        tk.Label(
            title_row,
            text="Discord servers",
            bg=c["backdrop"],
            fg=c["text"],
            font=("Segoe UI", 14, "bold"),
            anchor="w",
        ).pack(side="left")

        self._count_badge = tk.Label(
            title_row,
            text="",
            bg=c["discord_subtle"],
            fg=c["text"],
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=3,
        )
        self._count_badge.pack(side="right")

        tk.Label(
            header,
            text=(
                "Turn a server on to show your live BPM as BPMsworth's nickname there. "
                "Turning a server off keeps the nickname as BPMsworth."
            ),
            bg=c["backdrop"],
            fg=c["secondary"],
            font=("Segoe UI", 9),
            justify="left",
            wraplength=435,
            anchor="w",
        ).pack(fill="x", pady=(6, 0))

        # Toolbar (filter + bulk actions)
        toolbar = tk.Frame(self, bg=c["backdrop"], padx=18, pady=0)
        toolbar.pack(fill="x", pady=(0, 10))

        self._search_var = tk.StringVar(value="")

        search_frame = tk.Frame(
            toolbar,
            bg=c["control"],
            highlightthickness=1,
            highlightbackground=c["border"],
            highlightcolor=c["accent"],
        )
        search_frame.pack(side="left", fill="x", expand=True, padx=(0, 8))

        tk.Label(
            search_frame,
            text="⌕",
            bg=c["control"],
            fg=c["muted"],
            font=("Segoe UI", 10),
            padx=6,
        ).pack(side="left")

        self._search_entry = tk.Entry(
            search_frame,
            textvariable=self._search_var,
            bg=c["control"],
            fg=c["text"],
            insertbackground=c["text"],
            font=("Segoe UI", 9),
            bd=0,
            relief="flat",
        )
        self._search_entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        self._set_search_placeholder()
        self._search_var.trace_add("write", lambda *_a: self.refresh_list())
        self._search_entry.bind("<FocusIn>", self._clear_search_placeholder)
        self._search_entry.bind("<FocusOut>", self._restore_search_placeholder)

        self._enable_all_btn = self._make_button(
            toolbar, "All on", lambda: self._handle_set_all(True), padx=8, pady=4
        )
        self._enable_all_btn.pack(side="left", padx=(0, 4))

        self._disable_all_btn = self._make_button(
            toolbar, "All off", lambda: self._handle_set_all(False), padx=8, pady=4
        )
        self._disable_all_btn.pack(side="left", padx=(0, 4))

        self._refresh_btn = self._make_button(
            toolbar, "↻", self._handle_refresh, padx=8, pady=4
        )
        self._refresh_btn.pack(side="left")

        # Status banner (shown during loading or errors)
        self._status_label = tk.Label(
            self,
            text="",
            bg=c["surface"],
            fg=c["secondary"],
            font=("Segoe UI", 8),
            anchor="w",
            padx=12,
            pady=6,
            wraplength=430,
            justify="left",
        )

        # Scrollable list area
        list_outer = tk.Frame(
            self,
            bg=c["backdrop"],
            padx=18,
            pady=0,
        )
        list_outer.pack(fill="both", expand=True)

        self._list_canvas = tk.Canvas(
            list_outer,
            bg=c["backdrop"],
            highlightthickness=0,
            bd=0,
        )
        self._scrollbar_visible = False
        self._scrollbar = self._create_dark_scrollbar(list_outer)
        self._list_canvas.configure(yscrollcommand=self._on_list_yscroll)

        self._list_canvas.pack(side="left", fill="both", expand=True)

        self._rows_frame = tk.Frame(self._list_canvas, bg=c["backdrop"])
        self._rows_window = self._list_canvas.create_window(
            (0, 0),
            window=self._rows_frame,
            anchor="nw",
        )

        self._rows_frame.bind("<Configure>", self._on_rows_configure)
        self._list_canvas.bind("<Configure>", self._on_canvas_configure)
        self._list_canvas.bind("<MouseWheel>", self._on_mousewheel)
        self._rows_frame.bind("<MouseWheel>", self._on_mousewheel)

        # Footer: manual server ID add + Done button
        footer = tk.Frame(self, bg=c["surface"], padx=18, pady=12)
        footer.pack(fill="x", side="bottom", pady=(10, 0))

        self._manual_id_var = tk.StringVar(value="")
        manual_wrap = tk.Frame(
            footer,
            bg=c["control"],
            highlightthickness=1,
            highlightbackground=c["border"],
            highlightcolor=c["accent"],
        )
        manual_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self._manual_entry = tk.Entry(
            manual_wrap,
            textvariable=self._manual_id_var,
            bg=c["control"],
            fg=c["text"],
            insertbackground=c["text"],
            font=("Segoe UI", 9),
            bd=0,
            relief="flat",
        )
        self._manual_entry.pack(fill="x", expand=True, ipady=4, padx=8)
        self._manual_entry.bind("<Return>", lambda _e: self._handle_add_manual_id())
        self._set_manual_placeholder()
        self._manual_entry.bind("<FocusIn>", self._clear_manual_placeholder)
        self._manual_entry.bind("<FocusOut>", self._restore_manual_placeholder)

        self._add_id_btn = self._make_button(
            footer, "Add ID", self._handle_add_manual_id, padx=10, pady=4
        )
        self._add_id_btn.pack(side="left", padx=(0, 8))

        self._done_btn = self._make_button(
            footer, "Done", self.close, primary=True, padx=14, pady=4
        )
        self._done_btn.pack(side="right")

    def _create_dark_scrollbar(self, parent):
        from tkinter import ttk

        c = self._colors
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style_name = "HRDark.Vertical.TScrollbar"
        style.configure(
            style_name,
            background=c["control_hover"],
            troughcolor=c["backdrop"],
            bordercolor=c["backdrop"],
            lightcolor=c["control_hover"],
            darkcolor=c["control_hover"],
            arrowcolor=c["secondary"],
            gripcount=0,
            width=10,
        )
        style.map(
            style_name,
            background=[("active", c["selected_border"]), ("pressed", c["accent"])],
        )
        return ttk.Scrollbar(
            parent,
            orient="vertical",
            command=self._list_canvas.yview,
            style=style_name,
        )

    def _on_rows_configure(self, _event=None) -> None:
        self._list_canvas.configure(scrollregion=self._list_canvas.bbox("all"))
        self._sync_scrollbar_visibility()

    def _on_canvas_configure(self, event) -> None:
        self._list_canvas.itemconfigure(self._rows_window, width=event.width)
        self._sync_scrollbar_visibility()

    def _on_list_yscroll(self, first, last) -> None:
        self._scrollbar.set(first, last)
        self._sync_scrollbar_visibility(float(first), float(last))

    def _sync_scrollbar_visibility(self, first=None, last=None) -> None:
        if first is None or last is None:
            first, last = self._list_canvas.yview()
        needs_scroll = (last - first) < 0.999
        if needs_scroll and not self._scrollbar_visible:
            self._scrollbar.pack(side="right", fill="y", padx=(6, 0))
            self._scrollbar_visible = True
        elif not needs_scroll and self._scrollbar_visible:
            self._scrollbar.pack_forget()
            self._scrollbar_visible = False

    def _set_search_placeholder(self) -> None:
        self._search_has_placeholder = True
        self._search_entry.config(fg=self._colors["muted"])
        self._search_var.set("Filter servers…")

    def _clear_search_placeholder(self, _event=None) -> None:
        if getattr(self, "_search_has_placeholder", False):
            self._search_has_placeholder = False
            self._search_entry.config(fg=self._colors["text"])
            self._search_var.set("")

    def _restore_search_placeholder(self, _event=None) -> None:
        if not self._search_var.get().strip():
            self._set_search_placeholder()

    def _set_manual_placeholder(self) -> None:
        self._manual_has_placeholder = True
        self._manual_entry.config(fg=self._colors["muted"])
        self._manual_id_var.set("Add server ID manually…")

    def _clear_manual_placeholder(self, _event=None) -> None:
        if getattr(self, "_manual_has_placeholder", False):
            self._manual_has_placeholder = False
            self._manual_entry.config(fg=self._colors["text"])
            self._manual_id_var.set("")

    def _restore_manual_placeholder(self, _event=None) -> None:
        if not self._manual_id_var.get().strip():
            self._set_manual_placeholder()

    def _on_mousewheel(self, event) -> None:
        delta = -1 if event.delta > 0 else 1
        self._list_canvas.yview_scroll(delta, "units")

    def set_status(self, message: str, *, loading: bool = False) -> None:
        self._status_message = message
        self._loading = loading
        if not self.winfo_exists():
            return
        if message:
            self._status_label.config(text=message)
            self._status_label.pack(fill="x", padx=18, pady=(0, 8), before=self._list_canvas.master)
        else:
            self._status_label.pack_forget()
        self._refresh_btn.config(state=tk.DISABLED if loading else tk.NORMAL)

    def _handle_refresh(self) -> None:
        if self._on_refresh:
            self._on_refresh()

    def _handle_set_all(self, enabled: bool) -> None:
        if self._on_set_all:
            self._on_set_all(enabled)
        self.refresh_list()

    def _handle_toggle(self, guild_id: str, new_enabled: bool) -> None:
        if self._on_toggle:
            self._on_toggle(guild_id, new_enabled)
        self.refresh_list()

    def _handle_remove(self, guild_id: str) -> None:
        if self._on_remove_id:
            self._on_remove_id(guild_id)
        self.refresh_list()

    def _handle_add_manual_id(self) -> None:
        if getattr(self, "_manual_has_placeholder", False):
            return
        raw = self._manual_id_var.get().strip()
        if not is_valid_guild_id(raw):
            self.set_status("Enter a valid Discord server ID (15–22 digits).", loading=False)
            return
        self.set_status("", loading=False)
        self._manual_id_var.set("")
        if self._on_toggle:
            self._on_toggle(raw, True)
        self.refresh_list()

    def refresh_list(self) -> None:
        if not self.winfo_exists() or not hasattr(self, "_rows_frame"):
            return
        c = self._colors
        entries = self._guild_settings.list_entries()
        enabled_count, total_known = self._guild_settings.summary_counts()
        if total_known is not None:
            self._count_badge.config(text=f"{enabled_count} / {total_known} enabled")
        elif self._guild_settings.configured:
            self._count_badge.config(text=f"{enabled_count} saved")
        else:
            self._count_badge.config(text="All servers")

        if getattr(self, "_search_has_placeholder", False):
            query = ""
        else:
            query = self._search_var.get().strip().casefold()
        if query:
            filtered = [
                entry for entry in entries
                if query in entry.name.casefold() or query in entry.id
            ]
        else:
            filtered = entries

        for child in self._rows_frame.winfo_children():
            child.destroy()

        if not filtered:
            if query:
                empty_msg = f"No servers match “{self._search_var.get().strip()}”."
            elif self._loading:
                empty_msg = "Loading servers from Discord…"
            elif self._is_discord_enabled_fn():
                empty_msg = (
                    "Connected, but no servers have loaded yet.\n"
                    "Click ↻ to refresh or verify BPMsworth has been invited to your servers."
                )
            else:
                empty_msg = (
                    "No servers loaded yet.\n"
                    "Click ↻ to fetch BPMsworth's servers, turn on Discord bot, "
                    "or add a server ID below."
                )
            tk.Label(
                self._rows_frame,
                text=empty_msg,
                bg=c["surface"],
                fg=c["secondary"],
                font=("Segoe UI", 9),
                justify="center",
                wraplength=390,
                padx=16,
                pady=24,
            ).pack(fill="x", pady=6)
            return

        for entry in filtered:
            self._build_row(entry)

    def _build_row(self, entry) -> None:
        c = self._colors
        row = tk.Frame(
            self._rows_frame,
            bg=c["surface"],
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=c["selected_border"] if entry.enabled else c["border"],
        )
        row.pack(fill="x", pady=(0, 6))
        row.bind("<MouseWheel>", self._on_mousewheel)

        left = tk.Frame(row, bg=c["surface"])
        left.pack(side="left", fill="both", expand=True, padx=(0, 10))
        left.bind("<MouseWheel>", self._on_mousewheel)

        name_lbl = tk.Label(
            left,
            text=entry.name,
            bg=c["surface"],
            fg=c["text"],
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        name_lbl.pack(fill="x")
        name_lbl.bind("<MouseWheel>", self._on_mousewheel)

        hint_text = (
            "Nickname shows live BPM"
            if entry.enabled
            else "Nickname stays BPMsworth"
        )
        if not entry.discovered:
            hint_text = f"{hint_text} · saved ID (not fetched yet)"
        else:
            hint_text = f"{hint_text} · {entry.id}"

        hint_lbl = tk.Label(
            left,
            text=hint_text,
            bg=c["surface"],
            fg=c["accent"] if entry.enabled else c["muted"],
            font=("Segoe UI", 8),
            anchor="w",
        )
        hint_lbl.pack(fill="x", pady=(2, 0))
        hint_lbl.bind("<MouseWheel>", self._on_mousewheel)

        right = tk.Frame(row, bg=c["surface"])
        right.pack(side="right")

        if not entry.discovered:
            rem_btn = tk.Button(
                right,
                text="×",
                command=lambda gid=entry.id: self._handle_remove(gid),
                bg=c["exit"],
                fg=c["exit_text"],
                activebackground=c["exit_hover"],
                activeforeground=c["text"],
                font=("Segoe UI", 9, "bold"),
                padx=6,
                pady=3,
                bd=0,
                relief="flat",
                cursor="hand2",
            )
            rem_btn.pack(side="left", padx=(0, 6))

        btn_bg = c["selected"] if entry.enabled else c["control"]
        btn_hover = c["selected_hover"] if entry.enabled else c["control_hover"]
        btn_fg = c["selected_text"] if entry.enabled else c["secondary"]
        btn_text = "● ON" if entry.enabled else "○ OFF"

        toggle_btn = tk.Button(
            right,
            text=btn_text,
            width=7,
            command=lambda gid=entry.id, nxt=(not entry.enabled): self._handle_toggle(gid, nxt),
            bg=btn_bg,
            fg=btn_fg,
            activebackground=btn_hover,
            activeforeground=c["text"],
            font=("Segoe UI", 9, "bold" if entry.enabled else "normal"),
            padx=8,
            pady=4,
            bd=0,
            relief="flat",
            overrelief="flat",
            cursor="hand2",
            highlightthickness=0,
        )
        toggle_btn.pack(side="left")
        toggle_btn.bind("<Enter>", lambda _e, b=toggle_btn, h=btn_hover: b.config(bg=h))
        toggle_btn.bind("<Leave>", lambda _e, b=toggle_btn, bg=btn_bg: b.config(bg=bg))

    def close(self) -> None:
        on_close = self._on_close
        self._on_close = None
        try:
            self.destroy()
        finally:
            if on_close:
                on_close()
