"""Drop-in replacement for cloud-runner/api/run.js on Modal Sandboxes.

Preserves the exact HTTP contract expected by Qpeo's Cloudflare Worker (web-mcp):
  POST <endpoint_url>
  Authorization: Bearer <QPEO_RUN_KEY>
  Body JSON: { op: "start" | "poll" | "cancel" | "meter", script, seconds, workspace, ticket }
"""

import hmac
import os
import re
import secrets
import time

import modal

APP_NAME = "qpeo-cloud-runner"
SECRET_NAME = "qpeo-secret"
ENV_KEY = "QPEO_RUN_KEY"

MAX_OUTPUT_CHARS = 16000
HEAD_CHARS = 4900
TAIL_CHARS = 10900
MAX_SCRIPT_BYTES = 48000
IDLE_TIMEOUT_SECONDS = 180

WRAPPER_SCRIPT = """
set -eu
mkdir -p /work/.local /tmp/cache /tmp/npm-cache
cd /work
export HOME=/work TMPDIR=/tmp XDG_CACHE_HOME=/tmp/cache
export PYTHONUSERBASE=/work/.local PYTHONUNBUFFERED=1
export PIP_USER=1 PIP_BREAK_SYSTEM_PACKAGES=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
export NPM_CONFIG_PREFIX=/work/.local NPM_CONFIG_CACHE=/tmp/npm-cache npm_config_yes=true npm_config_fund=false npm_config_audit=false
export NODE_PATH=/work/.local/lib/node_modules:/work/node_modules
export NO_COLOR=1 FORCE_COLOR=0 CI=1 DEBIAN_FRONTEND=noninteractive GIT_TERMINAL_PROMPT=0
export PATH="/work/.local/bin:/work/node_modules/.bin:/work/.cargo/bin:/work/.local/share/pnpm:$PATH"
ulimit -c 0
set +e
out="/tmp/qpeo-out.$$"
/bin/bash --noprofile --norc -c "$1" >"$out" 2>&1
rc=$?
size=$(wc -c < "$out")
if [ "$size" -le 15800 ]; then
  cat "$out"
else
  head -c 4900 "$out"
  printf '\\n\\n... [QPEO: %d bytes omitted in middle; showing head+tail] ...\\n\\n' "$((size - 15800))"
  tail -c 10900 "$out"
fi
rm -f "$out"
exit "$rc"
""".strip()

app = modal.App(APP_NAME)

sandbox_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("bash", "coreutils", "curl", "git", "ca-certificates", "jq", "unzip")
    .env({"DEBIAN_FRONTEND": "noninteractive"})
)

api_image = modal.Image.debian_slim(python_version="3.12").pip_install("fastapi[standard]")


def _truncate_output(raw: str):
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


def _is_authorized(auth_header):
    expected_secret = os.environ.get(ENV_KEY, "")
    if len(expected_secret) < 40 or not auth_header:
        return False
    expected = f"Bearer {expected_secret}".encode("utf-8")
    actual = auth_header.encode("utf-8")
    return len(actual) == len(expected) and hmac.compare_digest(actual, expected)


def _get_volume(workspace):
    vol_name = f"qpeo-auto-{workspace}" if workspace else "qpeo-work"
    return modal.Volume.from_name(vol_name, create_if_missing=True)


def _handle_run(body, auth_header):
    headers = {"Cache-Control": "no-store"}

    if not _is_authorized(auth_header):
        return 401, {"error": "unauthorized"}, headers

    if not isinstance(body, dict):
        return 400, {"error": "invalid_request"}, headers

    op = body.get("op")
    ticket = body.get("ticket") or {}
    script = body.get("script")
    seconds = body.get("seconds")
    workspace = body.get("workspace")

    if op == "meter":
        return 200, {"days": {}}, headers

    is_poll = op in ("poll", "cancel")

    if is_poll:
        sb_id = ticket.get("name")
        proc_id = ticket.get("cmdId")
        if not isinstance(sb_id, str) or not sb_id or not isinstance(proc_id, str) or not proc_id:
            return 400, {"error": "invalid_request"}, headers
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
            return 400, {"error": "invalid_request"}, headers
        if workspace is not None and (
            not isinstance(workspace, str) or not re.fullmatch(r"[a-f0-9]{32}", workspace)
        ):
            return 400, {"error": "invalid_workspace"}, headers
    else:
        return 400, {"error": "invalid_request"}, headers

    effective_seconds = min(seconds, 900) if op == "start" else 60
    started_at = time.monotonic()
    stage = "init"
    sb = None
    keep = is_poll

    try:
        if is_poll:
            stage = "reconnect"
            sb = modal.Sandbox.from_id(sb_id)
            if op == "cancel":
                stage = "cancel"
                sb.terminate(wait=True)
                elapsed_ms = int((time.monotonic() - started_at) * 1000)
                return (
                    200,
                    {
                        "error": "cancelled",
                        "usage": {"cpuMs": elapsed_ms, "network": {"ingress": 0, "egress": 0}},
                    },
                    headers,
                )

            stage = "inspect"
            proc = sb.processes.get(proc_id)
            rc = proc.poll()
            if rc is None:
                deadline = time.monotonic() + 3.5
                while time.monotonic() < deadline:
                    rc = proc.poll()
                    if rc is not None:
                        break
                    time.sleep(0.25)
        else:
            stage = "drive"
            vol = _get_volume(workspace)
            stage = "create"
            sb = modal.Sandbox.create(
                app=app,
                image=sandbox_image,
                volumes={"/work": vol},
                workdir="/work",
                timeout=effective_seconds,
                idle_timeout=IDLE_TIMEOUT_SECONDS,
                cpu=1.0,
                memory=2048,
            )
            stage = "command"
            proc = sb.exec(
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                WRAPPER_SCRIPT,
                "qpeo",
                script,
                timeout=max(30, effective_seconds - 20),
            )
            deadline = time.monotonic() + 8.0
            rc = proc.poll()
            while rc is None and time.monotonic() < deadline:
                time.sleep(0.25)
                rc = proc.poll()

        if rc is None:
            keep = True
            return (
                200,
                {"pending": True, "ticket": {"name": sb.object_id, "cmdId": proc.object_id}},
                headers,
            )

        stage = "output"
        stdout_text = proc.stdout.read() or ""
        stderr_text = proc.stderr.read() or ""
        output, truncated = _truncate_output(stdout_text + stderr_text)
        keep = False
        elapsed_ms = int((time.monotonic() - started_at) * 1000)

        return (
            200,
            {
                "exit_code": rc,
                "output": output,
                "truncated": truncated,
                "workspace": "cloud /work",
                "receipt": secrets.token_hex(8),
                "usage": {
                    "cpuMs": elapsed_ms,
                    "network": {"ingress": 0, "egress": 0},
                },
            },
            headers,
        )
    except Exception as exc:
        msg = str(exc).lower()
        code = 402 if "quota" in msg or "billing" in msg else 503
        return (
            code,
            {
                "error": "quota_or_plan" if code == 402 else "cloud_unavailable",
                "stage": stage,
                "detail": str(exc)[:240],
            },
            headers,
        )
    finally:
        if sb is not None and not keep:
            try:
                sb.terminate(wait=False)
            except Exception:
                pass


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
        try:
            body = await request.json()
        except Exception:
            body = None
        status_code, payload, headers = _handle_run(body, request.headers.get("authorization"))
        return JSONResponse(payload, status_code=status_code, headers=headers)

    return web_app
