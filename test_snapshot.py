"""Exercise the exact embedded sync script without Modal credentials."""
import ast,base64,hashlib,json,sys,tempfile,subprocess
from pathlib import Path
tree=ast.parse(Path(__file__).with_name("modal_runner.py").read_text())
script=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="RUNNER_SYNC_PY" for t in n.targets))
def canonical(rows):return json.dumps(rows,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
def row(path,raw):return {"path":path,"data":base64.b64encode(raw).decode(),"sha256":hashlib.sha256(raw).hexdigest()}
with tempfile.TemporaryDirectory() as d:
    root=Path(d);script=script.replace('sync_snapshot("/work",json.loads(raw))',f"sync_snapshot({str(root)!r},json.loads(raw))")
    def send(rows):
        body=json.dumps({"files":rows,"snapshot_sha256":hashlib.sha256(canonical(rows)).hexdigest()}).encode()
        return subprocess.run([sys.executable,"-c",script],input=body,capture_output=True)
    (root/".local").mkdir();(root/"renders").mkdir()
    (root/".local"/"keep").write_text("package")
    assert send([row("main.py",b"print(1)"),row("src/file.js",b"let x=1")]).returncode==0
    assert (root/"project"/"src/file.js").read_text()=="let x=1"
    assert send([row("main.py",b"print(2)")]).returncode==0
    assert not (root/"project"/"src/file.js").exists() and (root/"project"/"main.py").read_text()=="print(2)"
    assert (root/".local"/"keep").read_text()=="package"
    for path in ("../escape",".private","/absolute","foo/../escape","foo//bar"):
        assert send([row(path,b"bad")]).returncode!=0,path
    assert (root/"project"/"main.py").read_text()=="print(2)"
print("Modal snapshot script: PASS")
