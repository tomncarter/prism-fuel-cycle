"""Interactive core maps (plotly): exact flat-top hexagons in the HexLattice frame.

Each assembly is a filled polygon (layout shape, so it tiles at any zoom) coloured on the
sequential blue ramp; an invisible marker per assembly carries the hover; a dummy trace draws
the colour bar.  Empty slots of the lattice are light gray.  Same geometry as
fuel_cycle.burnup_map (geometry.hexmap.axial_to_xy, circumradius pitch/sqrt(3)).
"""
from __future__ import annotations

import math
import sys

import numpy as np
import pandas as pd

from analysis import REPO
from analysis.style import GRID, INK, MUTED, SEQ_BLUE, SURFACE

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from geometry.hexmap import axial_to_xy, full_hex_coords, hex_distance  # noqa: E402

R = 1.0 / math.sqrt(3.0)
EMPTY = "#ececec"


def _hex_path(x: float, y: float, r: float) -> str:
    pts = [(x + r * math.cos(math.radians(60 * k)), y + r * math.sin(math.radians(60 * k))) for k in range(6)]
    return "M " + " L ".join(f"{a:.4f},{b:.4f}" for a, b in pts) + " Z"


def hex_map(df: pd.DataFrame, value: str, label: str, vmin: float = 0.0, vmax: float | None = None,
            title: str = "", outline_col: str = "discharged", height: int = 760):
    """
    df: one row per assembly with q, r, `value`, and optionally assembly, assembly_type,
    burnup_mwd_kg, relative_power, cycles_in_core and `outline_col` (bool: drawn with an ink ring).
    """
    import plotly.colors as pc
    import plotly.graph_objects as go

    vals = df[value].astype(float).to_numpy()
    vmax = float(np.nanmax(vals)) if vmax is None and np.isfinite(vals).any() else vmax
    scale = [[i / (len(SEQ_BLUE) - 1), c] for i, c in enumerate(SEQ_BLUE)]
    vmax = vmin + 1.0 if not np.isfinite(vmax) else vmax
    norm = np.clip((vals - vmin) / max(vmax - vmin, 1e-12), 0, 1)
    ok = np.isfinite(norm)
    sampled = iter(pc.sample_colorscale(scale, list(norm[ok])) if ok.any() else [])
    fills = [next(sampled) if good else EMPTY for good in ok]     # no value (e.g. cycle in progress)

    max_ring = max(11, int(max(hex_distance((q, r)) for q, r in zip(df.q, df.r))))
    taken = set(zip(df.q, df.r))
    shapes = []
    for q, r in full_hex_coords(max_ring):
        if (q, r) not in taken:
            x, y = axial_to_xy(q, r, 1.0)
            shapes.append(dict(type="path", path=_hex_path(x, y, R * 0.96), fillcolor=EMPTY,
                               line=dict(color=SURFACE, width=1), layer="below"))
    xs, ys = [], []
    outline = df[outline_col].astype(bool).to_numpy() if outline_col in df else np.zeros(len(df), bool)
    for (q, r), fill, ring in zip(zip(df.q, df.r), fills, outline):
        x, y = axial_to_xy(int(q), int(r), 1.0)
        xs.append(x)
        ys.append(y)
        shapes.append(dict(type="path", path=_hex_path(x, y, R * 0.96), fillcolor=fill,
                           line=dict(color=SURFACE, width=1), layer="below"))
        if ring:
            shapes.append(dict(type="path", path=_hex_path(x, y, R * 0.74), fillcolor="rgba(0,0,0,0)",
                               line=dict(color=INK, width=1.6), layer="below"))

    def col(name, fmt):
        return df[name].map(fmt) if name in df else pd.Series([""] * len(df), index=df.index)

    text = ("<b>" + col("assembly", str) + "</b><br>" + col("assembly_type", str)
            + "<br>slot (" + df["q"].astype(str) + ", " + df["r"].astype(str) + ")"
            + "<br>" + label + ": " + df[value].map(lambda v: f"{v:.3g}" if np.isfinite(v) else "n/a")
            + col("burnup_mwd_kg", lambda v: f"<br>burnup {v:.1f} MWd/kg")
            + col("relative_power", lambda v: f"<br>power ×{v:.2f} core mean" if np.isfinite(v) else "")
            + col("cycles_in_core", lambda v: f"<br>{v} cycles in core")
            + np.where(outline, "<br>discharged after this cycle", ""))
    fig = go.Figure()
    fig.add_scatter(x=xs, y=ys, mode="markers", marker=dict(size=18, opacity=0), text=text,
                    hovertemplate="%{text}<extra></extra>", showlegend=False)
    fig.add_scatter(x=[None], y=[None], mode="markers", showlegend=False, hoverinfo="skip",
                    marker=dict(colorscale=scale, cmin=vmin, cmax=vmax, color=[vmin], showscale=True,
                                colorbar=dict(title=dict(text=label, side="right", font=dict(color=INK)),
                                              tickfont=dict(color=MUTED), outlinewidth=0, thickness=14)))
    lim = (max_ring + 1) * 0.9
    fig.update_layout(shapes=shapes, title=title, height=height, plot_bgcolor=SURFACE,
                      xaxis=dict(visible=False, range=[-lim, lim], scaleanchor="y", scaleratio=1),
                      yaxis=dict(visible=False, range=[-lim, lim]), margin=dict(l=20, r=20, t=80, b=20),
                      hoverlabel=dict(bgcolor=SURFACE, bordercolor=GRID, font=dict(color=INK)))
    return fig
