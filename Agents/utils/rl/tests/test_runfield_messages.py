"""Native Messages relay lifecycle and forwarding contract."""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from harbor.trial.hooks import TrialEvent

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runfield_messages as relay


class RunfieldMessagesTest(unittest.IsolatedAsyncioTestCase):
    async def test_relay_only_runs_in_agent_phase(self):
        box = AsyncMock()
        box.exec.return_value = {"execution_id": "receiver"}
        box.run_and_wait.return_value = SimpleNamespace(exit_code=0)
        client = AsyncMock()
        client._resolve_sandbox.return_value = (None, box, False)
        hooks = {}
        trial = SimpleNamespace(
            config=SimpleNamespace(messages_session="one", agent=SimpleNamespace(env={"API_TIMEOUT_MS": "90000"})),
            agent_environment=SimpleNamespace(_client=client, _sandbox_id="box"),
            _agent_timeout_sec=1800, add_hook=hooks.__setitem__,
        )
        started = asyncio.Event()
        finished = asyncio.Event()

        async def serve(sandbox, prefix, session, timeout, lifetime):
            self.assertIs(sandbox, box)
            self.assertEqual((session, timeout, lifetime), ("one", 90, 1800))
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

        with patch.object(relay, "_serve", serve):
            relay.attach_bridge(trial)
            await hooks[TrialEvent.AGENT_START](None)
            await asyncio.wait_for(started.wait(), 2)
            await hooks[TrialEvent.AGENT_END](None)
            self.assertTrue(finished.is_set())
            await hooks[TrialEvent.END](None)
            box.cancel_execution.assert_awaited_once_with("receiver")

    async def test_host_route_and_one_post_per_message(self):
        from runfield import SandboxError

        calls = []
        replies = {}
        box = AsyncMock()
        box.run_and_wait.return_value = SimpleNamespace(exit_code=0)
        box.read_file.side_effect = [
            b'{"path":"http://invalid.example","body":{}}',
            b'{"path":"/v1/messages","body":{"stream":true}}',
            b'{"path":"/v1/messages","body":{}}',
            b'{"path":"/v1/messages/count_tokens","body":{}}',
        ]
        transient = True

        async def write(name, body):
            nonlocal transient
            if name == "test-1.reply" and transient:
                transient = False
                raise SandboxError("dependency_unavailable")
            replies[name] = body
            if name == "test-3.reply":
                raise asyncio.CancelledError

        def proxy(request):
            self.assertEqual(request.url.host, "proxy.example")
            self.assertEqual(request.headers["X-Session-Id"], "one")
            self.assertEqual(request.headers["X-Api-Key"], "host-only")
            calls.append(request.url.path)
            if len(calls) == 1:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: ok\n\n")
            if len(calls) == 2:
                raise httpx.ReadError("closed")
            return httpx.Response(429)

        box.write_file.side_effect = write
        client = httpx.AsyncClient
        host = {"RL_RUNFIELD_MESSAGES_ORIGIN": "http://proxy.example", "AGENT_FLEET_PROXY_AUTH_SECRET": "host-only"}
        with (
            patch.dict(os.environ, host),
            patch.object(httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(proxy))),
            self.assertRaises(asyncio.CancelledError),
        ):
            await relay._serve(box, "test", "one", 30, 90)
        self.assertEqual(calls, ["/v1/messages", "/v1/messages", "/v1/messages/count_tokens"])
        self.assertEqual([json.loads(replies[f"test-{i}.reply"])["status"] for i in range(4)], [502, 200, 502, 429])
        self.assertEqual([key for key in replies if key.endswith(".stream")], ["test-1.stream"])
