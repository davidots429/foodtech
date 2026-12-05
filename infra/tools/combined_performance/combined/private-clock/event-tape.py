"""Bind original Python observers' millisecond stamps to conservative monotonic intervals."""
from collections import deque
from threading import Lock
import time

# Only timestamps taken inside the Python process may use this tape. In
# particular, browser renderer or C# timestamps must use their own taps.
FIELDS={
    "GENERIC_INGRESS": ("observedMs",),
    "GENERIC_DDB": ("sentMs","ackMs"),
    "JEYUK_DDB": ("observedMs","sentMs","ackMs"),
    "CUSTOMER_API_DONE": ("readyMs","completedMs"),
}


class EventTape:
    def __init__(self, *, wall=time.time_ns, monotonic=time.monotonic_ns, capacity=8192):
        if type(capacity) is not int or not 16<=capacity<=50000:
            raise ValueError("invalid run tape capacity")
        self.wall,self.monotonic=wall,monotonic
        self.rows=deque(maxlen=capacity)
        self.indices={}
        self.lock=Lock()
        self.last_wall=None

    def now(self):
        # Preserve what the caller previously received. The lock does not
        # extend around application callbacks, queue I/O or network calls.
        with self.lock:
            low=self.monotonic()
            output=self.wall()//1_000_000
            high=self.monotonic()
            if high<low or high-low>5_000_000 or self.last_wall is not None and output<self.last_wall:
                raise ValueError("unstable local timestamp capture")
            evict=self.rows[0] if len(self.rows)==self.rows.maxlen else None
            self.rows.append(output)
            a,_=self.indices.get(output,(low,high))
            self.indices[output]=(a,high)
            if evict is not None and self.rows[0]!=evict:
                del self.indices[evict]
            self.last_wall=output
            return output

    def pin(self, frame):
        required=FIELDS.get(frame.get("kind"))
        if required is None:
            raise ValueError("this event needs its own producer clock tap")
        stamps={k:frame[k] for k in required}
        if any(type(a) is not int for a in stamps.values()):
            raise ValueError("noninteger event timestamp")
        results={}
        with self.lock:
            for key,stamp in stamps.items():
                bounds=self.indices.get(stamp)
                if bounds is None:
                    raise ValueError("no exact observed wall timestamp on this process")
                lo,hi=bounds
                if hi-lo>10_000_000:
                    raise ValueError("ambiguous event timestamp or clock step")
                results[key]=[lo,hi]
        return results

    def augment(self, emit):
        def stash(frame):
            if frame.get("kind") in FIELDS:
                if "causalMonoNs" in frame:
                    raise ValueError("unexpected supplied clock field")
                frame=dict(frame,causalMonoNs=self.pin(frame))
            return emit(frame)
        return stash
