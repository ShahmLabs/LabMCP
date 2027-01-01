"""One local service with one independent MCP session per Windows pipe."""
import io
from contextvars import ContextVar
from collections.abc import MutableMapping
import logging
import os
from pathlib import Path
import sys
from threading import Lock, Thread

import anyio
import pywintypes
import win32api
import win32event
import win32file
import win32pipe
import win32process
import win32security
from mcp.server.stdio import stdio_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import mcp
import catalog

PIPE = r'\\.\pipe\ShahmLabs.LabMCP.v1'
LINK = Path(sys.executable).with_name('LabMCP.Link.exe')


class Pending(MutableMapping):
    """HLV's signed previews belong to one connection, including worker threads."""
    current = ContextVar('previews')

    def __init__(self):
        self.generation = object()

    def entries(self):
        return self.current.get().setdefault(self.generation, {})

    def __getitem__(self, key):
        return self.entries()[key]

    def __setitem__(self, key, value):
        self.entries()[key] = value

    def __delitem__(self, key):
        del self.entries()[key]

    def __iter__(self):
        return iter(self.entries())

    def __len__(self):
        return len(self.entries())


catalog_lock = Lock()


class PipeIO(io.RawIOBase):
    def __init__(self, handle):
        self.handle = handle

    def readable(self):
        return True

    def writable(self):
        return True

    def transfer(self, operation, data):
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = win32event.CreateEvent(None, True, False, None)
        try:
            operation(self.handle, data, ov)
            return win32file.GetOverlappedResult(self.handle, ov, True)
        except pywintypes.error as exc:
            if exc.winerror in (109, 232, 233):
                return 0
            raise

    def readinto(self, buffer):
        return self.transfer(win32file.ReadFile, buffer)

    def write(self, data):
        count = self.transfer(win32file.WriteFile, data)
        if not count:
            raise BrokenPipeError
        return count


def prepare_catalog():
    with catalog_lock:
        catalog.connect_hlv(Pending)


async def serve(handle):
    Pending.current.set({})
    prepare_catalog()
    reader = io.TextIOWrapper(io.BufferedReader(PipeIO(handle)), encoding='utf-8')
    writer = io.TextIOWrapper(io.BufferedWriter(PipeIO(handle)), encoding='utf-8')
    async with stdio_server(anyio.wrap_file(reader), anyio.wrap_file(writer)) as streams:
        server = mcp._mcp_server
        await server.run(*streams, server.create_initialization_options())


def connection(handle):
    try:
        pid = win32pipe.GetNamedPipeClientProcessId(handle)
        process = win32api.OpenProcess(0x410, False, pid)
        if os.path.samefile(win32process.GetModuleFileNameEx(process, 0), LINK):
            anyio.run(serve, handle)
    except Exception as exc:
        logging.warning('Connection ended (%s)', type(exc).__name__)
    finally:
        handle.Close()


def main():
    if catalog.hlv is not None:
        catalog.hlv.pending = Pending()
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, 0x1F01FF, sid)
    attrs = win32security.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR.SetSecurityDescriptorDacl(True, acl, False)
    first = 0x80000  # FILE_FLAG_FIRST_PIPE_INSTANCE
    while True:
        handle = win32pipe.CreateNamedPipe(
            PIPE, win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED | first,
            win32pipe.PIPE_REJECT_REMOTE_CLIENTS, 255, 65536, 65536, 0, attrs)
        first = 0
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = win32event.CreateEvent(None, True, False, None)
        try:
            win32pipe.ConnectNamedPipe(handle, ov)
            win32file.GetOverlappedResult(handle, ov, True)
        except pywintypes.error as exc:
            if exc.winerror != 535:
                handle.Close()
                if exc.winerror in (109, 232, 233):
                    continue
                raise
        Thread(target=connection, args=(handle,), daemon=True).start()


if __name__ == '__main__':
    main()
