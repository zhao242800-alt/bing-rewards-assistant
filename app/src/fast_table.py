"""Lightweight high-FPS two-canvas table widget for Windows Tkinter.

Replaces multi-column ttk.Treeview where Tk 8.6's per-cell ttk layout
recalculation causes ~80-100ms/frame scroll stutter on Windows.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import Iterable


class FastRecordTable(ttk.Frame):
    """Scrollable multi-column table with sticky header and O(1) row selection."""

    def __init__(
        self,
        parent: tk.Misc,
        columns: list[tuple[str, str, int]],
        *,
        font: tuple[str, int] = ("Microsoft YaHei UI", 9),
        row_height: int = 26,
        header_height: int = 28,
        visible_rows: int = 16,
    ) -> None:
        super().__init__(parent)
        self._col_ids: list[str] = [c[0] for c in columns]
        self._col_labels: dict[str, str] = {c[0]: c[1] for c in columns}
        self._col_widths: dict[str, int] = {c[0]: max(32, int(c[2])) for c in columns}
        self._col_offsets: list[int] = []
        self._total_width: int = 0
        self._font_spec = font
        self._font_obj = tkfont.Font(root=self, family=font[0], size=font[1])
        self._cjk_px = max(8, int(self._font_obj.measure("汉")))
        self._ascii_px = max(4, int(self._font_obj.measure("0")))
        self._row_height = max(20, int(row_height))
        self._header_height = max(22, int(header_height))
        self._rows: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        self._tag_colors: dict[str, str] = {}
        self._selected_index: int | None = None
        self._hover_index: int | None = None
        self._sel_rect_id: int | None = None
        self._hover_rect_id: int | None = None
        self._drawn_width: int = 0
        self._recompute_offsets()

        self.rowconfigure(1, weight=1)
        self.columnconfigure(0, weight=1)

        border_frame = tk.Frame(self, bg="#D0D0D0", bd=0)
        border_frame.grid(row=0, column=0, rowspan=2, sticky="nsew")
        border_frame.rowconfigure(1, weight=1)
        border_frame.columnconfigure(0, weight=1)

        self._header_canvas = tk.Canvas(
            border_frame,
            height=self._header_height,
            bg="#F3F3F3",
            highlightthickness=0,
            bd=0,
        )
        self._header_canvas.grid(row=0, column=0, sticky="ew", padx=1, pady=(1, 0))

        self._body_canvas = tk.Canvas(
            border_frame,
            height=self._row_height * max(4, visible_rows),
            bg="#FFFFFF",
            highlightthickness=0,
            bd=0,
            takefocus=1,
        )
        self._body_canvas.grid(row=1, column=0, sticky="nsew", padx=1, pady=(0, 1))

        self._scroll_y = ttk.Scrollbar(self, orient="vertical", command=self._body_canvas.yview)
        self._scroll_x = ttk.Scrollbar(self, orient="horizontal", command=self._on_xview)
        self._body_canvas.configure(
            yscrollcommand=self._scroll_y.set,
            xscrollcommand=self._on_body_xscroll,
        )
        self._scroll_y.grid(row=0, column=1, rowspan=2, sticky="ns")
        self._scroll_x.grid(row=2, column=0, sticky="ew")

        self._draw_header()

        self._body_canvas.bind("<Configure>", self._on_body_configure, add="+")
        self._body_canvas.bind("<Button-1>", self._on_click, add="+")
        self._body_canvas.bind("<Motion>", self._on_motion, add="+")
        self._body_canvas.bind("<Leave>", self._on_leave, add="+")
        self._body_canvas.bind("<MouseWheel>", self._on_mousewheel, add="+")
        self._body_canvas.bind("<Shift-MouseWheel>", self._on_shift_mousewheel, add="+")
        self._header_canvas.bind("<MouseWheel>", self._on_mousewheel, add="+")
        self._header_canvas.bind("<Shift-MouseWheel>", self._on_shift_mousewheel, add="+")
        self._body_canvas.bind("<Up>", lambda _e: self._move_selection(-1), add="+")
        self._body_canvas.bind("<Down>", lambda _e: self._move_selection(1), add="+")
        self._body_canvas.bind("<Control-c>", self._copy_selected_row, add="+")

    # ---------- Treeview-compatible inspection helpers ----------

    def __getitem__(self, key: str):
        if key == "columns":
            return tuple(self._col_ids)
        return super().__getitem__(key)

    def column(self, col_id: str, option: str | None = None, **kwargs):
        if "width" in kwargs:
            self._col_widths[col_id] = max(32, int(kwargs["width"]))
            self._recompute_offsets()
            self._draw_header()
            self._redraw_rows()
        if option == "width":
            return self._col_widths.get(col_id, 0)
        if option is None:
            return {"width": self._col_widths.get(col_id, 0)}
        return None

    def tag_configure(self, tag_name: str, foreground: str | None = None) -> None:
        if foreground:
            self._tag_colors[tag_name] = foreground

    def get_children(self) -> tuple[str, ...]:
        return tuple(str(i) for i in range(len(self._rows)))

    def row_count(self) -> int:
        return len(self._rows)

    def clear(self) -> None:
        self.set_rows([])

    def set_rows(self, rows: Iterable[tuple[tuple[str, ...], tuple[str, ...]]]) -> None:
        """Replace all displayed rows in one batch and redraw efficiently."""
        self._rows = list(rows)
        self._selected_index = None
        self._hover_index = None
        self._redraw_rows()

    # ---------- Geometry & Scrolling ----------

    def _recompute_offsets(self) -> None:
        offsets: list[int] = []
        x = 0
        for cid in self._col_ids:
            offsets.append(x)
            x += self._col_widths[cid]
        self._col_offsets = offsets
        self._total_width = max(1, x)

    def _content_width(self) -> int:
        try:
            view_w = int(self._body_canvas.winfo_width())
        except tk.TclError:
            view_w = 0
        return max(self._total_width, view_w)

    def _on_xview(self, *args) -> None:
        self._header_canvas.xview(*args)
        self._body_canvas.xview(*args)

    def _on_body_xscroll(self, first: str, last: str) -> None:
        self._scroll_x.set(first, last)
        try:
            self._header_canvas.xview_moveto(float(first))
        except (tk.TclError, ValueError):
            pass

    def _on_body_configure(self, _event: tk.Event) -> None:
        cw = self._content_width()
        total_h = max(1, len(self._rows) * self._row_height)
        if cw != self._drawn_width:
            self._draw_header()
            self._redraw_rows()
            return
        self._header_canvas.configure(scrollregion=(0, 0, cw, self._header_height))
        self._body_canvas.configure(scrollregion=(0, 0, cw, total_h))

    def _on_mousewheel(self, event: tk.Event) -> str:
        delta = getattr(event, "delta", 0)
        if not delta:
            return "break"
        # Only scroll vertically when rows overflow viewport
        total_h = len(self._rows) * self._row_height
        try:
            view_h = int(self._body_canvas.winfo_height())
        except tk.TclError:
            view_h = 0
        if total_h > view_h > 0:
            units = -int(delta / 120)
            if units == 0:
                units = -1 if delta > 0 else 1
            self._body_canvas.yview_scroll(units * 2, "units")
        return "break"

    def _on_shift_mousewheel(self, event: tk.Event) -> str:
        delta = getattr(event, "delta", 0)
        if not delta:
            return "break"
        try:
            view_w = int(self._body_canvas.winfo_width())
        except tk.TclError:
            view_w = 0
        if self._total_width > view_w > 0:
            units = -int(delta / 120)
            if units == 0:
                units = -1 if delta > 0 else 1
            self._on_xview("scroll", units * 3, "units")
        return "break"

    # ---------- Rendering ----------

    def _fit_text(self, text: str, max_px: int) -> str:
        if not text:
            return ""
        limit = max(16, max_px - 8)
        # Fast O(n) upper-bound estimate avoids expensive GDI measure calls on short cells
        est = 0
        for ch in text:
            est += self._cjk_px if ord(ch) > 127 else self._ascii_px
        if est <= limit:
            return text
        if self._font_obj.measure(text) <= limit:
            return text
        # Binary-search longest prefix that fits with ellipsis
        ell = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self._font_obj.measure(text[:mid] + ell) <= limit:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo] + ell) if lo > 0 else ell

    def _draw_header(self) -> None:
        c = self._header_canvas
        c.delete("all")
        cw = self._content_width()
        h = self._header_height
        c.create_rectangle(0, 0, cw, h, fill="#F3F3F3", outline="")
        for idx, cid in enumerate(self._col_ids):
            x0 = self._col_offsets[idx]
            w = self._col_widths[cid]
            label = self._fit_text(self._col_labels[cid], w)
            c.create_text(
                x0 + w // 2,
                h // 2,
                text=label,
                font=self._font_spec,
                fill="#222222",
                anchor="center",
            )
            c.create_line(x0 + w, 4, x0 + w, h - 4, fill="#DDDDDD")
        c.create_line(0, h - 1, cw, h - 1, fill="#CCCCCC")
        c.configure(scrollregion=(0, 0, cw, h))

    def _redraw_rows(self) -> None:
        c = self._body_canvas
        c.delete("all")
        self._sel_rect_id = None
        self._hover_rect_id = None

        cw = self._content_width()
        self._drawn_width = cw
        rh = self._row_height
        n = len(self._rows)
        total_h = max(1, n * rh)

        # Zebra background bands first (layer 0)
        for row_idx in range(n):
            if row_idx % 2 == 1:
                y0 = row_idx * rh
                c.create_rectangle(0, y0, cw, y0 + rh, fill="#F8FAFC", outline="")

        # Reusable hover & selection rectangles above zebra bands, below text
        self._hover_rect_id = c.create_rectangle(0, -100, cw, -100, fill="#EEF5FC", outline="")
        self._sel_rect_id = c.create_rectangle(0, -100, cw, -100, fill="#D8EAFA", outline="")

        # Subtle horizontal grid lines and cell texts
        for row_idx, (values, tags) in enumerate(self._rows):
            y0 = row_idx * rh
            y_mid = y0 + rh // 2
            c.create_line(0, y0 + rh - 1, cw, y0 + rh - 1, fill="#F0F0F0")

            row_fg = "#1F1F1F"
            for t in tags:
                if t in self._tag_colors:
                    row_fg = self._tag_colors[t]
                    break

            for col_idx, cid in enumerate(self._col_ids):
                if col_idx >= len(values):
                    break
                val = str(values[col_idx])
                if not val:
                    continue
                x0 = self._col_offsets[col_idx]
                w = self._col_widths[cid]
                cell_fg = "#C62828" if "中奖" in val else row_fg
                c.create_text(
                    x0 + w // 2,
                    y_mid,
                    text=self._fit_text(val, w),
                    font=self._font_spec,
                    fill=cell_fg,
                    anchor="center",
                )

        c.configure(scrollregion=(0, 0, cw, total_h))
        self._header_canvas.configure(scrollregion=(0, 0, cw, self._header_height))
        c.yview_moveto(0.0)

    # ---------- O(1) Hover, Selection & Copy ----------

    def _row_at_event(self, event: tk.Event) -> int | None:
        if not self._rows:
            return None
        y = int(self._body_canvas.canvasy(event.y))
        if y < 0:
            return None
        idx = y // self._row_height
        return idx if 0 <= idx < len(self._rows) else None

    def _place_band(self, rect_id: int | None, row_idx: int | None) -> None:
        if rect_id is None:
            return
        cw = self._content_width()
        if row_idx is None or row_idx < 0 or row_idx >= len(self._rows):
            self._body_canvas.coords(rect_id, 0, -100, cw, -100)
        else:
            y0 = row_idx * self._row_height
            self._body_canvas.coords(rect_id, 0, y0, cw, y0 + self._row_height - 1)

    def _on_click(self, event: tk.Event) -> None:
        self._body_canvas.focus_set()
        idx = self._row_at_event(event)
        if idx != self._selected_index:
            self._selected_index = idx
            self._place_band(self._sel_rect_id, idx)

    def _on_motion(self, event: tk.Event) -> None:
        idx = self._row_at_event(event)
        if idx == self._hover_index:
            return
        self._hover_index = idx
        self._place_band(self._hover_rect_id, None if idx == self._selected_index else idx)

    def _on_leave(self, _event: tk.Event) -> None:
        if self._hover_index is not None:
            self._hover_index = None
            self._place_band(self._hover_rect_id, None)

    def _move_selection(self, delta: int) -> str:
        if not self._rows:
            return "break"
        if self._selected_index is None:
            new_idx = 0
        else:
            new_idx = max(0, min(len(self._rows) - 1, self._selected_index + delta))
        self._selected_index = new_idx
        self._place_band(self._sel_rect_id, new_idx)
        # Ensure selected row is visible
        total_h = max(1, len(self._rows) * self._row_height)
        y0 = (new_idx * self._row_height) / total_h
        y1 = ((new_idx + 1) * self._row_height) / total_h
        top, bot = self._body_canvas.yview()
        if y0 < top:
            self._body_canvas.yview_moveto(y0)
        elif y1 > bot:
            self._body_canvas.yview_moveto(max(0.0, y1 - (bot - top)))
        return "break"

    def _copy_selected_row(self, _event: tk.Event) -> str:
        if self._selected_index is None or not (0 <= self._selected_index < len(self._rows)):
            return "break"
        vals, _tags = self._rows[self._selected_index]
        line = "\t".join(str(v) for v in vals)
        try:
            self.clipboard_clear()
            self.clipboard_append(line)
        except tk.TclError:
            pass
        return "break"
