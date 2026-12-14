"""Plotly figures. Styling comes from the night_sakura template; this file adds marks and meaning.

The Night Sakura series colors are pastels that fail color-blind separation (checked with the
dataviz validator), so identity never rests on color alone: every part is named in a legend or on
the axis (with its amount and share), slots past the seventh are hatched, and the one-series
portfolio line is named by its header, its hover and the direct label on its latest value.

Breakdown colors (donuts, their bars, the category stack) follow the entity, never its rank, so
a part keeps its color when the period changes. money/analytics.py gives every part a stable
slot (categories by their order in categories.yaml, merchants by their main category, income
sources by first appearance, accounts by the order they were added) and `slot_style` turns it
into a look: slots 0-6 take the look's categorical colors in order; slots 7-13 reuse those seven hues with a
/ hatch, 14-20 with a \\ hatch, then x (composite hue x texture rather than an eighth hue); the
folded tail, "Other", is always the look's other, muted gray. Breakdowns name at most six parts plus
Other.
"""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import plotly.graph_objects as go

from money.analytics import Breakdown
from money.balances import Portfolio
from money import theme
from money.totals import fmt_money, fmt_signed

HATCHES = ("", "/", "\\", "x")
# The donut keeps the top of its figure and the legend the space under it, so two donuts side by
# side are the same size however long their names are or however narrow the window is. (Beside
# the donut, a long legend pushed the margin and shrank the donut on a 1280px window.)
DONUT_Y = (0.44, 1.0)
DONUT_HEIGHT = 350  # room for the donut plus a 7-row legend
LEGEND_CHARS = 26
# The Portfolio's date labels stay upright and apart on a phone (~250px of axis): with 12 or 13
# month names plotly turned them sideways on top of each other.
MAX_MONTH_TICKS = 6
MAX_DAY_TICKS = 5


def slot_style(slot: int) -> tuple[str, str]:
    """(fill color, hatch shape) for an identity slot from money/analytics.py, in the current look;
    -1 is Other."""
    look = theme.current()
    if slot < 0:
        return look.other, ""
    hue = look.categorical[slot % len(look.categorical)]
    return hue, HATCHES[(slot // len(look.categorical)) % len(HATCHES)]


def _pattern(hatches: list[str]) -> dict:
    # "overlay" keeps the fill under the stripes; the default ("replace") is transparent.
    return dict(shape=hatches, fillmode="overlay", fgcolor=theme.palette()["surface"], size=6, solidity=0.25)


def short_label(text: str, limit: int = 24) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _unique(labels: list[str]) -> list[str]:
    """Plotly adds up pie slices that share a label, so two long names cut to the same text stay apart."""
    seen: dict[str, int] = {}
    out = []
    for label in labels:
        seen[label] = seen.get(label, 0) + 1
        out.append(label if seen[label] == 1 else f"{label} ({seen[label]})")
    return out


def _percent(share: float) -> str:
    return "<1%" if 0 < share < 0.005 else f"{share:.0%}"


def _hover_name(label: str, detail: str) -> str:
    return f"{label}<br>{detail}" if detail else label


def donut_chart(b: Breakdown) -> go.Figure:
    """The parts of one whole as a donut: total in the center, percent on each slice where it fits,
    and a legend naming every slice with its amount and share. Parts at or below zero (refunds
    bigger than purchases) can't be slices and are left out; the bars view shows them."""
    look = theme.current()
    p = look.palette
    rows = b.rows[b.rows["amount_cents"] > 0]
    drawn = int(rows["amount_cents"].sum())
    styles = [slot_style(int(s)) for s in rows["slot"]]
    labels = _unique(
        [f"{short_label(str(l), LEGEND_CHARS)} · {fmt_money(int(a))} · {_percent(int(a) / drawn)}"
         for l, a in zip(rows["label"], rows["amount_cents"])]
    )
    fig = go.Figure(
        go.Pie(
            labels=labels,
            values=[int(a) / 100 for a in rows["amount_cents"]],
            hole=DONUT_HOLE,
            sort=False,
            direction="clockwise",
            domain=dict(x=[0, 1], y=list(DONUT_Y)),
            marker=dict(
                colors=[c for c, _ in styles],
                line=dict(color=p["surface"], width=2),
                pattern=_pattern([h for _, h in styles]),
            ),
            textinfo="percent",
            texttemplate="%{percent:.0%}",  # whole percents, like the legend
            textposition="inside",
            insidetextorientation="horizontal",
            textfont=dict(color=p["bg"], size=12),
            hoverinfo="skip",  # the click targets below carry the hover
        )
    )
    fig.add_trace(_donut_targets(rows, drawn))
    fig.add_annotation(
        text=(
            f"<span style='font-size:17px;color:{p['white']}'>{fmt_money(b.total_cents)}</span>"
            f"<br><span style='font-size:12px;color:{p['muted']}'>{b.total_label}</span>"
        ),
        x=0.5,  # the donut's center
        y=sum(DONUT_Y) / 2,
        xref="paper",
        yref="paper",
        xanchor="center",  # "auto" left- or right-aligns anything outside the middle third
        yanchor="middle",
        showarrow=False,
    )
    fig.update_layout(
        height=DONUT_HEIGHT,
        margin=dict(l=8, r=8, t=8, b=8),
        showlegend=True,
        legend=dict(
            orientation="v", x=0.5, xanchor="center", y=DONUT_Y[0] - 0.05, yanchor="top", font=dict(size=12),
            itemclick=False, itemdoubleclick=False,  # a click opens a part's table; it never hides or isolates slices
        ),
        uniformtext=dict(minsize=11, mode="hide"),  # a percent that doesn't fit its slice is hidden, not clipped
        # The click targets' axes: a square from -1 to 1 over the pie's domain, so (x, y) = (sin, cos)
        # of an angle lands on the ring the way the pie draws it.
        xaxis=dict(domain=[0, 1], range=[-1, 1], visible=False, fixedrange=True, constrain="domain"),
        yaxis=dict(domain=list(DONUT_Y), range=[-1, 1], visible=False, fixedrange=True, constrain="domain",
                   scaleanchor="x", scaleratio=1),
        hovermode="closest",
    )
    return fig


DONUT_HOLE = 0.62
TARGET_STEP = 6  # degrees between click targets along the ring


def _donut_targets(rows: pd.DataFrame, drawn: int) -> go.Scatter:
    """Invisible markers over the donut's ring, two rings of them, each carrying its slice's row
    number last in its customdata. A pie slice can't be selected (Plotly has no selection for pies,
    and Streamlit hears clicks only as selections), so a click lands on these instead: the
    Overview's popup of a part's transactions. They also show the slice's hover."""
    xs, ys, data = [], [], []
    start = 0.0
    for i, (label, detail, amount) in enumerate(zip(rows["label"], rows["detail"], rows["amount_cents"])):
        span = 360 * int(amount) / drawn
        angles = [start + span / 2] + [
            a for a in range(int(math.ceil(start)), int(start + span), TARGET_STEP) if a > start
        ]
        for angle in angles:
            for r in (DONUT_HOLE + 0.1, 0.9):
                xs.append(r * math.sin(math.radians(angle)))  # clockwise from 12 o'clock, as the pie
                ys.append(r * math.cos(math.radians(angle)))
                data.append([_hover_name(str(label), str(detail)), fmt_money(int(amount)),
                             _percent(int(amount) / drawn), i])
        start += span
    return go.Scatter(
        x=xs, y=ys, mode="markers", customdata=data, showlegend=False,
        marker=dict(size=14, color="rgba(0,0,0,0)"),
        selected=dict(marker=dict(opacity=0)), unselected=dict(marker=dict(opacity=0)),
        hovertemplate="%{customdata[0]}<br>%{customdata[1]} · %{customdata[2]}<extra></extra>",
    )


def breakdown_bars(b: Breakdown) -> go.Figure:
    """The same parts as ranked horizontal bars, biggest on top, Other last, each named on the axis
    with its amount and share at the tip. Same colors as the donut."""
    look = theme.current()
    p = look.palette
    rows = b.rows
    styles = [slot_style(int(s)) for s in rows["slot"]]
    x = [int(a) / 100 for a in rows["amount_cents"]]
    fig = go.Figure(
        go.Bar(
            orientation="h",
            y=_unique([short_label(str(l)) for l in rows["label"]]),
            x=x,
            marker=dict(
                color=[c for c, _ in styles],
                cornerradius=4,
                line=dict(width=0),
                pattern=_pattern([h for _, h in styles]),
            ),
            text=[f"{fmt_money(int(a))} · {_percent(float(s))}" for a, s in zip(rows["amount_cents"], rows["share"])],
            textposition="outside",
            textfont=dict(color=p["text"], size=12),
            cliponaxis=False,
            customdata=[_hover_name(str(l), str(d)) for l, d in zip(rows["label"], rows["detail"])],
            hovertemplate="%{customdata}<br>$%{x:,.2f}<extra></extra>",
            unselected=dict(marker=dict(opacity=1)),  # a click opens a part's popup; it doesn't dim the rest
        )
    )
    low, high = min([0.0, *x]), max([0.0, *x])
    span = (high - low) or 1.0
    fig.update_layout(
        height=56 + 36 * max(len(rows), 1),
        bargap=0.35,
        margin=dict(l=8, r=16, t=8, b=32),
        showlegend=False,
        xaxis=dict(
            tickprefix="$", tickformat=",.0f", range=[low - (0.1 * span if low < 0 else 0), high + 0.45 * span],
            gridwidth=1, zeroline=True, automargin=True,
        ),
        yaxis=dict(type="category", autorange="reversed", showgrid=False, automargin=True),
    )
    return fig


def _rgba(hex_color: str, alpha: float) -> str:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    return f"rgba({r}, {g}, {b}, {alpha:g})"


def _month_ticks(start: date, end: date) -> tuple[list[pd.Timestamp], list[str]]:
    """Month names on the 15th, so a month-end value reads as the end of its own month (on the 1st,
    Dec 31 sat under "Jan"). At most 6, so they fit a phone's width upright, with the year on the
    first and on each January."""
    months = [p for p in pd.period_range(start, end, freq="M") if start <= (p.start_time + pd.Timedelta(days=14)).date() <= end]
    shown = months[:: max(1, math.ceil(len(months) / MAX_MONTH_TICKS))]
    text = [
        f"{p.strftime('%b')}<br>{p.year}" if i == 0 or p.year != shown[i - 1].year else p.strftime("%b")
        for i, p in enumerate(shown)
    ]
    return [p.start_time + pd.Timedelta(days=14) for p in shown], text


def _day_ticks(start: date, end: date) -> tuple[list[pd.Timestamp], list[str]]:
    """A few days, at most 5 (to fit a phone): every 1, 2, 7 or 14 days back from `end` (the latest value), named
    like "Nov 9", with the year on the first and on each new year."""
    span = (end - start).days
    step = next((s for s in (1, 2, 7, 14) if span // s < MAX_DAY_TICKS), 14)
    days = [pd.Timestamp(end) - pd.Timedelta(days=k * step) for k in range(span // step + 1)][::-1]
    text = [
        f"{d:%b} {d.day}<br>{d.year}" if i == 0 or d.year != days[i - 1].year else f"{d:%b} {d.day}"
        for i, d in enumerate(days)
    ]
    return days, text


def _date_ticks(start: date, end: date) -> tuple[list[pd.Timestamp], list[str]]:
    """Month names, or days where a range is too short for them: under about six weeks (the 1M
    range), or wherever month names would leave a lone one under the line."""
    months = _month_ticks(start, end)
    if (end - start).days < 45 or len(months[0]) < 2:
        return _day_ticks(start, end)
    return months


def _price_ticks(low: float, high: float, tagged: float) -> list[float]:
    """About six round prices between low and high (steps of 1, 2, 2.5 or 5 times a power of ten),
    leaving out any that would sit under the latest value's tag on the axis."""
    span = high - low
    raw = span / 6
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    first = math.ceil(low / step) * step
    ticks = [first + i * step for i in range(int((high - first) // step) + 1)]
    return [t for t in ticks if abs(t - tagged) > span * 0.07]


def portfolio_chart(p: Portfolio) -> go.Figure:
    """The investment accounts like a trading app's chart, in Night Sakura: the value as a 2px line
    in the Investment gains tile's color (mint) over a wash that fades toward the bottom, the deposits
    (the first value plus the money put in since) as a thinner dashed lavender step line (the Invested tile's color; it moves only when money goes
    in or out), a ringed dot and a price tag on the latest value, the price axis on the right, and
    a crosshair whose hover gives the value, the deposits and the market's part on that date. The
    date axis names months, or days on a short range such as 1M.

    The y axis fits the two lines rather than starting at $0: a portfolio moves a few percent a
    month, which a $0 baseline flattens. The wash fades out before the axis bottom, so it doesn't
    read as a bar measured from zero."""
    look = theme.current()
    colors = look.palette
    v, steps = p.values, p.put_in
    x = [pd.Timestamp(d) for d in v["date"]]
    y = [int(c) / 100 for c in v["value_cents"]]
    step_x = [pd.Timestamp(d) for d in steps["date"]]
    step_y = [int(c) / 100 for c in steps["put_in_cents"]]
    low, high = min(y + step_y), max(y + step_y)
    pad = max((high - low) * 0.12, high * 0.01, 1.0)
    y_range = [low - pad, high + pad]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            name="Value",
            x=x,
            y=y,
            mode="lines",
            line=dict(color=look.investment_value, width=2, shape="linear"),
            fill="tozeroy",
            fillgradient=dict(
                type="vertical",
                colorscale=[[0, _rgba(look.investment_value, 0)], [1, _rgba(look.investment_value, 0.28)]],
                start=y_range[0],
                stop=y_range[1],
            ),
            customdata=[
                [fmt_money(int(d)), fmt_signed(int(m))] for d, m in zip(v["deposits_cents"], v["market_cents"])
            ],
            hovertemplate="Value: $%{y:,.2f}<br>Deposits: %{customdata[0]}<br>Market: %{customdata[1]}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            name="Deposits",
            x=step_x,
            y=step_y,
            mode="lines",
            line=dict(color=look.series["investing"], width=1.5, dash="dash", shape="hv"),
            hoverinfo="skip",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=[x[-1]],
            y=[y[-1]],
            mode="markers",
            marker=dict(size=9, color=look.investment_value, line=dict(color=colors["surface"], width=2)),
            cliponaxis=False,
            showlegend=False,
            hoverinfo="skip",
        )
    )
    fig.add_annotation(  # the latest value, tagged on the price axis
        xref="paper",
        x=1,
        y=y[-1],
        xanchor="left",
        text=fmt_money(p.value_cents),
        showarrow=False,
        bgcolor=look.investment_value,
        borderpad=3,
        font=dict(color=colors["bg"], size=12),
    )
    tickvals, ticktext = _date_ticks(p.start, p.end)
    prices = _price_ticks(*y_range, tagged=y[-1])
    room = max((x[-1] - x[0]) * 0.015, pd.Timedelta(days=1))  # the dot sits inside, clear of the tag
    fig.update_layout(
        height=360,
        showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0, title=None),
        hovermode="x unified",
        hoverdistance=-1,  # the nearest date always answers, even between month ends
        spikedistance=-1,
        margin=dict(l=12, r=88, t=36, b=36),
        xaxis=dict(
            type="date",
            range=[x[0], x[-1] + room],
            tickmode="array",  # _date_ticks always names at least the latest value's day
            tickvals=tickvals,
            ticktext=ticktext,
            tickangle=0,  # never sideways
            showgrid=False,
            showline=False,
            hoverformat="%b %-d, %Y",
            showspikes=True,
            spikemode="across",
            spikesnap="data",
            spikethickness=1,
            spikecolor=colors["muted"],
            spikedash="solid",
            fixedrange=True,
            automargin=True,
        ),
        yaxis=dict(
            side="right",
            range=y_range,
            tickmode="array",
            tickvals=prices,
            ticktext=[f"${t:,.0f}" for t in prices],  # with array ticks plotly ignores tickprefix
            gridwidth=1,
            zeroline=False,
            showline=False,
            fixedrange=True,
            automargin=True,
        ),
    )
    return fig
