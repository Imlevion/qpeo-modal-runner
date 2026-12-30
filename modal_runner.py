"""Drop-in replacement for cloud-runner/api/run.js on Modal Sandboxes (v2.1 - Fast & Safe).

Improvements over v1:
- Pre-installs Node.js 20 LTS + npm in sandbox_image (no reinstalling Node on every Vite/Three.js run).
- Reuses warm Modal Sandboxes per workspace via modal.Dict (auto-shuts down after idle_timeout=180s).
- Eliminates fragile `sb.processes.get(proc_id)` polling by writing stdout/stderr + rc to
  `/tmp/qpeo-<cmdId>.{out,rc}` inside the sandbox and reading them cleanly.
- Longer initial wait window (25s) and poll window (10s) so most commands finish in 1 round-trip.
- No `from __future__ import annotations` so FastAPI properly injects `request: Request`.
- Returns clean terminal error (`cancelled` / exit 124) if a polled sandbox is gone, preventing
  Cloudflare Worker infinite retry loops.
"""

import base64
import hmac
import json
import os
import re
import secrets
import time
from typing import Any, Optional, Tuple

import modal

APP_NAME = "qpeo-cloud-runner"
SECRET_NAME = "qpeo-secret"
ENV_KEY = "QPEO_RUN_KEY"
WARM_DICT_NAME = "qpeo-warm-sandboxes"

MAX_OUTPUT_CHARS = 16000
HEAD_CHARS = 4900
TAIL_CHARS = 10900
MAX_SCRIPT_BYTES = 48000
IDLE_TIMEOUT_SECONDS = 180
START_WAIT_SECONDS = 25.0
POLL_WAIT_SECONDS = 10.0

RUNNER_START_PY = r"""
import base64, os, subprocess, sys

cmd_id = sys.argv[1]
script_b64 = sys.argv[2]
script = base64.b64decode(script_b64).decode("utf-8", errors="replace")

base = f"/tmp/qpeo-{cmd_id}"
out_path = base + ".out"
rc_path = base + ".rc"
rc_tmp = base + ".rc.tmp"
pid_path = base + ".pid"
sh_path = base + ".sh"

with open(sh_path, "w", encoding="utf-8") as f:
    f.write(script)

env = os.environ.copy()
env.update({
    "HOME": "/work",
    "TMPDIR": "/tmp",
    "XDG_CACHE_HOME": "/tmp/cache",
    "PYTHONUSERBASE": "/work/.local",
    "PYTHONUNBUFFERED": "1",
    "PIP_USER": "1",
    "PIP_BREAK_SYSTEM_PACKAGES": "1",
    "PIP_NO_CACHE_DIR": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PIP_ROOT_USER_ACTION": "ignore",
    "NPM_CONFIG_PREFIX": "/work/.local",
    "NPM_CONFIG_CACHE": "/tmp/npm-cache",
    "npm_config_yes": "true",
    "npm_config_fund": "false",
    "npm_config_audit": "false",
    "NODE_PATH": "/work/.local/lib/node_modules:/work/node_modules",
    "NO_COLOR": "1",
    "FORCE_COLOR": "0",
    "CI": "1",
    "DEBIAN_FRONTEND": "noninteractive",
    "GIT_TERMINAL_PROMPT": "0",
    "PATH": "/work/.local/bin:/work/node_modules/.bin:/work/.cargo/bin:/work/.local/share/pnpm:" + env.get("PATH", ""),
})
os.makedirs("/work/.local", exist_ok=True)
os.makedirs("/tmp/cache", exist_ok=True)
os.makedirs("/tmp/npm-cache", exist_ok=True)

wrapper = f'''
set +e
mkdir -p /work/.local /tmp/cache /tmp/npm-cache
cd /work || exit 1
/bin/bash --noprofile --norc "{sh_path}" >"{out_path}" 2>&1
rc=$?
printf "%s" "$rc" >"{rc_tmp}" && mv "{rc_tmp}" "{rc_path}"
rm -f "{sh_path}" "{pid_path}"
'''

p = subprocess.Popen(
    ["/bin/bash", "--noprofile", "--norc", "-c", wrapper],
    cwd="/work",
    env=env,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
with open(pid_path, "w", encoding="utf-8") as f:
    f.write(str(p.pid))
print("STARTED")
"""

RUNNER_CHECK_PY = r"""
import json, os, sys, time

cmd_id = sys.argv[1]
wait_s = float(sys.argv[2])
base = f"/tmp/qpeo-{cmd_id}"
out_path = base + ".out"
rc_path = base + ".rc"
pid_path = base + ".pid"

deadline = time.monotonic() + max(0.0, wait_s)
while not os.path.exists(rc_path):
    if time.monotonic() >= deadline:
        print(json.dumps({"done": False}))
        sys.exit(0)
    time.sleep(0.25)

try:
    with open(rc_path, "r", encoding="utf-8") as f:
        rc = int((f.read() or "1").strip())
except Exception:
    rc = 1

raw = b""
try:
    with open(out_path, "rb") as f:
        raw = f.read()
except Exception:
    raw = b""

size = len(raw)
truncated = False
if size <= 15800:
    text = raw.decode("utf-8", errors="replace")
else:
    truncated = True
    head = raw[:4900].decode("utf-8", errors="replace")
    tail = raw[-10900:].decode("utf-8", errors="replace")
    text = f"{head}\n\n... [QPEO: {size - 15800} bytes omitted in middle; showing head+tail] ...\n\n{tail}"

for p in (out_path, rc_path, pid_path):
    try:
        if os.path.exists(p):
            os.remove(p)
    except Exception:
        pass

print(json.dumps({"done": True, "exit_code": rc, "output": text, "truncated": truncated}))
"""

RUNNER_PREVIEW_PY = 'import os, sys, stat, json, hashlib, time\nfrom pathlib import Path\ndef render_frame(root,relative_path):\n    """Read one explicit renderer output, never capture the host desktop or execute a renderer."""\n    import base64\n    import io\n    import warnings\n    try:\n        from PIL import Image, UnidentifiedImageError\n    except ImportError as exc:\n        raise ValueError("Visual preview requires Pillow in this runtime; install it once.") from exc\n    if not isinstance(relative_path,str) or not 1<=len(relative_path)<=240 or "\\\\" in relative_path:\n        raise ValueError("Expected renders/<image file>")\n    parts=relative_path.split("/")\n    if len(parts)<2 or parts[0]!="renders" or any(not x or x.startswith(".") or not x.isprintable() for x in parts):\n        raise ValueError("Only explicit, non-hidden files under renders/ are allowed")\n    if Path(parts[-1]).suffix.lower() not in (".png",".jpg",".jpeg",".webp"):\n        raise ValueError("Expected a PNG, JPEG or WebP render")\n    root=Path(root).resolve()\n    target=root\n    for part in parts:\n        target=target/part\n        if target.is_symlink():raise ValueError("Symlink render paths are not allowed")\n    # O_NONBLOCK prevents an untrusted FIFO from blocking; O_NOFOLLOW rejects a symlink at open.\n    fd=os.open(target,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)\n    with os.fdopen(fd,"rb") as f:\n        before=os.fstat(f.fileno())\n        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or not 1<=before.st_size<=32*1024*1024:\n            raise ValueError("Expected one regular render file, max 32 MiB")\n        raw=f.read(32*1024*1024+1)\n        after=os.fstat(f.fileno())\n    if len(raw)!=before.st_size or before.st_mtime_ns!=after.st_mtime_ns:\n        raise ValueError("Render changed during read; retry after it finishes")\n    try:\n        with warnings.catch_warnings():\n            warnings.simplefilter("error",Image.DecompressionBombWarning)\n            with Image.open(io.BytesIO(raw),formats=["PNG","JPEG","WEBP"]) as img:\n                if img.width*img.height>24_000_000 or img.width<1 or img.height<1:\n                    raise ValueError("Render pixel budget exceeded")\n                original_dimensions=[img.width,img.height]\n                img.thumbnail((900,900))\n                rgba=img.convert("RGBA")\n                out=Image.new("RGB",rgba.size,(255,255,255))\n                out.paste(rgba,mask=rgba.getchannel("A"))\n    except (UnidentifiedImageError,Image.DecompressionBombError,Image.DecompressionBombWarning,OSError) as exc:\n        raise ValueError("Render is not a complete supported image") from exc\n    jpeg=None\n    for limit in (900,765,630,495,360):\n        out.thumbnail((limit,limit))\n        for quality in (82,65,48,33):\n            buf=io.BytesIO()\n            out.save(buf,format="JPEG",quality=quality)\n            if buf.tell()<=42000:\n                jpeg=buf.getvalue()\n                break\n        if jpeg is not None:break\n    if jpeg is None:raise ValueError("Frame exceeds transport budget")\n    info={"origin":"renderer_output","path":relative_path,"source_sha256":hashlib.sha256(raw).hexdigest(),\n          "frame_sha256":hashlib.sha256(jpeg).hexdigest(),"source_dimensions":original_dimensions,\n          "width":out.width,"height":out.height,"source_mtime_ns":before.st_mtime_ns,"captured_at":time.time()}\n    return {"content":[{"type":"text","text":json.dumps(info,separators=(",",":"))},\n        {"type":"image","mimeType":"image/jpeg","data":base64.b64encode(jpeg).decode("ascii")}],"isError":False}\n\n\ntry:\n    print(json.dumps(render_frame("/work",sys.argv[1]),separators=(",",":")))\nexcept (ValueError,OSError,TypeError) as exc:\n    print(json.dumps({"content":[{"type":"text","text":str(exc)[:180]}],"isError":True}))\n'

RUNNER_SYNC_PY = 'import base64, hashlib, json, os, shutil, sys, tempfile\nfrom pathlib import Path\n\ndef canonical(value):\n    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode("utf-8")\n\ndef sync_snapshot(root, payload):\n    root=Path(root).resolve()\n    files=payload.get("files")\n    expected=payload.get("snapshot_sha256")\n    if not isinstance(files,list) or len(files)>1000 or hashlib.sha256(canonical(files)).hexdigest()!=expected:\n        raise ValueError("Bad snapshot manifest")\n    stage=Path(tempfile.mkdtemp(prefix=".qpeo-sync-",dir=root))\n    dest=root/"project"; backup=root/(".qpeo-old-"+stage.name)\n    seen=set();total=0\n    try:\n        for row in files:\n            if not isinstance(row,dict) or set(row)!={"path","data","sha256"}:raise ValueError("Bad source row")\n            path=row["path"]\n            if not isinstance(path,str) or not 1<=len(path)<=240 or "\\\\" in path or path in seen:raise ValueError("Bad source path")\n            parts=path.split("/")\n            if any(not x or x.startswith(".") or not x.isprintable() for x in parts):raise ValueError("Bad source path")\n            raw=base64.b64decode(row["data"],validate=True)\n            raw.decode("utf-8")\n            if b"\\0" in raw or len(raw)>1048576 or hashlib.sha256(raw).hexdigest()!=row["sha256"]:raise ValueError("Bad source bytes")\n            total+=len(raw)\n            if total>4*1024*1024:raise ValueError("Snapshot too large")\n            seen.add(path);p=stage.joinpath(*parts);p.parent.mkdir(parents=True,exist_ok=True)\n            with p.open("xb") as f:f.write(raw)\n        if dest.is_symlink() or dest.exists() and not dest.is_dir():raise ValueError("Unsafe project target")\n        if dest.exists():dest.rename(backup)\n        try:stage.rename(dest)\n        except BaseException:\n            if backup.exists():backup.rename(dest)\n            raise\n        if backup.exists():shutil.rmtree(backup)\n        return {"files":len(files),"snapshot_sha256":expected}\n    finally:\n        if stage.exists():shutil.rmtree(stage)\n\ntry:\n    raw=sys.stdin.buffer.read(6*1024*1024+1)\n    if len(raw)>6*1024*1024:raise ValueError("Snapshot envelope too large")\n    print(json.dumps(sync_snapshot("/work",json.loads(raw)),separators=(",",":")))\nexcept (ValueError,TypeError,OSError,KeyError) as exc:\n    print(json.dumps({"error":"invalid_snapshot","detail":str(exc)[:100]}))\n    sys.exit(1)\n'

app = modal.App(APP_NAME)
warm_sandboxes = modal.Dict.from_name(WARM_DICT_NAME, create_if_missing=True)

sandbox_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("bash", "coreutils", "curl", "git", "ca-certificates", "jq", "unzip", "xz-utils")
    .run_commands(
        "curl -fsSL https://deb.nodesource.com/setup_20.x | bash - && apt-get install -y nodejs && rm -rf /var/lib/apt/lists/*"
    )
    .pip_install("Pillow==13.0.0")
    .env({"DEBIAN_FRONTEND": "noninteractive"})
)

api_image = modal.Image.debian_slim(python_version="3.12").pip_install("fastapi[standard]")


def _truncate_output(raw: str) -> Tuple[str, bool]:
    middle_truncated = "... [QPEO: " in raw and "bytes omitted in middle;" in raw
    if len(raw) > MAX_OUTPUT_CHARS:
        omitted = len(raw) - (HEAD_CHARS + TAIL_CHARS)
        text = (
            raw[:HEAD_CHARS]
            + f"\n\n... [QPEO: {omitted} chars omitted in middle; showing head+tail] ...\n\n"
            + raw[-TAIL_CHARS:]
        )
        return text, True
    return raw, middle_truncated


def _is_authorized(auth_header: Optional[str]) -> bool:
    expected_secret = os.environ.get(ENV_KEY, "")
    if len(expected_secret) < 40 or not auth_header:
        return False
    expected = f"Bearer {expected_secret}".encode("utf-8")
    actual = auth_header.encode("utf-8")
    return len(actual) == len(expected) and hmac.compare_digest(actual, expected)


def _get_volume(workspace: Optional[str]) -> modal.Volume:
    vol_name = f"qpeo-auto-{workspace}" if workspace else "qpeo-work"
    return modal.Volume.from_name(vol_name, create_if_missing=True)


def _ws_key(workspace: Optional[str]) -> str:
    return workspace or "default"


def _get_or_create_sandbox(workspace: Optional[str], effective_seconds: int) -> modal.Sandbox:
    key = _ws_key(workspace)
    existing_id = warm_sandboxes.get(key)
    if isinstance(existing_id, str) and existing_id:
        try:
            sb = modal.Sandbox.from_id(existing_id)
            probe = sb.exec("/bin/bash", "-c", "echo OK", timeout=10)
            out = (probe.stdout.read() or "").strip()
            if probe.wait() == 0 and out == "OK":
                return sb
        except Exception:
            pass
        try:
            warm_sandboxes.pop(key, None)
        except Exception:
            pass

    vol = _get_volume(workspace)
    sb = modal.Sandbox.create(
        app=app,
        image=sandbox_image,
        volumes={"/work": vol},
        workdir="/work",
        timeout=max(IDLE_TIMEOUT_SECONDS, effective_seconds),
        idle_timeout=IDLE_TIMEOUT_SECONDS,
        cpu=1.0,
        memory=2048,
    )
    warm_sandboxes[key] = sb.object_id
    return sb


def _exec_check(sb: modal.Sandbox, cmd_id: str, wait_s: float) -> dict:
    proc = sb.exec(
        "python3",
        "-c",
        RUNNER_CHECK_PY,
        cmd_id,
        f"{wait_s:.2f}",
        timeout=int(wait_s) + 20,
    )
    raw = (proc.stdout.read() or "").strip()
    proc.wait()
    if not raw:
        return {"done": False}
    last_line = raw.splitlines()[-1]
    return json.loads(last_line)


@app.function(
    image=api_image,
    secrets=[modal.Secret.from_name(SECRET_NAME)],
    timeout=90,
)
@modal.asgi_app()
def run():
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    web_app = FastAPI()

    @web_app.post("/")
    async def handle(request: Request):
        headers = {"Cache-Control": "no-store"}

        if not _is_authorized(request.headers.get("authorization")):
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)

        try:
            raw = await request.body()
            if len(raw)>6*1024*1024:
                return JSONResponse({"error":"request_too_large"},status_code=413,headers=headers)
            body = json.loads(raw)
        except Exception:
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)

        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)

        op = body.get("op")
        ticket = body.get("ticket") or {}
        script = body.get("script")
        seconds = body.get("seconds")
        workspace = body.get("workspace")

        if op == "capabilities":
            return JSONResponse({"protocol":"qpeo-runtime-v1","operations":["sync","start","poll","cancel","preview"]},headers=headers)

        if op == "sync":
            files=body.get("files")
            digest=body.get("snapshot_sha256")
            if (set(body)!={"op","workspace","files","snapshot_sha256"} or
                not isinstance(workspace,str) or not re.fullmatch(r"[a-f0-9]{32}",workspace) or
                not isinstance(files,list) or len(files)>1000 or
                not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest)):
                return JSONResponse({"error":"invalid_snapshot"},status_code=400,headers=headers)
            try:
                payload=json.dumps({"files":files,"snapshot_sha256":digest},ensure_ascii=False,separators=(",",":")).encode("utf-8")
                if len(payload)>6*1024*1024:return JSONResponse({"error":"snapshot_too_large"},status_code=413,headers=headers)
                sb=_get_or_create_sandbox(workspace,900)
                proc=sb.exec("python3","-c",RUNNER_SYNC_PY,timeout=30)
                for start in range(0,len(payload),65536):
                    proc.stdin.write(payload[start:start+65536])
                    proc.stdin.drain()
                proc.stdin.write_eof()
                proc.stdin.drain()
                output=proc.stdout.read() or ""
                if proc.wait()!=0 or len(output)>1024:return JSONResponse({"error":"snapshot_rejected"},status_code=422,headers=headers)
                result=json.loads(output)
                if result.get("snapshot_sha256")!=digest or result.get("files")!=len(files):return JSONResponse({"error":"sync_not_verified"},status_code=422,headers=headers)
                return JSONResponse(result,headers=headers)
            except Exception:
                return JSONResponse({"error":"runtime_sync_unavailable"},status_code=503,headers=headers)

        # Runtime-independent visual feedback: read an explicit renderer output
        # from the existing workspace, never a host screenshot or another runtime.
        if op == "preview":
            path=body.get("path")
            if (set(body)-{"op","workspace","path"} or
                not isinstance(workspace,str) or not re.fullmatch(r"[a-f0-9]{32}",workspace) or
                not isinstance(path,str) or not 1<=len(path)<=240 or not path.startswith("renders/")):
                return JSONResponse({"error":"invalid_preview_request"},status_code=400,headers=headers)
            try:
                existing=warm_sandboxes.get(_ws_key(workspace))
                if not isinstance(existing,str) or not existing:
                    return JSONResponse({"error":"no_active_runtime","detail":"Run the renderer in this workspace first."},status_code=409,headers=headers)
                sb=modal.Sandbox.from_id(existing)
                proc=sb.exec("python3","-c",RUNNER_PREVIEW_PY,path,timeout=20)
                output=proc.stdout.read() or ""
                if proc.wait()!=0 or len(output)>65536:
                    return JSONResponse({"error":"preview_failed"},status_code=422,headers=headers)
                result=json.loads(output)
                if not isinstance(result,dict) or not isinstance(result.get("content"),list):
                    return JSONResponse({"error":"preview_failed"},status_code=422,headers=headers)
                return JSONResponse(result,status_code=422 if result.get("isError") else 200,headers=headers)
            except Exception:
                return JSONResponse({"error":"preview_unavailable"},status_code=503,headers=headers)

        if op == "meter":
            return JSONResponse({"days": {}}, status_code=200, headers=headers)

        is_poll = op in ("poll", "cancel")

        if is_poll:
            sb_id = ticket.get("name")
            cmd_id = ticket.get("cmdId")
            if not isinstance(sb_id, str) or not sb_id or not isinstance(cmd_id, str) or not cmd_id:
                return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
            if not re.fullmatch(r"[a-f0-9]{16,32}", cmd_id):
                return JSONResponse(
                    {
                        "error": "cancelled",
                        "usage": {"cpuMs": 0, "network": {"ingress": 0, "egress": 0}},
                    },
                    status_code=200,
                    headers=headers,
                )
        elif op == "start":
            if (
                not isinstance(script, str)
                or not script.strip()
                or "\x00" in script
                or len(script.encode("utf-8")) > MAX_SCRIPT_BYTES
                or not isinstance(seconds, int)
                or isinstance(seconds, bool)
                or seconds < 60
                or seconds > 2700
            ):
                return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
            if workspace is not None and (
                not isinstance(workspace, str) or not re.fullmatch(r"[a-f0-9]{32}", workspace)
            ):
                return JSONResponse({"error": "invalid_workspace"}, status_code=400, headers=headers)
        else:
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)

        effective_seconds = min(seconds, 900) if op == "start" else 60
        started_at = time.monotonic()
        stage = "init"

        try:
            if is_poll:
                stage = "reconnect"
                try:
                    sb = modal.Sandbox.from_id(sb_id)
                except Exception:
                    elapsed_ms = int((time.monotonic() - started_at) * 1000)
                    return JSONResponse(
                        {
                            "error": "cancelled",
                            "usage": {"cpuMs": elapsed_ms, "network": {"ingress": 0, "egress": 0}},
                        },
                        status_code=200,
                        headers=headers,
                    )

                if op == "cancel":
                    stage = "cancel"
                    try:
                        sb.terminate(wait=True)
                    except Exception:
                        pass
                    if workspace:
                        try:
                            warm_sandboxes.pop(_ws_key(workspace), None)
                        except Exception:
                            pass
                    elapsed_ms = int((time.monotonic() - started_at) * 1000)
                    return JSONResponse(
                        {
                            "error": "cancelled",
                            "usage": {"cpuMs": elapsed_ms, "network": {"ingress": 0, "egress": 0}},
                        },
                        status_code=200,
                        headers=headers,
                    )

                stage = "inspect"
                try:
                    status = _exec_check(sb, cmd_id, POLL_WAIT_SECONDS)
                except Exception:
                    elapsed_ms = int((time.monotonic() - started_at) * 1000)
                    return JSONResponse(
                        {
                            "exit_code": 124,
                            "output": "QPEO Modal sandbox disconnected or timed out while polling.",
                            "truncated": False,
                            "workspace": "cloud /work",
                            "receipt": secrets.token_hex(8),
                            "usage": {"cpuMs": elapsed_ms, "network": {"ingress": 0, "egress": 0}},
                        },
                        status_code=200,
                        headers=headers,
                    )
            else:
                stage = "create_or_reuse"
                sb = _get_or_create_sandbox(workspace, effective_seconds)
                cmd_id = secrets.token_hex(12)
                script_b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")

                stage = "command"
                launcher = sb.exec(
                    "python3",
                    "-c",
                    RUNNER_START_PY,
                    cmd_id,
                    script_b64,
                    timeout=30,
                )
                launcher.wait()

                stage = "wait"
                status = _exec_check(sb, cmd_id, START_WAIT_SECONDS)

            if not status.get("done"):
                return JSONResponse(
                    {"pending": True, "ticket": {"name": sb.object_id, "cmdId": cmd_id}},
                    status_code=200,
                    headers=headers,
                )

            output, truncated = _truncate_output(status.get("output") or "")
            elapsed_ms = int((time.monotonic() - started_at) * 1000)

            return JSONResponse(
                {
                    "exit_code": int(status.get("exit_code", 1)),
                    "output": output,
                    "truncated": truncated or bool(status.get("truncated")),
                    "workspace": "cloud /work",
                    "receipt": secrets.token_hex(8),
                    "usage": {
                        "cpuMs": elapsed_ms,
                        "network": {"ingress": 0, "egress": 0},
                    },
                },
                status_code=200,
                headers=headers,
            )
        except Exception as exc:
            msg = str(exc).lower()
            code = 402 if "quota" in msg or "billing" in msg else 503
            return JSONResponse(
                {
                    "error": "quota_or_plan" if code == 402 else "cloud_unavailable",
                    "stage": stage,
                    "detail": str(exc)[:240],
                },
                status_code=code,
                headers=headers,
            )

    return web_app

