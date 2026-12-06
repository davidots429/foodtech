"""Assemble audited, credential-free Docker context from one local origin/main."""
from hashlib import sha256
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib

P=Path(__file__).resolve().parent
CSP=("task-clock-capture","phase-schedule","phase-worker","phase-collector","trial-browser","trial-python-runtime",
     "synthetic-customer-app","jeyuk-poll-evidence","jeyuk-observer")
WORKSPACE=("business-api","ai-gateway","credential-registration","collection-adapter","standardization-worker","capsule-crypto")
DEPENDENCIES={"aiohttp","aiohappyeyeballs","aiosignal","attrs","frozenlist","multidict","propcache","yarl","idna","typing-extensions"}


def write_requirements(lock,target):
    source={x["name"]:x for x in tomllib.loads(lock.read_text())["package"]}
    req=[]
    for n in sorted(DEPENDENCIES):
        x=source[n]
        if {d["name"] for d in x.get("dependencies",[])}-DEPENDENCIES:
            raise ValueError("browser dependency closure changed")
        hashes=sorted({f["hash"] for f in x.get("wheels",[])})
        if not hashes:raise ValueError("missing locked wheels")
        req.append(f"{n}=={x['version']} "+" ".join("--hash="+h for h in hashes))
    target.write_text("\n".join(req)+"\n")


def private_overlay(combined, mock):
    source=P/"private-clock"
    names=("capture-contract.py","clock-audit-task-entry.py","fargate-clock-entry.py","fargate-reference-sampler.py","local-clock-transport.py",
           "monotonic-causal-bracket.py","event-tape.py","cdp-reference-probe.py","browser-causal-anchor.py",
           "private-reference-audit.py","private-reference-runtime.py","clockbound-source.py","reference-utc-brackets.py",
           "synthetic-customer-app.py","trial-browser.py","jeyuk-browser-observer.js")
    for n in names:
        shutil.copyfile(source/n,combined/n)
    for n in ("JeyukTrialSuite.cs","JeyukCausalClock.cs","JeyukWireReceipt.cs"):
        shutil.copyfile(source/n,mock/n)
    metadata=combined/"task-clock-capture.py"
    old='r"ft-sdf-[a-f0-9]{16}-[a-z]+"'
    body=metadata.read_text()
    if body.count(old)!=1:
        raise ValueError("unexpected inherited task family check")
    metadata.write_text(body.replace(old,'r"ft-sdf-[a-f0-9]{16}-(?:mock|collector|worker(?:-normal|-sustained|-burst)?|core|chrome)"'))


def build(repo, target, frozen, clock_mode="legacy"):
    if clock_mode not in ("legacy","private-v1"):
        raise ValueError("unknown trial clock mode")
    run=subprocess.run
    git=lambda *cmd:subprocess.check_output(["git","-C",str(repo),*cmd])
    commit=git("rev-parse","--verify","HEAD").decode().strip()
    paths=["global.json","pyproject.toml","uv.lock","package-lock.json","apps/mock-control",
           "infra/containers/check_maintenance_runtime_security.py",
           "packages/contracts",*[f"apps/{x}" for x in WORKSPACE]]
    archive=git("archive","--format=tar",commit,"--",*paths)
    target.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(archive)) as t:
        for m in t.getmembers():
            if not (m.isfile() or m.isdir()):
                raise ValueError("build context contains a nonregular tracked path")
        t.extractall(target,filter="data")
    mock=target/"apps/mock-control"
    run(["patch","-s","-p1","-i",str(P/"jeyuk-mock-wire-trial.patch")],cwd=mock,check=True)
    for n in ("JeyukWireReceipt.cs","JeyukTrialSuite.cs","JeyukTrialClock.cs"):
        shutil.copyfile(P/n,mock/n)
    combined=target/"combined";combined.mkdir()
    for n in CSP:
        shutil.copyfile(P/(n+".py"),combined/(n+".py"))
    timeline=target/"standardization-timeline-20261205";timeline.mkdir()
    for n in ("collector-observer.py","assessment-observer.py"):
        shutil.copyfile(P.parent/"standardization-timeline-20261205"/n,timeline/n)
    shutil.copyfile(P.parent/"standardization-timeline-20261205"/"jeyuk-browser-observer.js",combined/"jeyuk-browser-observer.js")
    if clock_mode=="private-v1":
        private_overlay(combined,mock)
    for n in ("frozen-workload.json","frozen-workload.sha256"):
        shutil.copyfile(frozen/n,combined/n)
    if sha256((combined/"frozen-workload.json").read_bytes()).hexdigest()!=(combined/"frozen-workload.sha256").read_text().strip():
        raise ValueError("manifest mismatch")
    shutil.copytree(frozen/"trial-fixtures",target/"trial-fixtures")
    imagefile=(P/"trial-images.Dockerfile").read_text()
    if clock_mode=="private-v1":
        old='ENTRYPOINT ["python","/app/combined/trial-python-runtime.py"]'
        if imagefile.count(old)!=1 or "check_maintenance_runtime_security.py" not in imagefile:
            raise ValueError("private clock must inherit the maintenance runtime security floors")
        imagefile=imagefile.replace(old,'ENTRYPOINT ["python","/app/combined/fargate-clock-entry.py"]')
    for line in imagefile.splitlines():
        if line.startswith("RUN "):
            if " + " in line:
                raise ValueError("malformed Docker RUN continuation")
            command=line[4:]
            mount="--mount=type=bind,source=infra/containers/check_maintenance_runtime_security.py,target=/tmp/check-runtime-security.py "
            if command.startswith(mount):
                command=command[len(mount):]
            run(["sh","-n","-c",command],check=True)
    (target/"Dockerfile").write_text(imagefile)
    deps=repo/"node_modules"
    lock=json.loads((target/"package-lock.json").read_bytes())["packages"]
    for n in ("react","react-dom","scheduler","esbuild"):
        if json.loads((deps/n/"package.json").read_bytes())["version"]!=lock["node_modules/"+n]["version"]:
            raise ValueError("installed browser build toolchain differs from frozen project dependency versions")
    with tempfile.TemporaryDirectory(prefix="foodtech-build-js-") as tmp:
        d=Path(tmp);(d/"node_modules").symlink_to(deps,target_is_directory=True)
        shutil.copyfile(P/"browser-entry.tsx",d/"browser-entry.tsx")
        for n in ("JeyukLiveProcess.tsx","cookingApi.ts"):
            (d/n).write_bytes(git("show",f"{commit}:apps/customer-web/src/{n}"))
        run([str(deps/".bin/esbuild"),"browser-entry.tsx","--bundle","--jsx=automatic","--minify",
             '--define:process.env.NODE_ENV="production"',f"--outfile={combined/'customer-trial.js'}"],
            cwd=d,check=True,capture_output=True)
    write_requirements(target/"uv.lock",target/"browser-requirements.txt")
    context_hash=sha256()
    files={}
    for file in sorted(p for p in target.rglob("*") if p.is_file()):
        name=str(file.relative_to(target)); h=sha256(file.read_bytes()).hexdigest()
        if file.name==".env" or file.suffix in (".pfx",".key",".pem") or ".git" in file.relative_to(target).parts:
            raise ValueError("unexpected sensitive path")
        files[name]=h;context_hash.update(f"{name}\0{h}\n".encode())
    return {"originMain":commit,"contextTreeSha256":context_hash.hexdigest(),"files":len(files),
            "targets":["trial-mock","trial-python","trial-browser"],"clockMode":clock_mode,"ociBuilt":False,"published":False}


if __name__=="__main__":
    if len(sys.argv) not in (4,5):
        raise SystemExit("repo output frozen [legacy|private-v1]")
    print(json.dumps(build(*(Path(x).resolve() for x in sys.argv[1:4]),*sys.argv[4:]),indent=2))
