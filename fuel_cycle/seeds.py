# fuel_cycle/seeds.py
"""
Random-number seeds of a cycle run: a new one for every transport, all recorded.

Before 2026-12-24 every transport used OpenMC's default seed, so the batch noise of successive solves was partly
shared (bench/batch_convergence.py).  runs/<run>/seeds.jsonl now holds one line per transport, after a first line
with the base seed:

    {"base": 1234}
    {"n": 0, "seed": 482..., "kind": "rod", "cycle": 0, "time": "..."}

Seed n depends only on (base, n), so the same base and sequence of transports repeats a run.  A resumed run continues
the count and never reuses a seed.  Statepoints also store theirs (`seed`).  A run that already has depletion results but no
seeds.jsonl (started before this) keeps the default seed to its end.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Optional

from openmc.deplete import CoupledOperator

SEED_FILE = "seeds.jsonl"


def _hash(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], "big") % (2**31 - 2) + 1


class SeedLog:
    """Draws and records seeds for one run directory.  base None: derived from the run's name."""

    def __init__(self, run_dir, base: Optional[int] = None):
        self.path = Path(run_dir).resolve() / SEED_FILE
        self._lock = threading.Lock()
        self._used: set[int] = set()
        self.n = 0
        self.active = True
        if self.path.exists():
            lines = [json.loads(x) for x in self.path.read_text().splitlines() if x.strip()]
            self.base = int(lines[0]["base"])
            if base is not None and base != self.base:
                raise ValueError(f"{self.path}: this run started with base seed {self.base}, not {base}")
            self._used = {x["seed"] for x in lines[1:]}
            self.n = max((x["n"] for x in lines[1:]), default=-1) + 1
        elif any(self.path.parent.glob("cycle_*/depletion_results.h5")):
            self.active, self.base = False, None
        else:
            self.base = _hash(self.path.parent.name) if base is None else int(base)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"base": self.base}) + "\n")

    def draw(self, kind: str, cycle: Optional[int] = None) -> Optional[int]:
        """A new seed, recorded; None (keep OpenMC's default) for a run from before seeds.jsonl."""
        if not self.active:
            return None
        with self._lock:
            seed = _hash(f"{self.base}:{self.n}")
            while seed in self._used:
                seed = seed % (2**31 - 2) + 1
            self._used.add(seed)
            with open(self.path, "a") as f:
                f.write(json.dumps({"n": self.n, "seed": seed, "kind": kind, "cycle": cycle,
                                    "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}) + "\n")
            self.n += 1
            return seed


def set_seed(settings_root, seed: Optional[int]) -> None:
    """Put `seed` in a <settings> element (no-op for None)."""
    import xml.etree.ElementTree as ET
    if seed is None:
        return
    for el in settings_root.findall("seed"):
        settings_root.remove(el)
    ET.SubElement(settings_root, "seed").text = str(seed)


def set_lib_seed(seed: Optional[int]) -> None:
    """Seed the next openmc.lib.run() in this process (no-op for None)."""
    import openmc.lib
    if seed is not None:
        openmc.lib.settings.seed = seed


class SeededCoupledOperator(CoupledOperator):
    """CPU CoupledOperator that takes a new seed for each transport from draw_seed(kind)."""

    def __init__(self, draw_seed, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._draw_seed = draw_seed

    def __call__(self, vec, source_rate):
        if source_rate != 0.0:              # zero source rate: no transport
            set_lib_seed(self._draw_seed("depletion"))
        return super().__call__(vec, source_rate)
