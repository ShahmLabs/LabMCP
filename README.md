# LabMCP

Windows MCP server for homelab inventory, service checks and approval-gated operations.

[server.py](server.py) communicates over standard input and output. It loads a verified local [HomeLabVisualiser](https://github.com/ShahmLabs/HomeLabVisualiser) installation using `%LOCALAPPDATA%\HomelabVisualizer\installation.json`.

If the HLV installation is missing or fails validation, `discover` reports the startup error and lists only independent diagnostics. All changes are disabled in that session. Repair HLV and reconnect LabMCP to restore the normal catalog.

Install the dependencies in an isolated Windows Python environment.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

For shared use on the HomeLab PC, build the native hosts below and copy both LabMCP.Shared.exe and LabMCP.Link.exe into .venv/Scripts. Configure each local stdio client to run LabMCP.Link.exe without arguments. Run LabMCP.Shared.exe as the interactive standard user at logon. The link can also start the service on demand. Each connection uses a separate local Windows pipe and independent signed previews. Reconnect after a service restart and preview changes again. Each new connection verifies the active HLV adapter. The host reuses an unchanged catalog. Switching releases retires earlier previews, so preview again before applying a change. If verification fails, only independent reads remain available. Reconnect after repairing HLV.

For standalone use, configure your MCP client to launch the virtual environment’s Python executable with the absolute path to `server.py`. Keep local credentials outside the repository.

On the HomeLab PC, the [native host](native/LabMCP.c) runs the same server in one windowless process. Build with PowerShell 7, LLVM and Python 3.13 using `./native/Build-Server.ps1 -Destination $env:TEMP/LabMCP`. Copy `LabMCP.Server.exe` from that folder to `.venv/Scripts` and configure the stdio client to run it without arguments. It expects this checkout at `D:/Projects/LabMCP` and accepts only a standard user with piped input.

[Integration tests](tests) contact the local installation. With a configured test host, run `python -B -m unittest discover -s tests` from the checkout root.

The [service providers](providers), [account enrollment](auth) and [AWAC client](awac) share the repository root. Set LABMCP_DOCKER_ROOT and LABMCP_PROJECTS in the launch environment to change the default Docker and source roots (D:/Docker and D:/Projects). Use absolute paths. The scheduled Dockge sync and the MCP client use the same settings.
