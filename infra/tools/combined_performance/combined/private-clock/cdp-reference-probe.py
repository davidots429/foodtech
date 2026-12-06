"""Sample renderer and visibility in one CDP evaluation, with a private outer clock."""
from pathlib import Path
from types import SimpleNamespace
from time import time_ns
import asyncio
import re
import runpy

D=Path(__file__).resolve().parent
t=SimpleNamespace(**runpy.run_path(str(D/"local-clock-transport.py")))
r=SimpleNamespace(**runpy.run_path(str(D/"browser-causal-anchor.py")))


class RendererProbe:
    def __init__(self, reader, writer, run, role="chrome", *, snapshot_limit=900):
        self.reader,self.writer,self.run,self.role=reader,writer,run,role
        if type(snapshot_limit) is not int or not 1<=snapshot_limit<=3000:
            raise ValueError("bad bounded renderer probe budget")
        self.snapshot_limit=snapshot_limit
        self.seq=0
        self.reference_epoch=None

    async def exchange(self):
        self.seq+=1
        e=await t.exchange(self.reader,self.writer,run=self.run,role=self.role,seq=self.seq,
                           expected_epoch=self.reference_epoch,trace_type=r.m.Exchange)
        self.reference_epoch=e.reference_epoch
        return e

    async def observe(self, cdp, target, *, deadline_ms):
        if type(target) is not int or not 1<=target<=30:
            raise ValueError("bad synthetic browser target")
        snapshots=[]
        row=None
        doc=None; attempts=0; skipped=0
        expr=("(function(){const o=window.observeFixture;"
              "if(!o)return null;return {rendererNs:o.rendererNs(),documentEpoch:o.documentEpoch,"
              "foreground:document.visibilityState==='visible',row:o.observations["+str(target)+"]||null};})()")
        while time_ns()//1_000_000 < deadline_ms:
            before=await self.exchange()
            at_open=t.monotonic()
            quote=await cdp("Runtime.evaluate",{"expression":expr,"returnByValue":True,"awaitPromise":True})
            at_return=t.monotonic()
            after=await self.exchange()
            snap=quote["result"].get("value")
            if not snap or not re.fullmatch(r"[a-f0-9-]{36}",snap["documentEpoch"]):
                raise ValueError("renderer observer document missing")
            attempts+=1
            if attempts>self.snapshot_limit:
                raise ValueError("renderer probe budget exceeded")
            if doc is None:
                doc=snap["documentEpoch"]
            if snap["documentEpoch"]!=doc or snap["foreground"] is not True:
                raise ValueError("navigation or visibility changed the renderer clock")
            if any(not 0 < e.receive-e.send <= 80_000_000 for e in (before,after)):
                skipped+=1
                await asyncio.sleep(.02)
                continue
            try:
                observed=r.anchor(document_epoch=snap["documentEpoch"],renderer_ns=snap["rendererNs"],
                              before=before,after=after,local_cdp_open_ns=at_open,local_cdp_return_ns=at_return,
                              role_identity=(self.run,self.role,self.reference_epoch),foreground=snap["foreground"])
            except ValueError as e:
                if str(e)!="clock interval too wide":
                    raise
                skipped+=1
                await asyncio.sleep(.02)
                continue
            snapshots.append(observed)
            if snap["row"] is not None:
                row=snap["row"]
                if row.get("documentEpoch")!=observed.document_epoch:
                    raise ValueError("stale marker from another document")
                if observed.renderer_ns>row["firstVisibleRendererNs"]:
                    transition=r.visible_transition(row["lastAbsentRendererNs"],row["firstVisibleRendererNs"],
                                                    observed.document_epoch,snapshots)
                    absent=r.renderer_bracket(row["lastAbsentRendererNs"],observed.document_epoch,snapshots)
                    present=r.renderer_bracket(row["firstVisibleRendererNs"],observed.document_epoch,snapshots)
                    received=None
                    if "receivedRendererNs" in row:
                        x,y=row["receivedRendererNs"]
                        if type(x) is not int or type(y) is not int or not x<=y<=row["firstVisibleRendererNs"]:
                            raise ValueError("invalid original browser response boundary")
                        a=r.renderer_bracket(x,observed.document_epoch,snapshots)
                        b=r.renderer_bracket(y,observed.document_epoch,snapshots)
                        if b.upper-a.lower>100_000_000:
                            raise ValueError("browser response observation interval too wide")
                        received=[a.lower,b.upper]
                    return row|{"causalTransitionNs":[transition.lower,transition.upper],"causalReceivedNs":received,
                                "causalAbsentNs":[absent.lower,absent.upper],
                                "causalVisibleNs":[present.lower,present.upper],
                                "causalAbsentWidthNs":absent.upper-absent.lower,
                                "causalVisibleWidthNs":present.upper-present.lower,
                                "rendererAnchors":len(snapshots),"unqualifiedRendererProbes":skipped}
            await asyncio.sleep(.02)
        raise TimeoutError("required browser marker or both anchors missing")
