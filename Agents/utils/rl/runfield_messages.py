"""Route Claude Messages through the Runfield workspace when the sandbox has no route to the model."""

import asyncio
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

import httpx
from harbor.trial.hooks import TrialEvent
from rollout_worker_utils import build_request_headers

LOG = logging.getLogger(__name__)
NODE = "/opt/runfield/toolkits/claude-code/bin/node"
LOCAL_BASE = "http://127.0.0.1:18301"
METHODS = ("/v1/messages", "/v1/messages/count_tokens")
MAX_FILE_BYTES = 1 << 20


def configure_bridge(data, session):
    """Only host settings select the upstream and carry its credentials."""
    origin = httpx.URL(os.environ["RL_RUNFIELD_MESSAGES_ORIGIN"])
    if (origin.scheme not in ("http", "https") or not origin.host or origin.userinfo
            or origin.raw_path != b"/" or origin.fragment):
        raise ValueError("RL_RUNFIELD_MESSAGES_ORIGIN must be an HTTP(S) origin")
    if not session or not os.environ.get("AGENT_FLEET_PROXY_AUTH_SECRET"):
        raise ValueError("The Runfield bridge requires a session and AGENT_FLEET_PROXY_AUTH_SECRET")
    data["messages_session"] = session
    agent = data["agent"]
    agent["kwargs"]["api_base"] = LOCAL_BASE + "/v1/chat/completions"
    agent["env"].update(ANTHROPIC_BASE_URL=LOCAL_BASE, ANTHROPIC_AUTH_TOKEN="local-bridge")
    agent["env"].setdefault("API_TIMEOUT_MS", str(int(float(os.environ.get("RL_LLM_TIMEOUT", "900")) * 1000)))


async def _deliver(box, name, payload):
    from runfield import SandboxError

    # Only the same immutable reply can be retried, never the model POST.
    for attempt in range(3):
        try:
            await box.write_file(name, payload)
            return
        except SandboxError as exc:
            if attempt == 2 or exc.code != "dependency_unavailable":
                raise
            await asyncio.sleep(0.5 * (attempt + 1))


async def _forward(client, box, stem, request):
    path = request["path"]
    if path not in METHODS or not isinstance(request["body"], dict):
        raise ValueError("Invalid Messages request")
    async with client.stream("POST", path, json=request["body"]) as response:
        mime = response.headers.get("content-type", "application/json")
        if response.status_code == 200 and mime.startswith("text/event-stream"):
            await _deliver(box, stem + ".stream", b"1")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > MAX_FILE_BYTES:
                raise ValueError("Response exceeds Runfield file limit")
        return {"status": response.status_code, "type": mime, "body": body.decode()}


async def _serve(box, prefix, session, timeout, lifetime):
    from runfield import SandboxError

    headers = httpx.Headers(build_request_headers(os.environ.get("MODEL_REQUEST_CONFIG_JSON", ""), session))
    headers.update({"x-api-key": os.environ["AGENT_FLEET_PROXY_AUTH_SECRET"], "anthropic-version": "2023-06-01"})
    async with httpx.AsyncClient(
        base_url=os.environ["RL_RUNFIELD_MESSAGES_ORIGIN"], headers=headers, trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=0), timeout=timeout,
    ) as client:
        seq = 0
        while True:
            stem = f"{prefix}-{seq}"
            name = stem + ".request"
            ready = await box.run_and_wait(
                ["sh", "-c", 'until test -f "$1"; do sleep 0.05; done', "wait", name],
                working_directory="/workspace", timeout_seconds=lifetime, cancel_on_disconnect=True,
            )
            if ready.exit_code:
                raise RuntimeError("Messages workspace wait failed")
            try:
                request = json.loads(await box.read_file(name))
                async with asyncio.timeout(timeout):
                    reply = await _forward(client, box, stem, request)
                payload = json.dumps(reply, ensure_ascii=False).encode()
                if len(payload) > MAX_FILE_BYTES:
                    raise ValueError("Encoded response exceeds Runfield file limit")
            except (httpx.RequestError, SandboxError, TimeoutError, KeyError, TypeError, ValueError) as exc:
                LOG.warning("Messages request %s failed (%s)", seq, type(exc).__name__)
                payload = json.dumps({"status": 502, "type": "application/json", "body": json.dumps({
                    "type": "error", "error": {"type": "api_error", "message": "Model forwarding failed"},
                })}).encode()
            await _deliver(box, stem + ".reply", payload)
            seq += 1


def attach_bridge(trial):
    """One loopback receiver per agent phase. No polling during verification."""
    from runfield import SandboxError

    task = None
    box = execution = None

    async def start(event):
        nonlocal task, box, execution
        env = trial.agent_environment
        _, box, _ = await env._client._resolve_sandbox(env._sandbox_id)
        prefix = "messages-" + uuid4().hex
        timeout_ms = int(trial.config.agent.env["API_TIMEOUT_MS"])
        lifetime = int(trial._agent_timeout_sec or env._ttl_seconds)
        boot = await box.run_and_wait(["mkdir", "-p", "/workspace"], working_directory="/tmp")
        if boot.exit_code:
            raise RuntimeError("Runfield workspace unavailable")
        await box.write_file(prefix + ".cjs", Path(__file__).with_suffix(".cjs").read_bytes())
        execution = await box.exec(
            [NODE, prefix + ".cjs", LOCAL_BASE, prefix, str(timeout_ms), os.environ.get("RL_RUNFIELD_TEXT_ONLY", "0")],
            working_directory="/workspace", timeout_seconds=lifetime,
        )
        ready = await box.run_and_wait(
            ["sh", "-c", 'until test -f "$1"; do sleep 0.05; done', "wait", prefix + ".ready"],
            working_directory="/workspace", timeout_seconds=30, cancel_on_disconnect=True,
        )
        if ready.exit_code:
            raise RuntimeError("Messages receiver failed to start")
        task = asyncio.create_task(_serve(box, prefix, trial.config.messages_session, timeout_ms / 1000, lifetime))

    async def stop(event):
        nonlocal task, execution
        if task:
            task.cancel()
            result, = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, Exception):
                LOG.warning("Messages relay stopped early (%s)", type(result).__name__)
            task = None
        if execution:
            try:
                await box.cancel_execution(execution["execution_id"])
            except (SandboxError, TimeoutError) as exc:
                LOG.warning("Messages receiver cleanup failed (%s)", type(exc).__name__)
            execution = None

    trial.add_hook(TrialEvent.AGENT_START, start)
    for event in (TrialEvent.AGENT_END, TrialEvent.CANCEL, TrialEvent.END):
        trial.add_hook(event, stop)
