"""Derive a reviewable exact-key manifest without minting browser credentials or writing data."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from uuid import UUID, uuid5
import json
import sys


def plan(run):
    root = UUID(run)
    if str(root) != run or root.int == 0 or root.version != 4:
        raise ValueError("canonical random run UUID required")

    def uid(label):
        return str(uuid5(root, label))

    subjects = [uid("jeyuk/customer/owner"), uid("jeyuk/customer/other")]
    stores = ["ftprobe_" + urlsafe_b64encode(sha256(f"{run}/session-storage/{i}".encode()).digest()).decode()[:35]
              for i in (1, 2)]
    phases = ["normal", "sustained", "burst"]
    jobs, data, cook, events = [], [], [], []
    core_paths = []
    for phase in phases:
        job = uid(f"jeyuk/{phase}/job")
        fixture = f"ft-combined-{run}-{phase}"
        p = f"JEYUK#{fixture}"
        jp = f"SCOPE#USER#{subjects[0]}#JOB#{job}"
        other = f"SCOPE#USER#{subjects[1]}#JOB#{job}"
        jobs.append({"phase":phase, "job":job, "fixture":fixture, "owner":subjects[0], "displaySecond":30})
        data.extend((p, sk) for sk in ("SOURCE#REVISION", "STATE"))
        cook.extend(((p, "BINDING"), (jp, "META")))
        core_paths.extend(({"pk":jp, "sk":s, "expect":"optional-read-only"}
                           for s in ("ASSESSMENT#CURRENT", "PROCESS#LATEST_RESTATED")))
        core_paths.extend(({"pk":other, "sk":s, "expect":"absent"}
                           for s in ("META", "ASSESSMENT#CURRENT")))
        for n in range(1, 31):
            events.append({"event":uid(f"jeyuk/{phase}/sample/{n}"), "fixture":fixture, "second":n,
                           "job":job, "owner":subjects[0]})
            data.extend(((p, f"RAW#{n:06d}"), (p, f"ASSESSMENT#{n:06d}")))
            cook.append((jp, f"EVENT#JEYUK#{n:06d}"))
    cook.append((f"SCOPE#USER#{subjects[0]}#JOBS", "HISTORY#REVISION"))
    auth = [f"USER#{owner}" for owner in subjects] + [f"FTPROBE#SESSION#{id_}" for id_ in stores]
    if len(auth) != 4 or len(set(data)) != 186 or len(set(cook)) != 97:
        raise RuntimeError("unexpected owned key cardinality")
    return {"run":run, "subjects":subjects, "storageIds":stores, "jobs":jobs, "events":events,
            "owned": {"foodtech-auth-sessions-dev":[{"pk":p} for p in auth],
                      "foodtech-data-flow-dev":[{"pk":p,"sk":s} for p,s in data],
                      "foodtech-cooking-jobs-dev":[{"pk":p,"sk":s} for p,s in cook]},
            "coreReadProbesNotOwned":core_paths,
            "displayEvents":[r["event"] for r in events if r["second"]==30],
            "awsCalls":0,"containsBrowserCredentials":False}


if __name__ == "__main__":
    print(json.dumps(plan(sys.argv[1]), indent=2))
