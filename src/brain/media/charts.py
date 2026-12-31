from __future__ import annotations

import math
import os
import stat
import tempfile
from collections.abc import Callable, Mapping, MutableMapping
from io import BytesIO
from pathlib import Path
from typing import Any


def use_private_config_folder(environ: MutableMapping[str, str], temp_root: Path) -> None:
    if (environ.get("MPLCONFIGDIR") or "").strip():
        return
    folder = temp_root / f"brain-matplotlib-{os.getuid()}"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        private = (
            stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
        )
    except OSError:
        private = False
    if not private:
        folder = Path(tempfile.mkdtemp(prefix="brain-matplotlib-", dir=temp_root))
    environ["MPLCONFIGDIR"] = str(folder)


use_private_config_folder(os.environ, Path(tempfile.gettempdir()))

import matplotlib  # noqa: E402
import matplotlib.patches  # noqa: E402
import matplotlib.ticker  # noqa: E402
import matplotlib.transforms  # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.font_manager import FontProperties  # noqa: E402

matplotlib.use("Agg")

MAX_TITLE = 120
MAX_LABEL = 40
MAX_POINTS = 366
MAX_SERIES = 6
KINDS = ("line", "bar")
_FIELDS = ("title", "kind", "x", "series", "y_label")
_SERIES_FIELDS = ("name", "values")


class ChartError(ValueError):
    ...


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ChartError(f"{field} must be text of at most {limit} characters")
    return value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _validate(spec: Mapping[str, Any]) -> tuple[str, str, list[str], list[tuple[str, list[float]]], str]:
    if not isinstance(spec, Mapping):
        raise ChartError("a chart is an object with title, kind, x and series")
    for key in spec:
        if key not in _FIELDS:
            raise ChartError(f"{str(key)[:40]!r} is not a chart field; use {', '.join(_FIELDS)}")
    for field in ("title", "kind", "x", "series"):
        if field not in spec:
            raise ChartError(f"{field} is required")

    title = _text(spec["title"], "title", MAX_TITLE)
    kind = spec["kind"]
    if kind not in KINDS:
        raise ChartError("kind must be 'line' or 'bar'")

    labels = spec["x"]
    if not isinstance(labels, list) or not 1 <= len(labels) <= MAX_POINTS:
        raise ChartError(f"x must be a list of 1 to {MAX_POINTS} labels")
    for label in labels:
        _text(label, "x labels", MAX_LABEL)

    entries = spec["series"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SERIES:
        raise ChartError(f"series must be a list of 1 to {MAX_SERIES} entries")
    series: list[tuple[str, list[float]]] = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, Mapping):
            raise ChartError(f"series {number} must be an object with a name and values")
        for key in entry:
            if key not in _SERIES_FIELDS:
                raise ChartError(f"series {number} has {str(key)[:40]!r}; use name and values")
        if "name" not in entry:
            raise ChartError(f"series {number} needs a name")
        name = _text(entry["name"], f"series {number} name", MAX_LABEL)
        values = entry.get("values")
        if not isinstance(values, list):
            raise ChartError(f"values of series {number} must be a list of numbers")
        if len(values) != len(labels):
            raise ChartError(
                f"values of series {number} must have one number per x label "
                f"({len(labels)}), not {len(values)}"
            )
        numbers = [_number(value) for value in values]
        if None in numbers:
            raise ChartError(
                f"values of series {number} must be finite numbers; item {numbers.index(None)} is not"
            )
        series.append((name, [n for n in numbers if n is not None]))

    y_label = _text(spec["y_label"], "y_label", MAX_LABEL) if "y_label" in spec else ""
    return title, kind, labels, series, y_label


def _literal(text: str) -> str:
    return text.replace("$", r"\$")


WIDTH, HEIGHT, DPI = 1080, 1350, 100
SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#8a8985"
GRID = "#e6e5e1"
PALETTE = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300")
_MAX_X_LABELS = 7
_LINE_WIDTH = 6
_MARKER_SIZE = 16
# Lengths in pixels of the finished picture, counted from its top left corner.
_MARGIN = 75
_BOTTOM = 148
_LINE_SPACING = 1.25
_LABEL_GAP = 14


def render_chart(spec: Mapping[str, Any]) -> bytes:
    """PNG bytes, 1080 by 1350 (portrait, for a phone), of a `line` or `bar` chart.

    Raises ChartError for a bad spec, and for values the plotting library
    cannot draw.
    """
    title, kind, labels, series, y_label = _validate(spec)
    try:
        with matplotlib.rc_context(rc=matplotlib.rcParamsDefault):
            return _draw(title, kind, labels, series, y_label)
    except Exception as exc:
        raise ChartError("the chart could not be drawn from these values") from exc


def _x_positions(count: int, limit: int = _MAX_X_LABELS) -> list[int]:
    if count <= limit:
        return list(range(count))
    step = math.ceil((count - 1) / (limit - 1))
    ticks = list(range(0, count, step))
    if ticks[-1] != count - 1:
        if count - 1 - ticks[-1] < step * 0.6:
            ticks[-1] = count - 1
        else:
            ticks.append(count - 1)
    return ticks


def _decimals(values: list[float]) -> int:
    for digits in (0, 1, 2):
        if all(abs(v * 10**digits - round(v * 10**digits)) < 1e-6 for v in values):
            return digits
    return 2


def _format(value: float, digits: int) -> str:
    if abs(value) >= 1e12:
        return f"{value:.3g}"
    return f"{value:,.{digits}f}".replace(",", "\u2009")


class _Page:
    """Text placed by pixels, measured before it is drawn so that nothing covers it or cuts it off."""

    def __init__(self, figure: Figure) -> None:
        self._figure = figure
        self._renderer = FigureCanvasAgg(figure).get_renderer()

    def width(self, text: str, size: float, *, bold: bool = False) -> float:
        font = FontProperties(size=size, weight="bold" if bold else "normal")
        return float(self._renderer.get_text_width_height_descent(text, font, False)[0])

    def fit(self, text: str, size: float, limit: float, *, bold: bool = False) -> str:
        if self.width(text, size, bold=bold) <= limit:
            return text
        while text and self.width(text + "\u2026", size, bold=bold) > limit:
            text = text[:-1]
        return text.rstrip() + "\u2026"

    def wrap(self, text: str, size: float, limit: float, *, bold: bool = False) -> list[str]:
        lines: list[str] = []
        for word in text.split():
            if lines and self.width(f"{lines[-1]} {word}", size, bold=bold) <= limit:
                lines[-1] += f" {word}"
                continue
            while self.width(word, size, bold=bold) > limit:
                end = len(word) - 1
                while end > 1 and self.width(word[:end], size, bold=bold) > limit:
                    end -= 1
                lines.append(word[:end])
                word = word[end:]
            lines.append(word)
        return lines

    def put(self, text: str, x: float, y: float, size: float, color: str, *,
            bold: bool = False, ha: str = "left", va: str = "top") -> None:
        self._figure.text(x / WIDTH, 1 - y / HEIGHT, _literal(text), fontsize=size, color=color,
                          fontweight="bold" if bold else "normal", ha=ha, va=va)

    def block(self, lines: list[str], y: float, size: float, color: str, *, bold: bool = False) -> float:
        """Write the lines from the left margin and return where the next thing may start."""
        for line in lines:
            self.put(line, _MARGIN, y, size, color, bold=bold)
            y += _pixels(size) * _LINE_SPACING
        return y


def _pixels(points: float) -> float:
    return points * DPI / 72


def _heading(page: _Page, figure: Figure, title: str, y_label: str, names: list[str]) -> float:
    """Title, unit and legend from the top down. Returns where the plot may start."""
    room = WIDTH - 2 * _MARGIN
    y = page.block(page.wrap(title, 34, room, bold=True), 61, 34, INK, bold=True)
    if y_label:
        y = page.block(page.wrap(y_label, 22, room), y + 8, 22, INK_SECONDARY)
    if not names:
        return y + 26
    row, x = y + 18, float(_MARGIN)
    for index, name in enumerate(names):
        text = page.fit(name, 21, room - 41)
        width = 41 + page.width(text, 21)
        if x > _MARGIN and x + width > WIDTH - _MARGIN:
            row, x = row + 46, float(_MARGIN)
        figure.patches.append(matplotlib.patches.FancyBboxPatch(
            (x / WIDTH, 1 - (row + 10) / HEIGHT), 30 / WIDTH, 20 / HEIGHT,
            boxstyle="round,pad=0,rounding_size=0.006",
            transform=figure.transFigure, facecolor=PALETTE[index], edgecolor="none",
        ))
        page.put(text, x + 41, row, 21, INK_SECONDARY, va="center")
        x += width + 30
    return row + 61


def _x_labels(page: _Page, labels: list[str], pixel: Callable[[float], float]) -> list[tuple[int, float, list[str], int]]:
    """Position, centre, lines and size of the labels below the plot, chosen so that they do not touch."""
    def placed(shown: list[int], size: int, limit: float) -> list[tuple[int, float, list[str], int]] | None:
        result: list[tuple[int, float, list[str], int]] = []
        edge = 0.0
        for position in shown:
            lines = page.wrap(labels[position], size, limit)[:3]
            half = max((page.width(line, size) for line in lines), default=0) / 2
            centre = min(max(pixel(position), half + 8), WIDTH - half - 8)
            if centre - half < edge:
                return None
            edge = centre + half + _LABEL_GAP
            result.append((position, centre, lines, size))
        return result

    whole = float(WIDTH)
    for limit in range(_MAX_X_LABELS, 1, -1) if len(labels) > _MAX_X_LABELS else [_MAX_X_LABELS]:
        if fits := placed(_x_positions(len(labels), limit), 21, whole):
            return fits
    shown = _x_positions(len(labels)) if len(labels) <= _MAX_X_LABELS else [0, len(labels) - 1]
    slot = (pixel(shown[-1]) - pixel(shown[0])) / max(len(shown) - 1, 1) if len(shown) > 1 else whole
    for size in (21, 18, 15):
        # A name that would be split inside a word is tried in a smaller size first.
        if size > 15 and any(page.width(word, size) > slot - _LABEL_GAP for p in shown for word in labels[p].split()):
            continue
        if fits := placed(shown, size, slot - _LABEL_GAP):
            return fits
    return [
        (p, min(max(pixel(p), slot / 2), WIDTH - slot / 2), [page.fit(labels[p], 15, slot - 2 * _LABEL_GAP)], 15)
        for p in shown
    ]


def _spread(targets: list[float], gap: float, lowest: float, highest: float) -> list[float]:
    """Move ascending heights apart by at least ``gap`` and keep them between the two ends."""
    placed: list[float] = []
    for target in targets:
        placed.append(max(target, placed[-1] + gap if placed else lowest))
    for index in range(len(placed) - 1, -1, -1):
        placed[index] = min(placed[index], highest - (len(placed) - 1 - index) * gap)
    return placed


def _draw(
    title: str, kind: str, labels: list[str], series: list[tuple[str, list[float]]], y_label: str,
) -> bytes:
    figure = Figure(figsize=(WIDTH / DPI, HEIGHT / DPI), dpi=DPI, facecolor=SURFACE)
    page = _Page(figure)
    top = _heading(page, figure, title, y_label, [name for name, _values in series] if len(series) > 1 else [])

    positions = list(range(len(labels)))
    every = [v for _name, values in series for v in values]
    zero = [0.0] if kind == "bar" else []
    low, high = min(every + zero), max(every + zero)
    span = (high - low) or abs(high) or 1.0
    data_digits = _decimals(every)
    bottom, ceiling = (0 if kind == "bar" and low >= 0 else low - span * 0.12), high + span * 0.12
    ticks = [
        t for t in matplotlib.ticker.MaxNLocator(nbins=4, min_n_ticks=3).tick_values(bottom, ceiling)
        if bottom <= t <= ceiling
    ]
    tick_digits = _decimals(ticks) if ticks else data_digits
    tick_labels = [_format(t, tick_digits) for t in ticks]
    ends = sorted((values[-1], index) for index, (_name, values) in enumerate(series)) if kind == "line" else []
    side = 0.3 if len(labels) > 1 else 1.0
    x_low, x_high = (-side, positions[-1] + side) if kind == "line" else (-0.6, positions[-1] + 0.6)

    tick_room = max((page.width(label, 21) for label in tick_labels), default=0) + 24
    end_room = max((page.width(_format(value, data_digits), 24, bold=True) for value, _index in ends), default=0) + 30
    right = WIDTH - 24 - tick_room
    inside = side / (x_high - x_low)
    if ends:
        # The end values start beside the last point, which lies a little inside the plot.
        right = min(right, (WIDTH - 24 - end_room - _MARGIN * inside) / (1 - inside))
    axes = figure.add_axes(
        (_MARGIN / WIDTH, _BOTTOM / HEIGHT, (right - _MARGIN) / WIDTH, 1 - (top + _BOTTOM) / HEIGHT),
        facecolor=SURFACE,
    )
    axes.set_xlim(x_low, x_high)
    axes.set_ylim(bottom, ceiling)

    def pixel_x(position: float) -> float:
        return _MARGIN + (position - x_low) / (x_high - x_low) * (right - _MARGIN)

    def pixel_y(value: float) -> float:
        return _BOTTOM + (value - bottom) / (ceiling - bottom) * (HEIGHT - top - _BOTTOM)

    covered: list[float] = []
    if kind == "line":
        marker = "o" if len(labels) <= 24 else None
        line_width = _LINE_WIDTH if len(labels) <= 40 else 3.5
        for index, (_name, values) in enumerate(series):
            color = PALETTE[index]
            axes.plot(positions, values, color=color, linewidth=line_width, solid_capstyle="round",
                      solid_joinstyle="round", marker=marker, markersize=_MARKER_SIZE,
                      markerfacecolor=color, markeredgecolor=SURFACE, markeredgewidth=3, zorder=3)
            axes.plot([positions[-1]], [values[-1]], "o", color=color, markersize=_MARKER_SIZE + 6,
                      markeredgecolor=SURFACE, markeredgewidth=4, zorder=4, clip_on=False)
        gap = _pixels(24) * _LINE_SPACING
        covered = _spread([pixel_y(value) for value, _index in ends], gap, _BOTTOM + gap / 2, HEIGHT - top)
        for (value, _index), height in zip(ends, covered, strict=True):
            page.put(_format(value, data_digits), pixel_x(positions[-1]) + 24, HEIGHT - height, 24, INK,
                     bold=True, va="center")
    else:
        width = 0.78 / len(series)
        for index, (_name, values) in enumerate(series):
            shift = (index - (len(series) - 1) / 2) * width
            axes.bar([p + shift for p in positions], values, width=width * 0.92, color=PALETTE[index],
                     edgecolor=SURFACE, linewidth=2, zorder=3)
        if len(series) == 1 and len(labels) <= 8:
            texts = [_format(value, data_digits) for value in series[0][1]]
            slot = pixel_x(1) - pixel_x(0) - _LABEL_GAP
            size = next(
                (s for s in (22, 19, 16) if max(page.width(text, s, bold=True) for text in texts) <= slot), None,
            )
            for p, value, text in zip(positions, series[0][1], texts, strict=True) if size else ():
                axes.annotate(text, (p, value), xytext=(0, 8 if value >= 0 else -8),
                              textcoords="offset points", fontsize=size, fontweight="bold", color=INK,
                              ha="center", va="bottom" if value >= 0 else "top", annotation_clip=False)
        axes.axhline(0, color=INK_MUTED, linewidth=2, zorder=4)

    axes.set_xticks([])
    axes.set_yticks(ticks, labels=[""] * len(ticks))
    axes.tick_params(axis="both", length=0)
    clearance = (_pixels(24) + _pixels(21)) * 0.6
    for tick, label in zip(ticks, tick_labels, strict=True):
        if all(abs(pixel_y(tick) - height) >= clearance for height in covered):
            page.put(label, right + 16, HEIGHT - pixel_y(tick), 21, INK_SECONDARY, va="center")
    for _position, centre, lines, size in _x_labels(page, labels, pixel_x):
        for number, line in enumerate(lines):
            page.put(line, centre, HEIGHT - _BOTTOM + 17 + number * _pixels(size) * _LINE_SPACING, size,
                     INK_SECONDARY, ha="center")
    axes.grid(axis="y", color=GRID, linewidth=2, zorder=0)
    for edge in ("top", "right", "left"):
        axes.spines[edge].set_visible(False)
    axes.spines["bottom"].set_color(GRID if kind == "line" else SURFACE)
    axes.spines["bottom"].set_linewidth(2)
    buffer = BytesIO()
    figure.savefig(buffer, format="png", dpi=DPI, facecolor=SURFACE)
    return buffer.getvalue()
