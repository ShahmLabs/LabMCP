"""Native application operations on fixed local endpoints."""
import json
import re
import subprocess
from threading import Event
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import PositiveInt

import accounts

mcp = FastMCP('Services')
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)
RESOURCES = {
    'npm': 'nginx/proxy-hosts nginx/redirection-hosts nginx/dead-hosts nginx/streams nginx/certificates nginx/access-lists',
    'sonarr': 'series episode episodefile',
    'radarr': 'movie moviefile',
    'lidarr': 'artist album track trackfile',
    'prowlarr': 'indexer indexerstats application',
    'seerr': 'request media user',
    'audiobookshelf': 'libraries items collections playlists',
    'open-webui': 'models/list models chats',
    'photoprism': 'albums photos labels',
    'wud': 'containers containers/watch watchers triggers registries',
    'qbittorrent': 'app/version torrents/info torrents/categories torrents/start torrents/stop torrents/recheck torrents/reannounce transfer/info',
    'kavita': 'Library/libraries Library/scan Series Series/all-series',
    'jellyfin': 'System/Info Library/Refresh Library/VirtualFolders Items ScheduledTasks Sessions Users',
}
for name in ('sonarr', 'radarr', 'lidarr', 'prowlarr'):
    RESOURCES[name] += ' system/status health command history tag'
    if name != 'prowlarr':
        RESOURCES[name] += ' rootfolder queue wanted/missing qualityprofile'

# Only project known inventory fields. Native responses may contain credentials.
PUBLIC = set('id Id Name name title Title status Status state enabled active type Type interval '
             'monitorID maintenanceID maintenance title domain_names forward_scheme forward_host '
             'forward_port certificate_id access_list_id ssl_forced http2_support hsts_enabled '
             'allow_websocket_upgrade block_exploits expires_on created_on modified_on '
             'version Version appName monitored year seasonNumber episodeNumber hasFile sizeOnDisk '
             'qualityProfileId seriesId movieId artistId albumId mediaType mediaId libraryId '
             'count total totalRecords TotalRecordCount page pageSize UID Title PhotoUID'.split())


def project(value):
    if isinstance(value, list):
        return [project(item) for item in value]
    if isinstance(value, dict):
        return {key: project(item) for key, item in value.items()
                if key in PUBLIC or key in ('items', 'Items', 'results', 'records', 'libraries', 'data')}
    return value


def request(service, method, path, query=None, body=None):
    try:
        token = accounts.access(service)
        with accounts.http(service) as client:
            payload = {'data': body} if service == 'qbittorrent' else {'json': body}
            response = client.request(method, path, params=query, **payload,
                                      headers=accounts.headers(service, token))
            response.raise_for_status()
            result = response.json() if 'json' in response.headers.get('content-type', '') and response.content else None
            return dict(status=response.status_code, result=project(result))
    except accounts.httpx.HTTPStatusError as exc:
        raise ToolError(f'{service} returned HTTP {exc.response.status_code}. Check sign-in and parameters.') from None
    except Exception:
        raise ToolError(f'Check {service} connectivity and local sign-in. Verify state before retrying.') from None


@mcp.tool(annotations=READ)
def services() -> dict:
    """Local API resources and saved sign-in availability. Use homelab_components for live inventory."""
    result = {name: dict(auth='local configuration' if name in accounts.ARR else
                       'saved' if accounts.stored(name) else 'sign-in needed', resources=resources.split())
            for name, resources in {**RESOURCES, 'kuma': 'monitor maintenance'}.items()}

    result.update(nextcloud=dict(auth='local occ', operations=['nextcloud', 'nextcloud_change']),
                  ollama=dict(auth='AWAC gateway', operations=['ollama', 'awac_status', 'awac_set_27b']))
    return result


def resource_path(service, resource, item):
    if service not in RESOURCES or resource not in RESOURCES[service].split():
        raise ToolError('Choose an API collection from services.')
    if item and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', item):
        raise ToolError('Expected a single record ID.')
    return resource + ('/' + item if item else '')


@mcp.tool(annotations=READ)
def service_read(service: str, resource: str, item: str = '', query: dict[str, str] | None = None) -> dict:
    """Read safe fields from a collection listed by services, optionally by ID. npm = Nginx Proxy Manager."""
    path = resource_path(service, resource, item)
    if path in ('containers/watch', 'Library/scan', 'Library/Refresh', 'torrents/start', 'torrents/stop',
                    'torrents/recheck', 'torrents/reannounce'):
        raise ToolError('Use service_change for this operation.')
    return request(service, 'GET', path, query)


@mcp.tool(annotations=WRITE)
def service_change(service: str, resource: str, method: Literal['POST', 'PUT', 'PATCH', 'DELETE'],
                   item: str = '', action: str = '', body: dict[str, Any] | None = None,
                   query: dict[str, str] | None = None) -> dict:
    """Native API change using a collection from services and optional ID. No secrets. POST actions include npm enable/disable or seerr approve/decline."""
    path = resource_path(service, resource, item)
    if action:
        allowed = {'wud': ('watch', 'snooze'), 'npm': ('enable', 'disable', 'renew'), 'seerr': ('approve', 'decline', 'retry'),
                   'audiobookshelf': ('scan',), 'jellyfin': ('Refresh',)}
        if not item or method != 'POST' or action not in allowed.get(service, ()):
            raise ToolError('Invalid record action.')
        path += '/' + action
    return request(service, method, path, query, body)


@mcp.tool(annotations=READ)
def kuma_list(kind: Literal['monitor', 'maintenance'] = 'monitor', query: str = '', offset: int = 0) -> dict:
    """Search native Kuma names, 20 per page. Use these numeric IDs for kuma_read and kuma_change."""
    ready = Event()
    rows = []

    def receive(data):
        items = data.values() if isinstance(data, dict) else data
        rows[:] = [project(row) for row in items if query.casefold() in
                   str(row.get('name') or row.get('title')).casefold()]
        ready.set()

    try:
        with accounts.kuma() as client:
            client.on(kind + 'List', receive)
            accounts.rpc(client, 'loginByToken', accounts.access('kuma'))
            accounts.rpc(client, 'get' + kind.title() + 'List')
            if not ready.wait(5):
                raise TimeoutError
    except Exception:
        raise ToolError('Kuma inventory unavailable. Check sign-in.') from None
    return dict(total=len(rows), rows=rows[offset:offset+20])


def kuma_call(event, *args):
    try:
        token = accounts.access('kuma')
        with accounts.kuma() as client:
            accounts.rpc(client, 'loginByToken', token)
            return accounts.rpc(client, event, *args)
    except Exception:
        raise ToolError('Check Kuma sign-in, ID and connection. Verify state before retrying.') from None


@mcp.tool(annotations=READ)
def kuma_read(kind: Literal['monitor', 'maintenance'], id: PositiveInt) -> dict:
    """Read safe fields by native numeric Kuma ID. For live health use homelab_components with source Kuma."""
    return project(kuma_call('get' + kind.title(), id)[kind])


@mcp.tool(annotations=WRITE)
def kuma_change(kind: Literal['monitor', 'maintenance'],
                action: Literal['add', 'edit', 'pause', 'resume', 'delete'],
                id: PositiveInt | None = None, values: dict[str, Any] | None = None) -> dict:
    """Change one native Kuma record. For add supply full values. Edit merges supplied fields with the record locally. Delete excludes children."""
    if (action == 'add') != (id is None) or bool(values) != (action in ('add', 'edit')):
        raise ToolError('Supply an ID except for add, and values only for add/edit.')
    if values and 'id' in values:
        raise ToolError('Use id outside values.')
    suffix = kind.title()
    if action == 'edit':
        current = kuma_call('get' + suffix, id)[kind]
        result = kuma_call('edit' + suffix, {**current, **values, 'id': id})
    elif action == 'add':
        result = kuma_call('add' if kind == 'monitor' else 'addMaintenance', values)
    else:
        args = (id, False) if action == 'delete' and kind == 'monitor' else (id,)
        result = kuma_call(action + suffix, *args)
    return dict(ok=True, id=result.get(kind + 'ID', id))

def occ(*args):
    return subprocess.check_output([accounts.DOCKER, '--context', 'desktop-linux', 'exec',
                                    '--user', 'www-data', 'nextcloud-aio-nextcloud', 'php', 'occ', *args],
                                   creationflags=subprocess.CREATE_NO_WINDOW, timeout=90, text=True,
                                   stderr=subprocess.DEVNULL)


@mcp.tool(annotations=READ)
def nextcloud(view: Literal['status', 'apps'] = 'status') -> dict:
    """Nextcloud AIO status or installed apps with versions via the local occ interface."""
    return json.loads(occ('status' if view == 'status' else 'app:list', '--output=json'))


@mcp.tool(annotations=WRITE)
def nextcloud_change(action: Literal['enable', 'disable', 'maintenance-on', 'maintenance-off'],
                     app: str = '') -> dict:
    """Enable or disable an installed Nextcloud app, or toggle maintenance mode (interrupts access)."""
    if action.startswith('maintenance-'):
        if app:
            raise ToolError('Maintenance mode applies to the whole instance.')
        occ('maintenance:mode', '--' + action.split('-')[1])
        return nextcloud()
    before = nextcloud('apps')
    source = 'disabled' if action == 'enable' else 'enabled'
    if not re.fullmatch('[a-z][a-z0-9_-]*', app) or app not in before[source]:
        raise ToolError('Choose an installed app in the opposite state.')
    occ('app:' + action, app)
    return dict(app=app, enabled=app in nextcloud('apps')['enabled'])


@mcp.tool(annotations=READ)
def ollama(view: Literal['tags', 'ps'] = 'ps') -> list[dict]:
    """Models available (tags) or resident (ps) via the local AWAC gateway. For residency changes see awac_set_27b."""
    response = accounts.httpx.get('http://127.0.0.1:11434/api/' + view, trust_env=False, timeout=10)
    return [{k: row[k] for k in ('name', 'size', 'size_vram', 'expires_at', 'context_length') if k in row}
            for row in response.raise_for_status().json()['models']]
