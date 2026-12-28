# LabMCP

Windows MCP server for homelab inventory, service checks and approval-gated operations.

[server.py](server/server.py) communicates over standard input and output. It loads a verified local [HomeLabVisualiser](https://github.com/ShahmLabs/HomeLabVisualiser) installation using `%LOCALAPPDATA%\HomelabVisualizer\installation.json`.

Install the dependencies in an isolated Windows Python environment.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Configure your MCP client to launch the virtual environment’s Python executable with the absolute path to `server/server.py`. Keep local credentials outside the repository.

[Integration tests](server/tests) contact the local installation. With a configured test host, run `python -B -m unittest discover -s tests` from the server directory. The server source and its sibling modules must remain together.
