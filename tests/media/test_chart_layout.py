"""No text in a chart is cut off at the edge of the picture or printed over other text."""

from __future__ import annotations

import itertools

import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.text import Text

from src.brain.media import charts

SENTENCE = "House prices in the area have gone up again since spring, and flats have followed them slowly"
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul"]
PRICES = [1_250_000.0, 1_310_000.0, 1_290_000.0, 1_345_000.0, 1_380_000.0, 1_395_000.0, 1_400_000.0]
DAYS = [f"2026-{month:02d}-{day:02d}" for month in range(1, 13) for day in range(1, 29)]


def _series(*rows):
    return [{"name": name, "values": values} for name, values in rows]


SPECS = {
    "short": {"title": "Weight", "kind": "line", "x": MONTHS, "y_label": "kg",
              "series": _series(("kg", [71.5, 71.2, 70.9, 71.0, 70.4, 70.1, 69.8]))},
    "long title over a legend": {"title": SENTENCE, "kind": "line", "x": MONTHS, "y_label": "Price in euros",
                                 "series": _series(("Houses", PRICES), ("Flats", [p * 0.4 for p in PRICES]))},
    "million": {"title": "House prices", "kind": "line", "x": MONTHS, "series": _series(("Houses", PRICES))},
    "million as bars": {"title": "House prices", "kind": "bar", "x": MONTHS, "series": _series(("Houses", PRICES))},
    "few bars": {"title": "House prices", "kind": "bar", "x": ["2024", "2025", "2026"],
                 "series": _series(("Houses", PRICES[:3]))},
    "six equal ends": {"title": "Six", "kind": "line", "x": ["a", "b"], "y_label": "points",
                       "series": _series(*((f"Series number {n}", [float(n), 6.0]) for n in range(6)))},
    "a year of days": {"title": "Steps", "kind": "line", "x": DAYS,
                       "series": _series(("steps", [float(4000 + 13 * n % 9000) for n in range(len(DAYS))]))},
    "long names": {"title": "What we spent", "kind": "bar", "y_label": "Euros per month and per person",
                   "x": ["Groceries and drugstore", "Insurance and health", "Travel and holidays", "Rent and heating"],
                   "series": _series(("n" * 40, [1.0, 2.0, 3.0, 4.0]), ("W" * 40, [4.0, 3.0, 2.0, 1.0]))},
    "one long word": {"title": "t" * 120, "kind": "line", "x": ["W" * 40, "L" * 40], "y_label": "W" * 40,
                      "series": _series(("m", [-1234567.25, 7654321.5]))},
    "below zero": {"title": "Balance", "kind": "bar", "x": MONTHS[:5],
                   "series": _series(("euros", [-1200.5, 300.25, -80.0, 950.75, -2100.0]))},
    "very large": {"title": "Large", "kind": "line", "x": ["a", "b"], "series": _series(("n", [1e40, 3e40]))},
    "one point": {"title": "One", "kind": "line", "x": ["only"], "series": _series(("n", [5.0]))},
}


def _texts(monkeypatch, spec) -> list[tuple[str, object]]:
    figures = []
    save = charts.Figure.savefig
    monkeypatch.setattr(charts.Figure, "savefig", lambda self, *a, **k: (figures.append(self), save(self, *a, **k)))
    charts.render_chart(spec)
    figure = figures[0]
    renderer = FigureCanvasAgg(figure).get_renderer()
    figure.draw(renderer)
    return [
        (text.get_text(), text.get_window_extent(renderer))
        for text in figure.findobj(Text)
        if text.get_visible() and text.get_text().strip()
    ]


@pytest.mark.parametrize("spec", SPECS.values(), ids=SPECS)
def test_no_text_is_cut_off_or_printed_over_other_text(monkeypatch, spec):
    texts = _texts(monkeypatch, spec)
    outside = [
        text for text, box in texts
        if box.x0 < 0 or box.y0 < 0 or box.x1 > charts.WIDTH or box.y1 > charts.HEIGHT
    ]
    overlapping = [
        (a, b) for (a, box_a), (b, box_b) in itertools.combinations(texts, 2)
        if min(box_a.x1, box_b.x1) - max(box_a.x0, box_b.x0) > 1
        and min(box_a.y1, box_b.y1) - max(box_a.y0, box_b.y0) > 1
    ]
    assert outside == [] and overlapping == []


def test_the_whole_title_and_every_bar_name_can_be_read(monkeypatch):
    shown = [text for text, _box in _texts(monkeypatch, SPECS["long title over a legend"])]
    assert SENTENCE in " ".join(" ".join(shown).split())
    bars = [text for text, _box in _texts(monkeypatch, SPECS["few bars"])]
    assert {"2024", "2025", "2026", "1\u2009250\u2009000"} <= set(bars)
    everything = " ".join(text for text, _box in _texts(monkeypatch, SPECS["long names"]))
    assert [name for name in SPECS["long names"]["x"] if name not in everything] == []


def test_the_last_value_of_a_line_is_always_shown(monkeypatch):
    for name in ("short", "million", "a year of days"):
        spec = SPECS[name]
        last = spec["series"][0]["values"][-1]
        texts = [text.replace("\u2009", "") for text, _box in _texts(monkeypatch, spec)]
        assert any(text == f"{last:g}" or text == f"{last:.0f}" for text in texts), name
