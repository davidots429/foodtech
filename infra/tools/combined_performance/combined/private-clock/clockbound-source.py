"""Map ClockBound client snapshots to the independent UTC enclosure contract.

This adapter does not install or call ClockBound. The executable that captures
the stream must be pinned with the daemon and contain the monotonic call
boundaries from the same reference process/host. No AWS admission is implied.
"""
from pathlib import Path
import re
import runpy
CAP=runpy.run_path(str(Path(__file__).with_name("capture-contract.py")))

M=runpy.run_path(str(Path(__file__).with_name("reference-utc-brackets.py")))
NS=1_000_000_000
FIELDS={"epoch","sequence","monotonicBeforeNs","monotonicAfterNs","earliest","latest","status"}


def utc_ns(x):
    if (type(x) is not list or len(x)!=2 or any(type(v) is not int for v in x)
            or x[0]<=0 or not 0<=x[1]<NS):
        raise ValueError("invalid ClockBound timespec")
    return x[0]*NS+x[1]


def read_trace(rows,*,epoch,source_sha256,source_verified,max_sample_width_ns,max_call_ns,expected_samples,capture_exit):
    if (type(source_verified) is not bool or not source_verified or type(source_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}",source_sha256)
            or type(epoch) is not str or not re.fullmatch(r"[0-9a-f]{32}",epoch)
            or any(type(x) is not int or x<=0 for x in (max_sample_width_ns,max_call_ns))):
        raise ValueError("pinned synchronized ClockBound source required")
    if (type(expected_samples) is not int or not 2<=expected_samples<=CAP["SAMPLES"]
            or type(capture_exit) is not int or capture_exit!=0):
        raise ValueError("ClockBound capture did not finish successfully")
    signals=[]
    previous=0
    for item in rows:
        if len(signals)>=30000:
            raise ValueError("too many ClockBound samples")
        if (type(item) is not dict or set(item)!=FIELDS or item["epoch"]!=epoch
                or item["status"]!="SYNCHRONIZED" or type(item["sequence"]) is not int
                or item["sequence"]!=previous+1):
            raise ValueError("unknown, missing, switched or unsynchronized ClockBound sample")
        previous=item["sequence"]
        earliest,latest=utc_ns(item["earliest"]),utc_ns(item["latest"])
        if earliest>latest or latest-earliest>max_sample_width_ns:
            raise ValueError("ClockBound uncertainty too large")
        # A local read's true UTC time lies inside this source interval.
        # Map to a symmetric receipt, rounding outwards if its width is odd.
        middle=(earliest+latest)//2
        radius=max(middle-earliest,latest-middle)
        signals.append(M["Receipt"](epoch,source_sha256,str(previous),item["monotonicBeforeNs"],item["monotonicAfterNs"],
                                    middle,middle,radius))
    if previous!=expected_samples:
        raise ValueError("incomplete ClockBound capture")
    return M["Trace"](signals,epoch=epoch,source=source_sha256,
                      rtt_limit_ns=max_call_ns,error_limit_ns=(max_sample_width_ns+1)//2)
