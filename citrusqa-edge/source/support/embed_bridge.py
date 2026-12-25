"""Expose the loopback embedding server to the docker bridge only.

RAGFlow keeps `bge-m3` at http://172.18.0.1:9301/v1 while the embedding server
listens on 127.0.0.1:9301. Binding the model server to 0.0.0.0 would expose it
to the LAN, so this proxy listens on the docker bridge addresses only.
"""

from __future__ import annotations

import asyncio
import sys

TARGET = ("127.0.0.1", 9301)
BIND = ("172.18.0.1", "172.17.0.1")
PORT = 9301


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def handle(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    try:
        target_reader, target_writer = await asyncio.open_connection(*TARGET)
    except OSError:
        client_writer.close()
        return
    await asyncio.gather(pipe(client_reader, target_writer), pipe(target_reader, client_writer))


async def main() -> None:
    servers = []
    for host in BIND:
        try:
            servers.append(await asyncio.start_server(handle, host, PORT, backlog=128))
            print(f"listening on {host}:{PORT} -> {TARGET[0]}:{TARGET[1]}", flush=True)
        except OSError as exc:
            print(f"skip {host}:{PORT} ({exc})", flush=True)
    if not servers:
        sys.exit(1)
    async with servers[0]:
        await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    asyncio.run(main())
