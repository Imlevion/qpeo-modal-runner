# Qpeo Modal Runner

An optional execution backend for Qpeo. It runs approved commands in isolated Modal Sandbox workspaces, with persistent /work volumes, warm sandbox reuse, controlled command timeouts, and bounded output. It is separate from the local-first Qpeo Android app and is not a model or per-library MCP server.

## Source status

The existing command API supports `start`, `poll`, `cancel`, and `meter`. This source update adds the **qpeo-runtime-v1** protocol for the Qpeo Android 0.24.0 external runtime, with staged source synchronization and renderer-neutral preview. It has been tested locally against image fixtures and a real Blender-generated image, but has not been deployed or exercised on a live Modal account. Qpeo Android 0.24.0 includes the connector adapter that forwards these image blocks through its existing MCP connection.

## Android connection protocol

Deploy this updated runner, then configure its HTTPS endpoint and access key in Qpeo Android Settings. The app's owner enables cloud execution separately for each project. The app first requests `{"op":"capabilities","workspace":"<workspace ID>"}` to check that the backend supports `qpeo-runtime-v1` before any selected source is uploaded.

`sync` receives a bounded source manifest (relative path, base64 UTF-8 bytes, SHA-256 per file) and a canonical manifest hash. It validates and atomically replaces `/work/project` using the existing per-workspace Sandbox/Volume; `/work/.local` and `/work/renders` remain separate. Limits are 4 MiB raw source, 1000 files, max 1 MiB per file. Local Android staged source is authoritative, and remote-only edits are not silently copied back.

Android queues `start`/ `poll` asynchronously, sets `QPEO_PROJECT=/work/project` and `QPEO_RENDER_DIR=/work/renders/<run ID>`, then requests `preview` for the specific run's output. No per-library MCP is necessary. Workspace volumes persist until the account owner removes them; do not upload secrets or private projects without consent.

## Preview protocol

A caller starts a command in an authorized workspace as usual. The command uses any available renderer, such as bpy, Godot with rendering enabled, a browser, or Python plotting, and writes a PNG, JPEG, or WebP under `/work/renders/`. When the render is complete, call the existing authenticated endpoint:

```json
{"op":"preview","workspace":"<32 lowercase hexadecimal workspace ID>","path":"renders/frame.png"}
```

The workspace must already have an active warm sandbox. The request never launches a renderer or captures a host desktop; it reads the explicitly chosen output from that workspace. The response uses standard MCP content shapes:

- Text content: source hash, returned frame hash, original/frame dimensions, source modification time, capture time and relative path.
- Image content: `type: image`, `mimeType: image/jpeg`, base64 data. The returned frame is at most 900 pixels on its longest edge and 42,000 JPEG bytes.
- Errors are explicit when the runtime has expired, the file is missing, the image is incomplete, or the path is invalid.

A connector should forward the image block as an image, not print base64 as plain text. Repeated requests read new bytes, allowing an iterative render/inspect/revise loop. There is no continuous screen capture and no claim that an arbitrary image corresponds to a particular code revision: the returned hash identifies its actual bytes.

Only non-hidden, regular files beneath `renders/` are accepted; parent traversal, symlink paths, unsupported formats and excessive file sizes are rejected. The runner uses the same existing server-side authentication, with no extra model credentials. No provider-specific library MCP is required.

## Deployment

`setup.sh` and `modal_runner.py` are the existing deployment entry points. The deployer owns the Modal account and secret; never commit a real bearer token or project files. Normal usage may incur Modal resource costs. New sandboxes include Pillow for previews; a previously warm runtime may need to expire after a deployment.
