"""Run the actual embedded sandbox preview script against local fixture files."""
import ast
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from PIL import Image

tree=ast.parse(Path(__file__).with_name("modal_runner.py").read_text())
script=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="RUNNER_PREVIEW_PY" for t in n.targets))
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp);(root/"renders").mkdir()
    source=root/"renders"/"sample.png"
    Image.new("RGB",(1024,768),(12,100,190)).save(source)
    script=script.replace('render_frame("/work",sys.argv[1])',f"render_frame({str(root)!r},sys.argv[1])")
    def capture(path):
        return json.loads(subprocess.check_output([sys.executable,"-c",script,path],text=True))
    result=capture("renders/sample.png")
    assert not result["isError"]
    raw=base64.b64decode(result["content"][1]["data"],validate=True)
    assert len(raw)<=42000 and result["content"][1]["mimeType"]=="image/jpeg"
    assert Image.open(io.BytesIO(raw)).size==(900,675)
    assert capture("renders/../sample.png")["isError"]
    assert capture("renders/missing.png")["isError"]
    (root/"renders"/"alias.png").symlink_to(source)
    assert capture("renders/alias.png")["isError"]
print("Modal preview script: PASS")
