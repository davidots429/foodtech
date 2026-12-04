"""Pure planning for the same-window trial, without AWS credentials or actions."""
from uuid import UUID


def schedule(run, base_ms, now_ms):
    if not all(type(v) is int for v in (base_ms,now_ms)) or not 30_000 <= base_ms-now_ms <= 180_000:
        raise ValueError("base must leave 30–180 seconds for task readiness")
    return frozen_windows(run, base_ms)


def frozen_windows(run, base_ms):
    uid = UUID(run)
    if str(uid) != run or uid.version != 4:
        raise ValueError("expected one canonical trial ID")
    if type(base_ms) is not int or base_ms <= 0:
        raise ValueError("invalid frozen UTC base")
    phases = []
    for name, offset, port, rate, count, load_delta in (("normal",0,8443,13,130,20_000),
                                                       ("sustained",75_000,8444,26,260,20_000),
                                                       ("burst",150_000,8445,100,100,29_500)):
        start = base_ms + offset
        phases.append({"phase":name,"mockPort":port,"mockStartMs":start,"firstSampleMs":start+1000,
                       "lastSampleMs":start+30000,"designatedSecond":30,"loadStartMs":start+load_delta,
                       "loadWindowMs":1000 if rate==100 else 10000,"rate":rate,"events":count,
                       "browserReadyDeadlineMs":start-5000,"renderObservationDeadlineMs":start+45000})
    return {"run":run,"readyDeadlineMs":base_ms-10000,"workloadStopMs":base_ms+220000,"phases":phases}
