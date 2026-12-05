"""Keep browser-originated DOM event times separate from CDP callback time."""
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path
import runpy

m=SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("monotonic-causal-bracket.py"))))

@dataclass(frozen=True)
class Snapshot:
    document_epoch: str
    renderer_ns: int
    outer: m.Interval
    foreground: bool


def anchor(*, document_epoch, renderer_ns, before, after, local_cdp_open_ns, local_cdp_return_ns,
           role_identity, foreground):
    if (not isinstance(document_epoch,str) or not document_epoch or type(renderer_ns) is not int
            or renderer_ns<0 or foreground is not True
            or not before.receive<=local_cdp_open_ns<=local_cdp_return_ns<=after.send):
        raise ValueError("unqualified browser document or CDP order")
    bracket=m.protocol_only_bracket(local_cdp_open_ns,before,after,identity=role_identity,stamp_uncertainty_ns=0)
    return Snapshot(document_epoch,renderer_ns,bracket,foreground)


def renderer_bracket(event_ns, document_epoch, snapshots, *, max_width_ns=100_000_000):
    if type(event_ns) is not int or event_ns<0 or not document_epoch or len(snapshots)<2:
        raise ValueError("missing document anchors")
    if not all(s.document_epoch==document_epoch and s.foreground is True for s in snapshots):
        raise ValueError("document or foreground changed")
    if any(a.renderer_ns>=b.renderer_ns or a.outer.lower>b.outer.lower or a.outer.upper>b.outer.upper
           for a,b in zip(snapshots,snapshots[1:])):
        raise ValueError("renderer clock anchors out of order")
    # Strict inequalities also prevent accepting equality caused by browser
    # timer quantization. Do not use the time we read the observation in Python.
    before=[x for x in snapshots if x.renderer_ns<event_ns]
    after=[x for x in snapshots if x.renderer_ns>event_ns]
    if not before or not after:
        raise ValueError("no prior and subsequent browser clock anchors")
    window=m.Interval(before[-1].outer.lower,after[0].outer.upper)
    if window.upper-window.lower>max_width_ns:
        raise ValueError("browser observation interval too wide")
    return window


def visible_transition(last_absent_ns, first_visible_ns, document_epoch, snapshots):
    if last_absent_ns>=first_visible_ns:
        raise ValueError("visibility boundary not ordered")
    last=renderer_bracket(last_absent_ns,document_epoch,snapshots)
    first=renderer_bracket(first_visible_ns,document_epoch,snapshots)
    return m.Interval(last.lower,first.upper)
