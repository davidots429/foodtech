"""Offline candidate for cross-task elapsed times, without assuming network symmetry."""
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor
import re

NANO = 1_000_000_000


@dataclass(frozen=True)
class Interval:
    lower: int
    upper: int

    def __post_init__(self):
        if type(self.lower) is not int or type(self.upper) is not int or self.lower > self.upper:
            raise ValueError("empty or invalid interval")

    def intersect(self, other):
        return Interval(max(self.lower, other.lower), min(self.upper, other.upper))


@dataclass(frozen=True)
class Exchange:
    # These identifiers must be bound by an authenticated transport and a task-owned log.
    run: str
    client: str
    reference_epoch: str
    nonce: str
    send: int
    ref_receive: int
    ref_send: int
    receive: int


def _check(e, identity, *, max_rtt_ns):
    if (e.run, e.client, e.reference_epoch) != identity or not re.fullmatch(r"[0-9a-f]{32}", e.nonce):
        raise ValueError("scope or nonce mismatch")
    t = (e.send, e.ref_receive, e.ref_send, e.receive)
    if any(type(x) is not int or x <= 0 for x in t):
        raise ValueError("bad monotonic reading")
    if not 0 < e.receive-e.send <= max_rtt_ns or e.ref_send < e.ref_receive:
        raise ValueError("invalid local or remote chronology")


def event_bracket(at, before, after, *, identity, relative_rate_ppb, stamp_uncertainty_ns,
                  max_rtt_ns=80_000_000, max_span_ns=2_000_000_000, max_width_ns=100_000_000):
    # The caller must establish the bound on the rate difference. The exchange
    # itself does not prove this assumption, nor does it prove peer identity.
    cfg = (at, relative_rate_ppb, stamp_uncertainty_ns, max_rtt_ns, max_span_ns, max_width_ns)
    if any(type(x) is not int for x in cfg) or not 0 <= relative_rate_ppb < NANO or stamp_uncertainty_ns < 0:
        raise ValueError("invalid timing bound")
    for e in (before, after):
        _check(e, identity, max_rtt_ns=max_rtt_ns)
    if before.nonce == after.nonce:
        raise ValueError("replayed clock probe")
    if not before.receive <= at <= after.send or after.receive-before.send > max_span_ns:
        raise ValueError("event is not tightly bracketed")
    if before.ref_send > after.ref_receive:
        raise ValueError("reference epoch went backwards")

    def bound(e):
        # Forward delays cannot be negative, so offset <= ref_receive - send.
        # Reverse delays cannot be negative, so offset >= ref_send - receive.
        # Transport asymmetry and endpoint processing do not shift these bounds.
        dist = max(abs(at-e.receive), abs(at-e.send))
        wiggle = 2*stamp_uncertainty_ns + ceil(Fraction(dist*relative_rate_ppb,NANO))
        return Interval(e.ref_send-e.receive-wiggle,e.ref_receive-e.send+wiggle)

    overlap = bound(before).intersect(bound(after))
    if overlap.upper-overlap.lower > max_width_ns:
        raise ValueError("clock interval too wide")
    return Interval(at+overlap.lower,at+overlap.upper)


def protocol_only_bracket(at, before, after, *, identity, stamp_uncertainty_ns,
                          max_rtt_ns=80_000_000, max_width_ns=100_000_000):
    """Enclose by message causality, without assuming a client clock rate.

    The local clock is used only to establish order. The reference sent
    the first reply before the event and received the next poll after it.
    """
    if any(type(x) is not int for x in (at,stamp_uncertainty_ns,max_rtt_ns,max_width_ns)) or stamp_uncertainty_ns<0:
        raise ValueError("invalid timing bound")
    for e in (before,after): _check(e,identity,max_rtt_ns=max_rtt_ns)
    if before.nonce==after.nonce or not before.receive<=at<=after.send:
        raise ValueError("replayed or non-bracketing samples")
    if before.ref_send>after.ref_receive:
        raise ValueError("reference epoch went backwards")
    interval=Interval(before.ref_send-stamp_uncertainty_ns,after.ref_receive+stamp_uncertainty_ns)
    if interval.upper-interval.lower>max_width_ns:
        raise ValueError("clock interval too wide")
    return interval


def elapsed(source, end, *, reference_rate_ppb):
    if type(reference_rate_ppb) is not int or not 0 <= reference_rate_ppb < NANO:
        raise ValueError("reference rate bound required")
    lower = end.lower-source.upper
    upper = end.upper-source.lower
    if upper < 0:
        raise ValueError("observation contradicts causal order")
    return Interval(floor(Fraction(max(lower,0)*NANO,NANO+reference_rate_ppb)),
                    ceil(Fraction(upper*NANO,NANO-reference_rate_ppb)))


def verdict(interval, threshold_ns):
    if type(threshold_ns) is not int or threshold_ns <= 0:
        raise ValueError("invalid threshold")
    if interval.upper <= threshold_ns:
        return "PASS"
    if interval.lower > threshold_ns:
        return "FAIL"
    return "INCONCLUSIVE"
