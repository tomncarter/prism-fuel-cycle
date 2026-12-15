# fuel_cycle/gpu_xml.py
"""
XML conversion for ExaSMR's OpenMC 0.13 GPU fork (Dockerfile.gpu-intel / Dockerfile.gpu-nvidia).

Standard library only: imported by gpu_bench.py and gpuq.py on the host and by
fuel_cycle.gpu_transport in the prism-openmc container.

The fork reads what OpenMC 0.15.3 exports except:
  - source <constraints><fissionable>: 0.13 has <space type="fission"> on a box instead;
  - <event_based>true</event_based> selects the GPU path;
  - a tally nuclide that no material contains is a fatal error (0.15 scores zero);
  - it returns surface and cell x mesh tallies as all zeros, and aborts on collision /
    analog estimators (2026-12-14), so only cell/energy/material track-length tallies are kept;
  - source files: 0.15 source sites carry a `time` field the 0.13 reader rejects
    (fuel_cycle.gpu_transport converts them; needs h5py).
"""
from __future__ import annotations

import xml.etree.ElementTree as ET


class ConversionError(ValueError):
    pass


def set_child(parent: ET.Element, tag: str, value) -> None:
    el = parent.find(tag)
    if el is None:
        el = ET.SubElement(parent, tag)
    el.text = str(value)


def settings_to_v013(s: ET.Element, source_file: str | None = None) -> None:
    """
    Rewrite a 0.15 <settings> root in place for the fork.  A file source (0.15:
    <source type="file" file="..."/>, 0.13: <source><file>...</file></source>) is pointed
    at source_file if given (the converted copy, relative to the run directory).
    """
    for src_el in s.findall("source"):
        if src_el.get("type") == "file" or src_el.get("file") is not None:
            path = source_file or src_el.get("file") or src_el.findtext("file")
            for a in ("type", "file", "particle"):
                src_el.attrib.pop(a, None)
            set_child(src_el, "file", path)
            continue
        cons = src_el.find("constraints")
        if cons is not None:
            other = [c.tag for c in cons if c.tag != "fissionable"]
            if other:
                raise ConversionError(f"source constraints {other} have no OpenMC 0.13 equivalent")
            if (cons.findtext("fissionable") or "").strip().lower() == "true":
                space = src_el.find("space")
                if space is None or space.get("type") != "box":
                    raise ConversionError("fissionable constraint without a box source")
                space.set("type", "fission")
            src_el.remove(cons)
    set_child(s, "event_based", "true")


def filter_tallies(tallies: ET.Element, mode: str, present: set[str] | None = None) -> list[str]:
    """
    Keep only tallies the fork scores correctly (mode "cell") or none ("none"); return the
    kept names.  present: nuclides in materials.xml; absent ones are dropped from
    <nuclides> (a tally left with none is dropped), which leaves the totals unchanged.
    """
    if present is not None:
        for t in list(tallies.findall("tally")):
            nel = t.find("nuclides")
            if nel is None:
                continue
            names = (nel.text or "").split()
            keep = [n for n in names if n == "total" or n in present]
            if not keep:
                tallies.remove(t)
            elif keep != names:
                nel.text = " ".join(keep)
    ftype = {f.get("id"): f.get("type") for f in tallies.findall("filter")}
    kept = []
    for t in list(tallies.findall("tally")):
        types = [ftype.get(i) for i in (t.findtext("filters") or "").split()]
        est = (t.findtext("estimator") or "tracklength").strip()
        ok = (mode == "cell" and est == "tracklength"
              and not any(x in ("surface", "mesh", "meshsurface") for x in types))
        if ok:
            kept.append(t.get("name") or t.get("id"))
        else:
            tallies.remove(t)
    return kept


def material_nuclides(materials: ET.Element) -> set[str]:
    return {n.get("name") for n in materials.iter("nuclide")}


def parse_keff(log_text: str) -> tuple[float, float] | None:
    """Combined k-effective (mean, 1σ) from an openmc stdout log, either version."""
    import re
    m = re.search(r"Combined k-effective\s+=\s+([\d.]+)\s+\+/-\s+([\d.]+)", log_text)
    return (float(m.group(1)), float(m.group(2))) if m else None
