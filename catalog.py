"""Session-local operations, loaded on the first tool call."""
from datetime import datetime, timezone
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
from types import ModuleType
from typing import Literal

import win32crypt
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

import awac
from providers import services
from providers import native


def load_hlv():
    root = Path(os.environ['LOCALAPPDATA']) / 'HomelabVisualizer'
    manifest = root / 'installation.json'
    if manifest.resolve(strict=True) != manifest:
        raise RuntimeError('Linked HLV installation')
    state = json.loads(manifest.read_text(encoding='utf-8-sig'))
    active = state['active']
    if state['product'] != 'HomelabVisualizer' or not re.fullmatch('release-[A-F0-9]{16}', active):
        raise RuntimeError('Invalid HLV release')
    base = Path(r'C:\Program Files\HomeLab\HomeLabVisualiser\Application') if active in state.get('programReleases', []) else root
    entry = base / active / 'homelab_mcp.py'
    if entry.resolve(strict=True) != entry:
        raise RuntimeError('Linked HLV entry')
    files = state['releases'][active]
    if files['mcp-requirements.txt'].upper() != '1B5EC4B2CB81B43C3448C3C542A5D1E398DD3596A5AD2DE8D9D928947F5F5E36':
        raise RuntimeError('Review updated HLV dependencies')
    data = entry.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != files[entry.name].lower():
        raise RuntimeError('HLV integrity check failed')
    if hlv is not None and hlv.__file__ == str(entry) and hlv.source_digest == digest:
        return hlv
    module = ModuleType('lab_hlv')
    module.__file__ = str(entry)
    sys.modules[module.__name__] = module
    exec(compile(data, str(entry), 'exec'), vars(module))
    module.source_digest = digest
    module.DESKTOP_CONFIRM = True
    module.IMPACT["awac"] = "Changes AWAC model placement or RP limits. Model transitions may interrupt inference. Check the receipt and residency afterwards."
    return module


def containers():
    offset = 0
    while True:
        result = hlv.homelab_components(source='Docker', kind='container', offset=offset, limit=50)
        yield from result['rows']
        offset += len(result['rows'])
        if not result['rows'] or offset >= result['total']:
            break


def standalone(row):
    return (row.get('freshness') == 'Current' and 'powerActions' not in row and not any(row.get(key) for key in
            ('powerBlocker', 'stack', 'mappedRuntime', 'restartTarget', 'runtimeBlocker')))


@services.mcp.tool(annotations=services.READ)
def fleet(query: str = '') -> list[dict]:
    """Live container names, IDs, health, verified workload holds and power routes. Use homelab_preview_container_action for HLV, container_change for standalone."""
    result = []
    holds = supervision(failures_only=True).get("holds", {})
    for row in containers():
        if query.casefold() not in row['name'].casefold():
            continue
        current = row.get('freshness') == 'Current'
        actions = row.get('powerActions', []) if current else []
        route = 'HLV' if actions else 'standalone' if standalone(row) else 'managed'
        if route == 'standalone':
            actions = {'running': ['stop', 'restart'], 'exited': ['start']}.get(row['state'], [])
        item = dict(name=row['name'], id=row['id'], state=row['state'], health=row.get('health'),
                    route=route, actions=actions)
        if not current:
            item['reason'] = 'Refresh the HLV Docker inventory before changing power.'
        elif row.get('runtimeBlocker'):
            item['reason'] = row['runtimeBlocker']
        elif row.get('powerBlocker'):
            item['reason'] = row['powerBlocker']['reason']
        elif route == 'managed':
            item['reason'] = 'Power is managed by the workload owner.'
        hold = holds.get("Docker/" + row["name"], "")
        if current and (row["state"] == "paused" and hold.startswith("HLV hold: ")
                        or row["state"] == "exited" and hold.startswith("AWAC hold: Exited (0)")
                        or row["state"] == "running" and row.get("health") == "unhealthy"
                        and hold.startswith("AWAC hold: Up ")):
            item["hold"] = hold
        if current and row.get('restartTarget'):
            item['settings'] = row['restartTarget']
        result.append(item)
    return result


@services.mcp.tool(annotations=services.WRITE)
def container_change(name: str, component_id: str, action: Literal['start', 'stop', 'restart']) -> dict:
    """Start, stop or restart one standalone container from fleet. May interrupt dependent services. Requires desktop approval."""
    row = next((r for r in containers() if r['id'] == component_id and r['name'] == name), None)
    if not row or not standalone(row) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]+', name):
        raise ToolError('Refresh fleet. Only standalone containers are eligible.')

    def docker(*args):
        return subprocess.check_output([services.accounts.DOCKER, '--context', 'desktop-linux', *args],
                                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=100,
                                       stderr=subprocess.DEVNULL, text=True).strip()

    ident, actual, state = docker('inspect', '--type', 'container', '--format',
                                  '{{.Id}} {{.Name}} {{.State.Status}}', name).split()
    if (actual != '/' + name or hlv.reference('container:' + ident) != component_id
            or state != ('exited' if action == 'start' else 'running')):
        raise ToolError('Container identity or state changed. Refresh fleet.')
    docker(action, ident)
    return dict(name=name, state=docker('inspect', '--format', '{{.State.Status}}', ident))


@services.mcp.tool(annotations=services.READ)
def native_coverage() -> dict:
    """Group live Docker containers by available change operation. Probe-only and unrecognized containers are explicit."""
    accounts = services.accounts
    routes = {container: 'service_change/' + service for service, container in accounts.LOGIN.items()}
    routes.update({'local-' + name: 'service_change/' + name for name in accounts.ARR})
    routes.update({name: 'database_maintenance' for name in native.DATABASES})
    routes.update({name: 'ollama_model' for name in native.OLLAMA})
    routes.update({
        'dockge': 'dockge_stacks (read only)', 'local-uptime-kuma': 'kuma_change', 'qbittorrent': 'service_change/qbittorrent',
        'seerr': 'service_change/seerr', 'private-coredns': 'homelab_preview_dns',
        'awac-gateway': 'awac_set_27b / awac_set_35b', 'rustdesk-hbbs': 'rustdesk_configure',
        'local-whispersubs-gpu-worker': 'whisper_configure', 'local-whispersubs-chunk-proxy': 'whisper_configure',
        'nextcloud-aio-nextcloud': 'nextcloud_change', 'nextcloud-aio-notify-push': 'nextcloud_maintenance/reset-push',
        'nextcloud-aio-collabora': 'nextcloud_maintenance/activate-office',
    })
    groups = {}
    for row in containers():
        name = row['name']
        fallback = 'probe only' if name in native.PROBES or name == 'artex-web' else 'no native adapter'
        groups.setdefault(routes.get(name, fallback), []).append(name)
    return groups


@services.mcp.tool(annotations=services.READ)
def supervision(failures_only: bool = False) -> dict:
    """HLV coordinator checks and host readiness. Fresh holds and new inventory are included even with failures_only. Null new_inventory means coverage is unknown."""
    try:
        path = Path(os.environ["LOCALAPPDATA"]) / "HomeLab" / "Coordinator" / "status.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(data["at"])).total_seconds()
        checks = data["checks"]
        if not isinstance(checks, dict) or "Host/HLV Coordinator" not in checks:
            raise ValueError("Incomplete inventory")
        if not all(isinstance(item, dict) and isinstance(item.get("Up"), bool) for item in checks.values()):
            raise ValueError("Invalid check state")
        gaming, large = data["gaming"], data["large"]
        if not isinstance(gaming, bool) or (large is not None and not isinstance(large, bool)):
            raise ValueError("Invalid workload state")
    except FileNotFoundError:
        return {"available": False, "healthy": False, "reason": "No coordinator snapshot"}
    except OSError:
        return {"available": False, "healthy": False, "reason": "Coordinator snapshot unreadable"}
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"available": False, "healthy": False, "reason": "Invalid coordinator snapshot"}
    stale = not 0 <= age < 180
    failures = {name: result for name, result in checks.items() if not result["Up"]}
    holds = {}
    new_inventory = None
    if not stale:
        if "Host/New inventory" in checks:
            try:
                known = json.loads(path.with_name("inventory.json").read_text(encoding="utf-8"))
                if isinstance(known, list) and "Host/New inventory" in known and all(isinstance(k, str) for k in known):
                    new_inventory = sorted(checks.keys() - set(known))
            except (OSError, ValueError):
                pass
        for name, result in checks.items():
            detail = result.get("Detail")
            if result["Up"] and isinstance(detail, str) and detail.startswith(("AWAC hold: ", "HLV hold: ", "HLV workload hold: ")):
                holds[name] = detail
    result = {"available": True, "at": data["at"], "stale": stale, "healthy": not stale and not failures,
              "gaming": gaming, "large_model": large, "total": len(checks),
              "failed": len(failures), "holds": holds, "new_inventory": new_inventory,
              "checks": failures if failures_only else checks}
    policy = data.get("aiPause")
    if not stale and isinstance(policy, dict):
        free = policy.get("availableMiB")
        if (policy.get("recommendation") in ("pause", "resume", "hold")
                and isinstance(policy.get("maintenance"), bool)
                and (free is None or type(free) is int and free >= 0)
                and policy.get("reason") in ("workload_unknown", "idle", "memory_unknown", "urgent_pressure",
                                             "sustained_pressure", "memory_recovered", "between_thresholds",
                                             "confirming_pressure", "confirming_release")):
            result["ai_pause"] = {key: policy.get(key) for key in ("recommendation", "reason", "availableMiB", "maintenance")}
    return result


@services.mcp.tool(annotations=services.READ)
def homelab_kuma_status(id: int = Field(..., gt=0), offset: int = 0) -> dict:
    """Look up a Kuma monitor or group number. Lists descendant monitors with current exceptions first, then latest retained Kuma incidents. Check freshness before interpreting states. Times are Unix seconds."""
    snap = hlv.api("topology")
    source = snap["sources"].get("Kuma", {})
    nodes = source.get("nodes", {})
    result = dict(freshness=hlv.freshness(snap, "Kuma"), observed=source.get("observed"))
    root = f"group:{id}" if f"group:{id}" in nodes else f"monitor:{id}"
    if root not in nodes:
        return dict(result, found=False)
    children = {}
    for edge in source.get("edges", []):
        if edge["relation"] == "grouped under":
            children.setdefault(edge["b"], []).append(edge["a"])
    latest = {}
    for incident in snap.get("incidents", []):
        uid = incident["uid"]
        if incident["source"] == "Kuma" and (uid not in latest or incident["opened"] > latest[uid]["opened"]):
            latest[uid] = incident

    def describe(uid):
        node = nodes[uid]
        return dict(hlv.fields(node, "kind state groupName heartbeat intervalSeconds failureReason"),
                    id=int(uid.split(":")[1]), name=hlv.component_label(node), componentId=hlv.reference(uid))

    pending, seen, rows = [root], set(), []
    while pending:
        uid = pending.pop()
        if uid in seen or uid not in nodes:
            continue
        seen.add(uid)
        if nodes[uid]["kind"] == "group":
            pending.extend(children.get(uid, []))
        elif nodes[uid]["kind"] == "monitor":
            row = describe(uid)
            if uid in latest:
                row["lastIncident"] = hlv.fields(latest[uid], "id opened last_seen ended symptom")
            rows.append(row)
    rows.sort(key=lambda row: (row["state"] == "up", -row.get("lastIncident", {}).get("opened", 0), row["id"]))
    return dict(result, found=True, target=describe(root), **hlv.page(rows, "", offset, 20))


@services.mcp.tool(annotations=services.READ)
def homelab_alerts(include_closed: bool = False, unacknowledged_only: bool = False, offset: int = 0) -> dict:
    """Desktop alert feed with matching Kuma heartbeat and latency evidence. Use kumaId with homelab_kuma_status for group members and history. Use homelab_status for collector freshness."""
    feed = hlv.api("alerts")
    if feed.get("effective") is not True:
        return {"available": False}
    kuma = feed["sources"]["Kuma"]
    rows = []
    for incident in feed["incidents"]:
        if not include_closed and incident.get("ended") is not None:
            continue
        if unacknowledged_only and incident.get("acknowledged"):
            continue
        uid = incident["uid"]
        row = hlv.fields(incident, "id source opened last_seen ended outcome acknowledged")
        row["componentId"] = hlv.reference(uid)
        if re.fullmatch(r"(?:monitor|group):[0-9]+", uid):
            row["kumaId"] = int(uid.split(":")[1])
        if uid in kuma["nodes"]:
            row["monitor"] = hlv.fields(kuma["nodes"][uid], "state heartbeat")
        if uid in kuma["latency"]:
            row["latency"] = kuma["latency"][uid].get("status")
        rows.append(row)
    return dict(available=True, **hlv.page(rows, "", offset, 20))


@services.mcp.tool(annotations=services.READ)
def homelab_saved_views(query: str = "", offset: int = 0) -> dict:
    """List saved HLV inventory filters and selected component IDs. Excludes free-form notes."""
    rows = []
    for view in hlv.api("views"):
        row = hlv.fields(view, "name kind health provider query")
        if view.get("uid"):
            row["componentId"] = hlv.reference(view["uid"])
        rows.append(row)
    return hlv.page(rows, query, offset, 20)


@services.mcp.tool(annotations=services.READ)
def homelab_note_index(component_id: str = "", offset: int = 0) -> dict:
    """List component IDs and revisions for Windows-protected notes. No note text or labels are returned."""
    rows = [{"componentId": hlv.reference(uid), "revision": hlv.reference(note["version"])}
            for uid, note in hlv.api("notes")["notes"].items()]
    rows.sort(key=lambda row: row["componentId"])
    return hlv.page([row for row in rows if not component_id or row["componentId"] == component_id], "", offset, 50)


@services.mcp.tool(annotations=services.WRITE)
def homelab_write_note(component_id: str, action: Literal["create", "replace", "remove"],
                        revision: str = "", text: str = "", family: str = "", zone: str = "", purpose: str = "") -> dict:
    """Create, fully replace or remove a component note and topology labels. Use non-secret text only. Replace and remove require the current revision from homelab_note_index. Omitted labels are cleared."""
    labels = {"Family": family.strip(), "Zone": zone.strip(), "Purpose": purpose.strip()}
    if len(text) > 1024 or any(len(value) > 48 or "\n" in value or "\r" in value for value in labels.values()):
        raise ToolError("Use up to 1024 note characters and 48 per single-line label.")
    empty = not text.strip() and not any(labels.values())
    if empty != (action == "remove"):
        raise ToolError("Enter a note or label for create and replace. Omit all content for remove.")
    rows = hlv.inventory(hlv.api("topology"))
    uid = next((key for key, row in rows.items() if row["id"] == component_id), None)
    if not uid:
        raise ToolError("Unknown component. Refresh homelab_components.")
    version = hlv.api("notes")["notes"].get(uid, {}).get("version", "")
    if (action == "create" and (version or revision)) or (action != "create" and
            (not version or revision != hlv.reference(version))):
        raise ToolError("Note changed or missing. Check homelab_note_index before editing.")
    sealed = ""
    if action != "remove":
        note = dict(name=rows[uid]["name"][:120], text=text)
        note.update({key: value for key, value in labels.items() if value})
        raw = json.dumps(note, ensure_ascii=False).encode()
        protected = win32crypt.CryptProtectData(raw, None, uid.encode(), None, None, 1)
        sealed = base64.b64encode(protected).decode("ascii")
    result = hlv.api("notes", {"uid": uid, "version": version, "sealed": sealed})
    return {"componentId": component_id, "revision": hlv.reference(result["version"]) if result["version"] else ""}


@services.mcp.tool(annotations=services.WRITE)
def homelab_stop_collector() -> dict:
    """Request graceful shutdown of the HLV inventory collector. Live dashboard reads stop until homelab_start. HLV refuses while a change holds its lock."""
    return hlv.fields(hlv.api("stop", {"stop": "HomelabVisualizer"}), "stopping")


@services.mcp.tool(annotations=services.READ)
def homelab_verification_progress() -> dict:
    """Read the current HLV verification stage and counters without launching a new run."""
    progress = hlv.api("verification/progress")
    return dict(running=bool(progress), **hlv.fields(progress, "stage completed total"))


@services.mcp.tool(annotations=services.WRITE)
def homelab_save_view(name: str, query: str = "", kind: str = "", health: str = "",
                      provider: str = "", component_id: str = "") -> dict:
    """Save a new desktop inventory view. Use current HLV filter values and optional component ID. Never overwrites a view."""
    uid = ""
    if kind or health or provider or component_id:
        snap = hlv.api("topology")
        rows = hlv.inventory(snap)
        if component_id:
            uid = next((key for key, item in rows.items() if item["id"] == component_id), "")
            if not uid:
                raise ToolError("Unknown component. Refresh homelab_components.")
        if provider and provider not in snap["sources"]:
            raise ToolError("Unknown inventory source.")
        if kind and not any(item.get("kind") == kind for item in rows.values()):
            raise ToolError("Unknown inventory kind.")
        if health:
            states = {item.get("health") or item.get("state") or "unknown"
                      if item["freshness"] == "Current" else "stale" for item in rows.values()}
            if health not in states:
                raise ToolError("Unknown inventory health state.")
    return hlv.api("views", dict(name=name, query=query, kind=kind, health=health, provider=provider, uid=uid, note=""))


@services.mcp.tool(annotations=services.WRITE)
def homelab_remove_view(name: str) -> dict:
    """Remove a saved desktop inventory view and its associated local view note by exact name."""
    return hlv.api("views", dict(name=name, remove=True))


@services.mcp.tool(annotations=services.READ)
def homelab_draft_syntax(kind: Literal["compose", "inputs", "existing", "override", "settings"],
                          text: str = Field(max_length=16384)) -> dict:
    """Check a non-secret deployment draft with HLV. Reports syntax issues without echoing parsed settings. No save or deployment."""
    result = hlv.api("deploy/syntax", {"kind": kind, "text": text})
    return dict(valid="error" not in result, **hlv.fields(result, "line error"))


@services.mcp.tool(annotations=services.READ)
def homelab_deployment_profiles(text: str = Field(max_length=16384),
                                inputs: str = Field(default="", max_length=16384)) -> dict:
    """Resolve a non-secret Compose draft's project and compatible profile IDs for homelab_preview_deployment. Optionally validate non-secret KEY=value inputs without saving or returning values."""
    result = hlv.api("deploy/profiles", {"text": text, "inputs": inputs})
    return dict(project=result["project"], profiles=[hlv.fields(p, "id name project parent") for p in result["profiles"]],
                **hlv.fields(result, "errorInputs"))


@services.mcp.tool(annotations=services.READ)
def homelab_runner_override(target: Literal["ollama/ollama", "ollama/ollama-cpu"],
                             source: str = "", values: dict[str, str] | None = None) -> dict:
    """List Ollama override choices. Then pass the returned source and selected values to get a verified Compose draft. No file, container or AWAC changes."""
    editor = hlv.api("registry")["editors"].get(target, {})
    choices = editor.get("overrideChoices")
    if not choices or not editor.get("source"):
        raise ToolError("No verified override choices. Refresh Docker and check the Ollama deployment map.")
    if values is None:
        return dict(source=editor["source"], choices=choices,
                    mapped={k: v for k, v in editor["mapped"].items() if k in choices})
    if source != editor["source"]:
        raise ToolError("Runner or deployment map changed. Read the current choices and source again.")
    if not values or any(v not in choices.get(k, ()) or v == editor["mapped"].get(k) for k, v in values.items()):
        raise ToolError("Choose supported values that differ from the deployment map.")
    result = hlv.api("compose/runner-override", dict(target=target, source=source, values=values))
    return {"override": result["override"]}


@services.mcp.tool(annotations=services.READ)
def homelab_model_options(view: Literal["placement", "policy"] = "placement") -> dict:
    """Read HLV's available AWAC placement actions or the RP token and memory policy, including editability."""
    if view == "policy":
        return hlv.fields(hlv.api("awac/policy", {}), "editable values total")
    return hlv.fields(hlv.api("awac/options", {}), "current actions")


@services.mcp.tool(annotations=services.READ)
def homelab_preview_model(action: str, before: dict[str, int] | None = None,
                           after: dict[str, int] | None = None) -> dict:
    """Preview a current HLV model action. For rp-policy-set include exact before and after limits (context, output,
    reserve percent and critical MiB). Use homelab_apply in this session for approval. No model changes here."""
    request = dict(action=action)
    if action == "rp-policy-set":
        if not before or not after:
            raise ToolError("Read the RP policy first and supply both sets of limits.")
        request.update(before=before, after=after)
    elif before is not None or after is not None:
        raise ToolError("Only rp-policy-set accepts limits.")
    return hlv.remember("awac", hlv.api("awac/preview", request))


def _pause_choices(root: Path) -> set[str]:
    try:
        return set((root / "pause-on-ai.txt").read_text(encoding="utf-8-sig").splitlines())
    except FileNotFoundError:
        return set()
    except (OSError, UnicodeError) as exc:
        raise ToolError("Cannot read HLV pause preferences.") from exc


@services.mcp.tool(annotations=services.READ)
def ai_pause_settings() -> dict:
    """HLV opt-ins and latest AI pressure recommendation. Docker labels are separate. Maintenance prevents changes.
    Large model or busy Assistant: pause below 3 GiB free twice or 1.5 GiB once.
    Resume owned pauses after two idle or >=5 GiB samples. Unknown or intermediate readings hold.
    """
    root = Path(os.environ["LOCALAPPDATA"]) / "HomeLab" / "Coordinator"
    status = supervision()
    if not status["available"] or status["stale"] or not status["checks"].get("Host/Docker inventory", {}).get("Up"):
        raise ToolError("Refresh HLV's Docker inventory first.")
    try:
        names = (root / "pause-candidates.txt").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ToolError("HLV pause settings are unavailable. Check the coordinator version.") from exc
    eligible = [name for name in names if "Docker/" + name in status["checks"]]
    settings = {"eligible": sorted(eligible), "selected": sorted(_pause_choices(root))}
    if "ai_pause" in status:
        settings["policy"] = status["ai_pause"]
    return settings


@services.mcp.tool(annotations=services.WRITE)
def set_ai_pause(container: str, enabled: bool) -> dict:
    """Change one opt-in with desktop approval. Removal works with stale inventory. Never pause a container directly."""
    root = Path(os.environ["LOCALAPPDATA"]) / "HomeLab" / "Coordinator"
    try:
        # Share a Windows delete-on-close lock with the HLV desktop.
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_TEMPORARY
        with os.fdopen(os.open(root / "pause-on-ai.lock", flags), "wb"):
            if enabled:
                settings = ai_pause_settings()
                if container not in settings["eligible"]:
                    raise ToolError("Not an eligible HLV container.")
                selected = set(settings["selected"])
            else:
                selected = _pause_choices(root)
            if (container in selected) != enabled:
                (selected.add if enabled else selected.discard)(container)
                temp = tempfile.NamedTemporaryFile(dir=root, prefix="pause-on-ai-", suffix=".new", delete=False)
                path = Path(temp.name)
                try:
                    with temp:
                        temp.write("".join(name + "\n" for name in sorted(selected)).encode("utf-8"))
                    path.replace(root / "pause-on-ai.txt")
                finally:
                    path.unlink(missing_ok=True)
    except FileExistsError as exc:
        raise ToolError("HLV pause settings are being edited. Retry the change.") from exc
    except OSError as exc:
        raise ToolError("Could not save HLV pause preferences.") from exc
    return {"selected": sorted(selected)}


def mode(tool):
    return 'read' if tool.annotations and tool.annotations.readOnlyHint is True else 'change'


INDEPENDENT_READS = {
    'supervision', 'ai_pause_settings', 'awac_status', 'services', 'check_services', 'kuma_list',
    'kuma_read', 'database_status', 'component_probe', 'whisper_settings',
}


def build_operations(module):
    tools = {}
    for provider in ((module, awac, services) if module is not None else (awac, services)):
        for tool in provider.mcp._tool_manager.list_tools():
            if module is None and (tool.name not in INDEPENDENT_READS or mode(tool) != 'read'):
                continue
            if tool.name in tools:
                raise RuntimeError('Duplicate operation ' + tool.name)
            tools[tool.name] = tool
    return tools


def connect_hlv(pending_factory=None):
    global hlv, operations, HLV_WARNING
    try:
        module = load_hlv()
        if module is hlv:
            return
        if pending_factory is not None:
            module.pending = pending_factory()
        tools = build_operations(module)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ImportError, SyntaxError, AttributeError) as exc:
        HLV_WARNING = (f'HLV failed to load ({type(exc).__name__}). LabMCP is read-only. '
                       'Check the HLV installation and reconnect LabMCP.')
        hlv, operations = None, build_operations(None)
        return
    hlv, operations = module, tools


hlv = None
operations = build_operations(None)
connect_hlv()

def discover(query: str, operation: str, offset: int) -> dict:
    """Search operations by keywords, or give one exact operation for its full input schema."""
    if operation:
        tool = operations.get(operation)
        if not tool:
            raise ToolError(HLV_WARNING if hlv is None else 'Unknown operation')
        return dict(operation=operation, via=mode(tool), description=tool.description, schema=tool.parameters)
    words = query.lower().split()
    matches = []
    for name, tool in operations.items():
        summary = (tool.description or '').split('. ')[0][:100]
        keywords = name + ' ' + (tool.description or '')
        if name in ('services', 'service_read', 'service_change'):
            keywords += ' ' + ' '.join(services.RESOURCES)
        if name.startswith('database_'):
            keywords += ' ' + ' '.join(native.DATABASES)
        if name == 'component_probe':
            keywords += ' ' + ' '.join(native.PROBES) + ' artex'
        if all(word in keywords.lower() for word in words):
            matches.append((sum(word not in name for word in words), name, mode(tool), summary))
    matches.sort()
    result = dict(total=len(matches), offset=offset, operations=[row[1:] for row in matches[offset:offset+12]])
    if hlv is None:
        result['warning'] = HLV_WARNING
    return result


def low_risk(operation, args):
    if operation in {'homelab_start', 'homelab_save_view', 'homelab_preview_dns'}:
        return True
    if operation in {'homelab_stack_backup', 'homelab_pocketrisu_backup'}:
        return args.get('action') == 'preview'
    if operation == 'homelab_write_note':
        return args.get('action') == 'create'
    if operation == 'homelab_local_review':
        return args.get('model_id', '') == ''
    if operation in {'homelab_verify', 'homelab_maintenance'}:
        return args.get('run', False) is False
    return False


async def invoke(operation, arguments, ctx, route):
    adapter = hlv
    tool = operations.get(operation)
    if adapter is None and (route != 'read' or not tool):
        raise ToolError(HLV_WARNING)
    if not tool or mode(tool) != route:
        raise ToolError('Unknown operation or wrong route. Check discover.')
    args = arguments or {}
    if args.keys() - tool.parameters['properties'].keys():
        raise ToolError('Unknown parameter. Check discover.')
    # HLV handles its own signed plans, confirmations and local preference writes.
    if route == 'change' and not low_risk(operation, args) and operation not in {
        'homelab_apply', 'homelab_create_backup', 'homelab_save_profile', 'homelab_remove_profile',
        'homelab_request_admin_session', 'homelab_end_admin_session', 'homelab_acknowledge', 'homelab_set_display',
    }:
        if not adapter.desktop_confirm('LabMCP · Allow ' + operation + '?', args):
            raise ToolError('Operator declined. No change sent.')
    if route == 'change' and adapter is not hlv:
        raise ToolError('HLV release changed. Review the operation again. No change sent.')
    return await tool.run(args, context=ctx)
