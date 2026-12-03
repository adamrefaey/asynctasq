"""Check loop selection and TCP I/O in an isolated release installation."""

import asyncio
from importlib.util import find_spec
import sys
import sysconfig

from asynctasq import run


async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        writer.write(await reader.readexactly(1))
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def check_event_loop(expected: str) -> None:
    loop_module = type(asyncio.get_running_loop()).__module__
    assert loop_module.split(".")[0] == expected, loop_module
    async with asyncio.timeout(10):
        async with await asyncio.start_server(echo, "127.0.0.1", 0) as server:
            assert server.sockets
            address = server.sockets[0].getsockname()
            reader, writer = await asyncio.open_connection("127.0.0.1", address[1])
            try:
                writer.write(b"a")
                await writer.drain()
                assert await reader.readexactly(1) == b"a"
            finally:
                writer.close()
                await writer.wait_closed()


if __name__ == "__main__":
    expected_loop, expected_arch = sys.argv[1:]
    machine = sysconfig.get_platform().rsplit("-", 1)[-1]
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    assert arch == expected_arch, machine

    accelerators = {name for name in ("uvloop", "winloop") if find_spec(name)}
    assert accelerators == {expected_loop} - {"asyncio"}, accelerators
    run(check_event_loop(expected_loop))
