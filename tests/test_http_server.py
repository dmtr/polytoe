"""Shutdown, listener ownership, cold start and log safety through real sockets."""

import asyncio
import signal
import sys

import httpx
import pytest
from conftest import started

from polytoe.server import listeners
from polytoe.service import PolytoeService


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_cli_signal_releases_directory_without_request_logs(sig, tmp_path):
    async def run():
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "polytoe.cli",
            "--data-dir",
            str(tmp_path),
            "--port",
            "0",
            "--admin-port",
            "0",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(10):
                banner = (await proc.stdout.readline()).decode().split()
                assert banner[0:2] == ["polytoe:", "public"]
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.get(banner[2] + "/api/games?not_for_logs=1")
                    assert response.status_code == 422
                    assert (
                        await client.get(banner[4] + "/admin/api/games")
                    ).status_code == 401
                proc.send_signal(sig)
                out, err = await proc.communicate()
                assert proc.returncode == 0
                assert b"not_for_logs" not in out + err
                assert b"Traceback" not in err
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()

    asyncio.run(run())
    with PolytoeService.open(tmp_path) as reopened:
        assert reopened.list_games()["games"] == []


def test_drain_stream_and_poll_then_restart_paused(tmp_path, clock):
    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            async with listeners(tmp_path, clock=clock) as live:
                game_id, _ = started(live.service)
                url = live.public_url + "/api/game/" + game_id
                detail = (await client.get(url)).json()
                head = detail["last_event_id"]
                stream = asyncio.create_task(client.get(url + "/stream"))
                poll = asyncio.create_task(
                    client.get(url + f"/events?after={head}&timeout=60")
                )
                async with asyncio.timeout(3):
                    while len(live.service.notifier._async_waiters) != 2:
                        await asyncio.sleep(0.005)
            assert not live.service.notifier._async_waiters
            assert (await poll).status_code == 503
            assert (await stream).status_code == 200
            clock.advance(300)
            async with listeners(tmp_path, clock=clock) as reopened:
                url = reopened.public_url + "/api/game/" + game_id
                snapshot = (await client.get(url)).json()
                assert (
                    snapshot["status"] == "paused"
                    and snapshot["turn"] == detail["turn"]
                )
                page = (await client.get(url + f"/events?after={head}")).json()
                assert [(e["type"], e["reason"]) for e in page["events"]] == [
                    ("game_paused", "restart")
                ]

    asyncio.run(run())
