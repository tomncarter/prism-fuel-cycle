# fuel_cycle/shuffle.py
"""
Loading patterns: where each assembly that stays in core goes at a refuelling,
and which slots are left for fresh fuel.

No OpenMC dependency.  Moves stay within one assembly type (inner drivers stay
inner, so the TRU zoning holds) and act on whole 3-fold symmetry groups: the
three slots related by 120-degree rotation (the rod / USS / GEM layout is
3-fold symmetric) move together, so a symmetric core stays symmetric.  Rod,
GEM, source and blanket positions never move; blankets stay in place.

Strategies (STRATEGIES):
  in_place     fresh fuel into the vacated slot, nothing moves (the pre-2026-12 behaviour)
  out_in       fresh fuel at the periphery of its zone; the more burned an
               assembly, the further in it moves
  low_leakage  the most burned assemblies on the zone periphery; the rest placed
               as in `flatten` (fresh fuel mid-zone rather than at the edge)
  flatten      importance-ranked: the most reactive assemblies (fresh, then
               least burned) into the slots that made the least power last
               cycle, the most burned into the hottest slots.  scatter > 0 adds a
               penalty for reactive neighbours, so fresh fuel is not clustered.
               cycle_runner screens candidate_plans() by transport and keeps the
               lowest peak (CycleRunner._screen_patterns)

Why flatten alone fails (2026-12-19, breakeven k103, 20 cycles): sorting every batch by
importance puts like-aged fuel together (52 % of a fresh driver's neighbours fresh vs 13 %
in place), and a slot's flux rises ~1 %/% with its neighbours' fissile content, so the
fresh cluster makes its own peak: 1.55 × driver mean vs 1.35 in place.  A local
first-order power predictor fitted to those runs ranked the strategies backwards, hence
transport screening rather than a predictor.

"Burned" is the FIMA the cycle runner records at each EOC; "importance" is
last cycle's relative power per slot (CycleState.slot_power), with ring
distance as the fallback before any cycle has run.

A plan is a ShufflePlan; cycle_runner applies it and writes it to
cycle_NNN/shuffle.json, which fuel_cycle.shuffle_map draws.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from core_maps.loader import rotate60
from geometry.hexmap import hex_distance

STRATEGIES = ("in_place", "out_in", "low_leakage", "flatten")


@dataclass
class ShufflePlan:
    strategy: str
    moves: dict = field(default_factory=dict)        # assembly id -> new slot id (only real moves)
    fresh_slots: list = field(default_factory=list)  # slot ids left for fresh assemblies
    symmetric: bool = True                           # False when groups could not be kept whole

    def to_dict(self, in_core: dict, slots: dict, discharged: list | None = None) -> dict:
        """JSON form with coordinates, for shuffle.json."""
        qr = lambda sid: list(slots[sid])
        return dict(
            strategy=self.strategy, symmetric=self.symmetric,
            moves=[dict(assembly=a, type=in_core[a].assembly_type,
                        from_slot=in_core[a].position_id, to_slot=s,
                        **{"from": qr(in_core[a].position_id), "to": qr(s)},
                        cycles_in_core=in_core[a].cycles_in_core, fima=in_core[a].fima)
                   for a, s in sorted(self.moves.items())],
            stay=[dict(assembly=a, slot=e.position_id, at=qr(e.position_id),
                       cycles_in_core=e.cycles_in_core, fima=e.fima)
                  for a, e in sorted(in_core.items()) if a not in self.moves],
            fresh=[dict(slot=s, at=qr(s)) for s in self.fresh_slots],
            discharged=discharged or [],
        )


# ---------------------------------------------------------------------------
# symmetry groups
# ---------------------------------------------------------------------------

def _images(qr):
    return [rotate60(*qr, 2 * k) for k in range(3)]


def symmetry_groups(slot_qr: dict) -> list[list[str]]:
    """
    Partition slot ids into 120-degree rotation groups, each ordered by rotation
    (member k = rotate(member 0, 120 k)).  A slot whose images aren't all slots
    of the same set forms its own group.
    """
    by_qr = {tuple(v): k for k, v in slot_qr.items()}
    seen, groups = set(), []
    for sid in sorted(slot_qr, key=lambda s: (hex_distance(tuple(slot_qr[s])), slot_qr[s])):
        if sid in seen:
            continue
        canon = min(_images(tuple(slot_qr[sid])))
        imgs = _images(canon)
        if all(i in by_qr for i in imgs) and len(set(imgs)) == 3:
            g = [by_qr[i] for i in imgs]
        else:
            g = [sid]
        seen.update(g)
        groups.append(g)
    return groups


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------

def _ring(slot_qr, g):
    return sum(hex_distance(tuple(slot_qr[s])) for s in g) / len(g)


def _importance(slot_qr, slot_power, g):
    if slot_power and all(s in slot_power for s in g):
        return sum(slot_power[s] for s in g) / len(g)
    return -_ring(slot_qr, g)      # no power yet: inner slots count as hotter


def plan_shuffle(strategy: str, in_core: dict, slot_qr: dict, slot_type: dict,
                 slot_power: dict | None = None, types=None, scatter: float = 0.0) -> ShufflePlan:
    """
    in_core:   assembly id -> InCoreEntry, after this refuelling's discharge
    slot_qr:   slot id -> (q, r) for every fuel slot
    slot_type: slot id -> assembly type
    types:     assembly types to shuffle (others stay in place); default all
    scatter:   flatten only: weight of the reactive-neighbour penalty (0 = pure sort)
    """
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown shuffle strategy {strategy!r}; choose from {STRATEGIES}")
    plan = ShufflePlan(strategy)
    occupied = {e.position_id for e in in_core.values()}
    placed: dict = {}            # (q, r) -> reactivity (1 fresh .. 0 most burned) of what goes there
    fima_max = max((e.fima for e in in_core.values()), default=0.0) or 1.0
    for t in sorted(set(slot_type.values())):
        t_slots = {s: slot_qr[s] for s in slot_qr if slot_type[s] == t}
        vacant = [s for s in t_slots if s not in occupied]
        if strategy == "in_place" or (types is not None and t not in types):
            plan.fresh_slots += sorted(vacant)
            continue
        _plan_type(plan, strategy, t_slots, in_core, slot_power or {}, vacant,
                   scatter=scatter, placed=placed, fima_max=fima_max)
    return plan


def candidate_plans(in_core: dict, slot_qr: dict, slot_type: dict, slot_power: dict | None = None,
                    types=None, scatters=(1.0, 3.0)) -> dict:
    """The loading patterns flatten screens: name -> ShufflePlan."""
    out = {"in_place": plan_shuffle("in_place", in_core, slot_qr, slot_type, slot_power, types),
           "low_leakage": plan_shuffle("low_leakage", in_core, slot_qr, slot_type, slot_power, types),
           "flatten_sorted": plan_shuffle("flatten", in_core, slot_qr, slot_type, slot_power, types)}
    for x in scatters:
        out[f"flatten_scatter{x:g}"] = plan_shuffle("flatten", in_core, slot_qr, slot_type, slot_power,
                                                     types, scatter=x)
    return out


NEIGHBOURS = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1))


def _neighbour_reactivity(g, t_slots, placed) -> float:
    """Mean over the group's slots of the summed reactivity already placed next to them."""
    tot = 0.0
    for s in g:
        q, r = t_slots[s]
        tot += sum(placed.get((q + dq, r + dr), 0.0) for dq, dr in NEIGHBOURS)
    return tot / len(g)


def _plan_type(plan, strategy, t_slots, in_core, slot_power, vacant, scatter=0.0, placed=None,
               fima_max=1.0):
    groups = symmetry_groups(t_slots)
    at = {e.position_id: mid for mid, e in in_core.items()}
    # a unit = what moves together: the assemblies of one symmetry group (None = fresh)
    units, whole = [], True
    for g in groups:
        members = [at.get(s) for s in g]
        if all(m is None for m in members):
            units.append(("fresh", g, members))
        elif all(m is not None for m in members):
            units.append(("burned", g, members))
        else:
            whole = False
            break
    if not whole:   # mixed groups (an old, asymmetric stagger): place assemblies one by one
        plan.symmetric = False
        groups = [[s] for s in t_slots]
        units = [("fresh" if at.get(s) is None else "burned", [s], [at.get(s)]) for s in t_slots]

    burn = lambda u: (-1.0 if u[0] == "fresh"
                      else sum(in_core[m].fima for m in u[2]) / len(u[2])
                      + 1e-3 * sum(in_core[m].cycles_in_core for m in u[2]))
    ring = {tuple(g): _ring(t_slots, g) for g in groups}
    imp = {tuple(g): _importance(t_slots, slot_power, g) for g in groups}
    by_size: dict[int, tuple[list, list]] = {}
    for u in units:
        by_size.setdefault(len(u[1]), ([], []))[0].append(u)
    for g in groups:
        by_size.setdefault(len(g), ([], []))[1].append(g)

    for size, (us, gs) in by_size.items():
        if strategy == "out_in":        # fresh outermost, most burned innermost
            gs = sorted(gs, key=lambda g: -ring[tuple(g)])
            us = sorted(us, key=burn)
            pairs = list(zip(us, gs))
        elif strategy == "flatten" and scatter > 0.0:
            # most reactive first; each takes the slot group with the lowest importance rank
            # + scatter × reactivity already placed around it (fresh = 1, most burned = 0)
            order = sorted(gs, key=lambda g: imp[tuple(g)])
            rank = {tuple(g): i / max(len(order) - 1, 1) for i, g in enumerate(order)}
            free = list(order)
            pairs = []
            for u in sorted(us, key=burn):
                g = min(free, key=lambda g: rank[tuple(g)]
                        + scatter * _neighbour_reactivity(g, t_slots, placed) / 6.0)
                free.remove(g)
                pairs.append((u, g))
                react = 1.0 if u[0] == "fresh" else max(
                    0.0, 1.0 - sum(in_core[m].fima for m in u[2]) / len(u[2]) / fima_max)
                for s in g:
                    placed[tuple(t_slots[s])] = react
        elif strategy == "flatten":     # most reactive into the coolest slots
            gs = sorted(gs, key=lambda g: imp[tuple(g)])
            us = sorted(us, key=burn)
            pairs = list(zip(us, gs))
        else:                           # low_leakage
            # the oldest batch (entering its last cycle) goes to the zone edge
            age = lambda u: min(in_core[m].cycles_in_core for m in u[2])
            burned = [u for u in us if u[0] == "burned"]
            oldest = max((age(u) for u in burned), default=0)
            us_old = sorted((u for u in burned if age(u) == oldest), key=lambda u: -burn(u))
            gs_out = sorted(gs, key=lambda g: -ring[tuple(g)])
            edge = list(zip(us_old, gs_out))
            used_u = {id(u) for u, _ in edge}
            used_g = {tuple(g) for _, g in edge}
            rest_g = sorted((g for g in gs if tuple(g) not in used_g), key=lambda g: imp[tuple(g)])
            rest_u = sorted((u for u in us if id(u) not in used_u), key=burn)
            pairs = edge + list(zip(rest_u, rest_g))
        for (kind, old_g, members), new_g in pairs:
            if kind == "fresh":
                plan.fresh_slots += list(new_g)
                continue
            # member k of the old group goes to member k of the new one: rotation is preserved
            for m, s in zip(members, new_g):
                if in_core[m].position_id != s:
                    plan.moves[m] = s


def apply_plan(plan: ShufflePlan, in_core: dict, slot_qr: dict) -> None:
    """Move the assemblies in place (position_id, q, r)."""
    taken = {}
    for mid, sid in plan.moves.items():
        e = in_core[mid]
        e.position_id = sid
        e.q, e.r = slot_qr[sid]
    for mid, e in in_core.items():
        if e.position_id in taken:
            raise RuntimeError(f"shuffle put {mid} and {taken[e.position_id]} in {e.position_id}")
        taken[e.position_id] = mid
    clash = set(plan.fresh_slots) & set(taken)
    if clash:
        raise RuntimeError(f"shuffle left assemblies in slots marked fresh: {sorted(clash)}")


def symmetric_stagger(in_core: dict, slot_qr: dict, n_batches, family=None) -> None:
    """
    Startup ages dealt per symmetry group (all three members get the same age),
    round-robin within each type, ring by ring, so every refuelling discharges
    whole groups.  n_batches: assembly type -> max_cycles_in_core.

    family: assembly type -> key (e.g. "driver"/"blanket"); types sharing a key and a
    batch count share one tally of groups per age, and each type's round-robin starts at
    the age with the fewest groups so far.  Without it (before 2026-12-21) every type
    started at age 0, so each type's leftover groups piled into the same batches:
    the PRISM drivers (4 inner + 32 outer groups) reloaded 11/12/13 groups in turn and
    EOEC k swung with that 3-cycle period in every shuffle strategy.
    """
    by_slot = {e.position_id: e for e in in_core.values()}
    tally: dict = {}
    for t in sorted({e.assembly_type for e in in_core.values()}):
        t_slots = {s: slot_qr[s] for s, e in by_slot.items() if e.assembly_type == t}
        n = n_batches(t)
        counts = tally.setdefault((family(t) if family else t, n), [0] * n)
        start = min(range(n), key=lambda a: (counts[a], a))
        for i, g in enumerate(symmetry_groups(t_slots)):
            age = (start + i) % n
            counts[age] += 1
            for s in g:
                by_slot[s].cycles_in_core = age
