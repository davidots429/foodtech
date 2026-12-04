"""Generate the immutable synthetic workload plus three source program fixtures."""
from hashlib import sha256
from importlib.util import module_from_spec,spec_from_file_location
import json
from pathlib import Path
import subprocess
import sys
import tempfile

P=Path(__file__).resolve().parent

def load(name):
    s=spec_from_file_location(name,P/(name+".py"))
    m=module_from_spec(s);s.loader.exec_module(m)
    return m

def build(run,dotnet,dll,fixtures):
    j=load("synthetic-jeyuk-scope").plan(run)
    generic=list(load("generic-load-scope").make_inputs(run,fixtures))
    hashes={}
    specs={}
    with tempfile.TemporaryDirectory(prefix="foodtech-freeze-workload-") as tmp:
        d=Path(tmp)
        for job in j["jobs"]:
            root=json.loads((fixtures/"jeyuk-small-process-v2.json").read_text())
            root["fixtureId"]=job["fixture"]
            spec=(json.dumps(root,ensure_ascii=False,separators=(",",":"))+"\n").encode()
            src,out=d/"source.json",d/"frozen.ndjson"
            src.write_bytes(spec)
            subprocess.run([dotnet,dll,"simulate-jeyuk","--fixture",str(src),"--output",str(out)],check=True,capture_output=True)
            specs[job["phase"]+".json"]=spec
            for raw in out.read_bytes().splitlines():
                sample=json.loads(raw)
                identity=(sample["fixtureId"],sample["second"])
                if identity in hashes or sample.get("provenance")!="SYNTHETIC":
                    raise ValueError("unreviewed C# generated input")
                hashes[identity]=sha256(raw).hexdigest()
    expected={ (r["fixture"],r["second"]) for r in j["events"]}
    if set(hashes)!=expected or len(generic)!=490:
        raise ValueError("fixture set is incomplete")
    frozen={"run":run,"jobs":j["jobs"],"subjects":j["subjects"],"storageIds":j["storageIds"],
            "generic":generic,"jeyuk":[{**r,"rawSha256":hashes[r["fixture"],r["second"]]} for r in j["events"]],
            "displayEvents":j["displayEvents"]}
    return frozen,specs

def main(run,dotnet,dll,fixtures,output):
    plan,specs=build(run,dotnet,dll,Path(fixtures))
    target=Path(output)
    target.mkdir(mode=0o700,parents=False,exist_ok=False)
    (target/"trial-fixtures").mkdir()
    for name,payload in specs.items():
        (target/"trial-fixtures"/name).write_bytes(payload)
    data=(json.dumps(plan,ensure_ascii=False,sort_keys=True,separators=(",",":"))+"\n").encode()
    digest=sha256(data).hexdigest()
    (target/"frozen-workload.json").write_bytes(data)
    (target/"frozen-workload.sha256").write_text(digest+"\n")
    print(json.dumps({"sha256":digest,"generic":len(plan["generic"]),"jeyuk":len(plan["jeyuk"]),
        "displayEvents":len(plan["displayEvents"]),"awsCalls":0,"hasCredentialValues":False}))

if __name__=="__main__":
    main(*sys.argv[1:])
