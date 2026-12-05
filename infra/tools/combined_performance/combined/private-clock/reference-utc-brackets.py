"""Candidate UTC enclosure using independently qualified clock receipts.

No network, rates, or claimed AWS qualification. The caller must authenticate
the reference source and establish the reported UTC error envelope. Only the
anchor's monotonic timeline is compared; caller or workload UTC is not used.
"""
from bisect import bisect_left,bisect_right
from dataclasses import dataclass


@dataclass(frozen=True)
class Receipt:
    epoch: str
    source: str
    nonce: str
    outbound_ns: int
    inbound_ns: int
    remote_receive_utc_ns: int
    remote_transmit_utc_ns: int
    remote_error_ns: int


class Trace:
    def __init__(self,rows,*,epoch,source,rtt_limit_ns=40_000_000,error_limit_ns=10_000_000):
        if not isinstance(epoch,str) or not epoch or not isinstance(source,str) or not source:
            raise ValueError("reference identity required")
        if any(type(x) is not int or x<=0 for x in (rtt_limit_ns,error_limit_ns)):
            raise ValueError("invalid reference limits")
        self.rows=tuple(rows)
        if not 2<=len(self.rows)<=30000:
            raise ValueError("invalid reference receipt count")
        seen=set()
        previous=None
        for x in self.rows:
            numbers=(x.outbound_ns,x.inbound_ns,x.remote_receive_utc_ns,x.remote_transmit_utc_ns,x.remote_error_ns)
            if (x.epoch!=epoch or x.source!=source or type(x.nonce) is not str or not x.nonce or x.nonce in seen
                    or any(type(a) is not int for a in numbers) or not 0<x.inbound_ns-x.outbound_ns<=rtt_limit_ns
                    or not 0<x.outbound_ns or not 0<x.remote_receive_utc_ns<=x.remote_transmit_utc_ns
                    or not 0<=x.remote_error_ns<=error_limit_ns):
                raise ValueError("foreign, duplicate or unqualified time receipt")
            if previous is not None:
                if previous.inbound_ns>=x.outbound_ns:
                    raise ValueError("overlapping reference polls")
                if previous.remote_transmit_utc_ns-previous.remote_error_ns>x.remote_receive_utc_ns+x.remote_error_ns:
                    raise ValueError("absolute reference went backwards beyond error bound")
            previous=x
            seen.add(x.nonce)
        self.epoch,self.source=epoch,source
        self.sends=tuple(x.outbound_ns for x in self.rows)
        self.receives=tuple(x.inbound_ns for x in self.rows)

    def enclose(self,lower_ns,upper_ns,*,epoch,max_utc_width_ns):
        if (epoch!=self.epoch or type(lower_ns) is not int or type(upper_ns) is not int
                or not 0<lower_ns<=upper_ns or type(max_utc_width_ns) is not int or max_utc_width_ns<=0):
            raise ValueError("invalid event interval or reference epoch")
        before=bisect_right(self.receives,lower_ns)-1
        after=bisect_left(self.sends,upper_ns)
        if before<0 or after>=len(self.rows) or before>=after:
            raise ValueError("no prior and subsequent reference receipts")
        x,y=self.rows[before],self.rows[after]
        low=x.remote_transmit_utc_ns-x.remote_error_ns
        high=y.remote_receive_utc_ns+y.remote_error_ns
        if not 0<low<=high or high-low>max_utc_width_ns:
            raise ValueError("UTC bracket missing or too wide")
        return low,high
