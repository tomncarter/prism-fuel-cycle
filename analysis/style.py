"""Chart style shared by the notebooks: the validated reference palette (same values as
plot_axial_power / fuel_cycle.burnup_map) and a plotly template built from it.

Categorical slots are assigned in fixed order and follow the entity (series_colors),
never its rank; sequential = one blue ramp; diverging = blue <-> red around gray.
Scatter / small-multiple charts use at most the first three slots.
"""
from __future__ import annotations

CATEGORICAL = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
SEQ_BLUE = ["#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced",
            "#257de0", "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e"]
DIVERGING = ["#1757ac", "#519ced", "#b6d5f8", "#efefef", "#f9c0c0", "#ec4647", "#b71c1c"]
INK, MUTED, GRID, SURFACE = "#1f1f1f", "#6b6b6b", "#e4e4e4", "#ffffff"
FONT = "Inter, Helvetica, Arial, sans-serif"

# Fixed meanings, so a colour means the same thing in every notebook
ZONE_COLOR = {"inner_fuel": CATEGORICAL[0], "outer_fuel": CATEGORICAL[1],
              "internal_blanket": CATEGORICAL[2], "radial_blanket": CATEGORICAL[3]}
BACKEND_COLOR = {"cpu": CATEGORICAL[0], "gpu": CATEGORICAL[1]}
PHASE_ORDER = ["build", "depletion", "rod_search", "reload_search", "eoc_and_refuel", "fabrication", "other"]
PHASE_COLOR = dict(zip(PHASE_ORDER, CATEGORICAL))


def series_colors(names) -> dict:
    """Entity -> slot colour, in first-seen order; folds past 8 into gray ('Other')."""
    out = {}
    for n in names:
        if n not in out:
            out[n] = CATEGORICAL[len(out)] if len(out) < len(CATEGORICAL) else MUTED
    return out


def plotly_template():
    """A plotly template: recessive grid/axes, text inks, 2px lines, 8px markers."""
    import plotly.graph_objects as go
    t = go.layout.Template()
    t.layout = go.Layout(
        font=dict(family=FONT, color=INK, size=13),
        paper_bgcolor=SURFACE, plot_bgcolor=SURFACE, colorway=CATEGORICAL,
        title=dict(font=dict(size=16, color=INK), x=0, xanchor="left", xref="paper",
                   y=0.985, yref="container", yanchor="top"),
        xaxis=dict(gridcolor=GRID, linecolor=MUTED, tickcolor=MUTED, zeroline=False,
                   tickfont=dict(color=MUTED), title=dict(font=dict(color=INK))),
        yaxis=dict(gridcolor=GRID, linecolor=MUTED, tickcolor=MUTED, zeroline=False,
                   tickfont=dict(color=MUTED), title=dict(font=dict(color=INK))),
        legend=dict(font=dict(color=INK), bgcolor="rgba(255,255,255,0)", orientation="h",
                    y=1.02, yanchor="bottom", x=0, xanchor="left"),
        hoverlabel=dict(bgcolor=SURFACE, font=dict(color=INK), bordercolor=GRID),
        hovermode="closest", margin=dict(l=70, r=30, t=115, b=60), bargap=0.25,
    )
    t.data.scatter = [go.Scatter(line=dict(width=2), marker=dict(size=8, line=dict(width=2, color=SURFACE)))]
    t.data.bar = [go.Bar(marker=dict(line=dict(width=2, color=SURFACE)))]
    return t


def use_plotly() -> None:
    """Make the template the default for this kernel."""
    import plotly.io as pio
    pio.templates["prism"] = plotly_template()
    pio.templates.default = "prism"


def legend_below(fig, y: float = -0.18):
    """Legend under the plot: for subplot figures, whose panel titles sit where it would go."""
    fig.update_layout(legend=dict(orientation="h", y=y, yanchor="top", x=0, xanchor="left"),
                      margin=dict(b=110))
    return fig
