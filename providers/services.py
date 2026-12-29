"""Native application operations on fixed local endpoints."""
from concurrent.futures import ThreadPoolExecutor
import json
import re
import subprocess
from threading import Event
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import PositiveInt

from auth import accounts

mcp = FastMCP('Services')
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)
RESOURCES = {
    'dashboarr': 'overview backups/web',
    'pocketrisu': 'session/lock-status asset-manifests/stats backup/server/list backup/server/save db/flush',
    'npm': 'nginx/proxy-hosts nginx/redirection-hosts nginx/dead-hosts nginx/streams nginx/certificates nginx/access-lists',
    'sonarr': 'series episode episodefile',
    'radarr': 'movie moviefile',
    'lidarr': 'artist album track trackfile',
    'prowlarr': 'indexer indexerstats application',
    'seerr': 'request media user auth/me',
    'audiobookshelf': 'libraries items collections playlists',
    'open-webui': 'models/list models chats',
    'photoprism': 'albums photos labels',
    'wud': 'containers containers/watch watchers triggers registries',
    'qbittorrent': 'app/version app/webapiVersion app/preferences app/setPreferences torrents/info torrents/categories '
                   'torrents/start torrents/stop torrents/recheck torrents/reannounce torrents/setCategory '
                   'torrents/setDownloadLimit torrents/setUploadLimit transfer/info transfer/getSpeedLimits '
                   'transfer/setSpeedLimits transfer/speedLimitsMode transfer/toggleSpeedLimitsMode',
    'kavita': 'Library/libraries Library/scan Series Series/all-series',
    'jellyfin': 'System/Info System/Configuration Library/Refresh Library/VirtualFolders Items ScheduledTasks '
                'ScheduledTasks/Running Sessions Users Plugins Libraries/AvailableOptions Repositories Backup',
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
             'uptimeMs encryptionEnabled generatedAt devices instances webhooks backups deviceId platform appVersion '
             'createdAt lastSeenAt invalid kind useRemote pollMs updatedAt paired sizeBytes configVersion exportedAt '
             'revision filename size manifests liveManifests rawBytes storedBytes cacheEntries cacheRawBytes ok success '
             'ServerName ProductName IsShuttingDown HasPendingRestart IsEnabled LastExecutionResult State CurrentProgressPercentage '
             'dl_info_speed up_info_speed dl_rate_limit up_rate_limit connection_status speed progress category hash '
             'download_limit upload_limit dl_limit up_limit alt_dl_limit alt_up_limit queueing_enabled max_active_downloads '
             'max_active_uploads max_active_torrents pageInfo permissions requestCount movieCount tvCount count total totalRecords TotalRecordCount page pageSize UID Title PhotoUID'.split())


def project(value):
    if isinstance(value, list):
        return [project(item) for item in value]
    if isinstance(value, dict):
        return {key: project(item) for key, item in value.items()
                if key in PUBLIC or key in ('items', 'Items', 'results', 'records', 'libraries', 'data')}
    return value


# Match HLV's local Seerr adapter. Authentication stays within the pinned container.
SEERR_IMAGE = 'sha256:aadee014b40e28cf9aa4928bc9d1183a6eb08f8c44d543cddc9efdcb16549be2'
SEERR_CLIENT = r"""
const fs = require('node:fs');
async function run() {
    const {method,path,query,body,fields} = JSON.parse(fs.readFileSync(0,'utf8'));
    const file = '/app/config/settings.json';
    if (fs.realpathSync(file)!==file || !fs.lstatSync(file).isFile() || fs.statSync(file).size>1048576) throw Error();
    const key = JSON.parse(fs.readFileSync(file,'utf8')).main.apiKey;
    if (typeof key!=='string' || !/^[!-~]{16,256}$/.test(key)) throw Error();
    const url = new URL('http://127.0.0.1:5055/api/v1/'+path);
    url.search = new URLSearchParams(query || {}).toString();
    const res = await fetch(url,{method,redirect:'error',signal:AbortSignal.timeout(12000),
        headers:{'X-Api-Key':key,'Content-Type':'application/json'},
        body:body===null ? undefined : JSON.stringify(body)});
    const result = res.ok && res.headers.get('content-type')?.includes('json') ? await res.json() : null;
    process.stdout.write(JSON.stringify({status:res.status,result},['status','result','results','records',...fields]));
}
run().catch(()=>process.exit(1));
"""


def seerr_request(method, path, query, body):
    docker = [accounts.DOCKER, '--context', 'desktop-linux']
    options = dict(text=True, timeout=18, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    template = '{{.Id}} {{.Image}} {{range .Mounts}}{{if eq .Destination "/app/config"}}{{.Name}}{{end}}{{end}}'
    identity = subprocess.check_output(docker + ['inspect', '--format', template, 'seerr'], **options)
    cid, image, volume = identity.split()
    if image != SEERR_IMAGE or volume != 'local-seerr-data' or not re.fullmatch('[0-9a-f]{64}', cid):
        raise ToolError('Seerr image or configuration volume changed. Check the local binding.')
    payload = dict(method=method, path=path, query=query, body=body, fields=sorted(PUBLIC))
    data = json.loads(subprocess.check_output(
        docker + ['exec', '-i', '--user', 'node:node', cid, 'node', '-e', SEERR_CLIENT],
        input=json.dumps(payload), **options))
    if not 200 <= data['status'] < 300:
        raise ToolError(f"Seerr returned HTTP {data['status']}. Check the operation.")
    return data


def request(service, method, path, query=None, body=None):
    try:
        if service == 'seerr':
            return seerr_request(method, path, query, body)
        with accounts.http(service) as client:
            response = accounts.authenticated_request(service, client, method, path, query, body)
            response.raise_for_status()
            result = response.json() if 'json' in response.headers.get('content-type', '') and response.content else None
            if service == 'qbittorrent' and path in ('app/version', 'app/webapiVersion', 'transfer/speedLimitsMode'):
                result = response.text.strip()[:40]
            return dict(status=response.status_code, result=project(result))
    except ToolError:
        raise
    except accounts.httpx.HTTPStatusError as exc:
        raise ToolError(f'{service} returned HTTP {exc.response.status_code}. Check sign-in and parameters.') from None
    except Exception:
        raise ToolError(f'Check {service} connectivity and local sign-in. Verify state before retrying.') from None


@mcp.tool(annotations=READ)
def dockge_stacks() -> list[dict]:
    """List local Compose stacks, status and Dockge ownership without returning Compose secrets."""
    login = accounts.stored('login/dockge')
    if not login or accounts.binding('dockge') != login['image']:
        raise ToolError('Verify Dockge enrollment and image before signing in.')
    ready = Event()
    stacks = []
    states = {1: 'draft', 2: 'created', 3: 'running', 4: 'exited'}

    def receive(event, data):
        if event == 'stackList' and data.get('ok') and data.get('endpoint') == '':
            stacks.extend(dict(name=row['name'], status=states.get(row['status'], 'unknown'),
                               managed=row['isManagedByDockge']) for row in data['stackList'].values())
            ready.set()

    with accounts.socket_client(5001, receive) as client:
        result = client.call('login', dict(username=login['user'], password=login['password']), timeout=10)
        if not result.get('ok') or not ready.wait(10):
            raise ToolError('Dockge sign-in or inventory failed.')
    return sorted(stacks, key=lambda row: row['name'])


@mcp.tool(annotations=READ)
def services() -> dict:
    """Local API resources and saved sign-in availability. Use homelab_components for live inventory."""
    result = {name: dict(auth='local configuration' if name in accounts.ARR or name == 'seerr' else
                       'saved' if accounts.stored(name) else 'sign-in needed', resources=resources.split())
            for name, resources in {**RESOURCES, 'kuma': 'monitor maintenance'}.items()}

    for name in accounts.LOGIN:
        profile = accounts.stored('login/' + name)
        result[name]['autoLogin'] = 'paused' if profile.get('blocked') else 'enabled' if profile else 'off'
    result['dockge'] = dict(auth='saved' if accounts.stored('login/dockge') else 'sign-in needed',
                            operations=['dockge_stacks'])
    result.update(nextcloud=dict(auth='local occ', operations=['nextcloud', 'nextcloud_change']),
                  ollama=dict(auth='AWAC gateway', operations=['ollama', 'awac_status', 'awac_set_27b', 'awac_set_35b']))
    from providers import native
    for name in native.DATABASES:
        actions = ('vacuum analyze checkpoint' if name in native.POSTGRES else
                   'snapshot rewrite-aof' if name in native.REDIS else 'check-tables analyze')
        result[name] = dict(operations=['database_status', 'database_maintenance'], actions=actions.split())
    result['component_probe'] = dict(containers=[*native.PROBES, 'artex-web'])
    result['ollama']['operations'].extend(['ollama_backend', 'ollama_model'])
    result['ollama']['backends'] = native.OLLAMA
    result['rustdesk'] = dict(operations=['rustdesk_settings', 'rustdesk_configure'])
    result['whispersubs'] = dict(operations=['whisper_settings', 'whisper_configure'])
    result['nextcloud']['operations'].append('nextcloud_maintenance')
    return result


def resource_path(service, resource, item):
    if service not in RESOURCES or resource not in RESOURCES[service].split():
        raise ToolError('Choose an API collection from services.')
    if item and service in ('dashboarr', 'pocketrisu'):
        raise ToolError('This endpoint takes no record ID.')
    if item and service == 'qbittorrent':
        raise ToolError('Use query or body parameters for qBittorrent.')
    if item and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', item):
        raise ToolError('Expected a single record ID.')
    return resource + ('/' + item if item else '')


@mcp.tool(annotations=READ)
def service_read(service: str, resource: str, item: str = '', query: dict[str, str] | None = None) -> dict:
    """Read safe fields from a collection listed by services, optionally by ID. npm = Nginx Proxy Manager."""
    path = resource_path(service, resource, item)
    if (path in ('backups/web', 'backup/server/save', 'db/flush', 'containers/watch', 'Library/scan', 'Library/Refresh', 'ScheduledTasks/Running')
            or service == 'qbittorrent' and resource not in (
                'app/version', 'app/webapiVersion', 'app/preferences', 'torrents/info', 'torrents/categories',
                'transfer/info', 'transfer/getSpeedLimits', 'transfer/speedLimitsMode')):
        raise ToolError('Use service_change for this operation.')
    return request(service, 'GET', path, query)


@mcp.tool(annotations=WRITE)
def service_change(service: str, resource: str, method: Literal['POST', 'PUT', 'PATCH', 'DELETE'],
                   item: str = '', action: str = '', body: dict[str, Any] | None = None,
                   query: dict[str, str] | None = None) -> dict:
    """Native API change using a collection from services and optional ID. No secrets. POST actions include npm enable/disable or seerr approve/decline."""
    path = resource_path(service, resource, item)
    if service == 'dashboarr' and (path != 'backups/web' or method not in ('PUT', 'DELETE')
                                   or not body or 'expectedRevision' not in body):
        raise ToolError('Use PUT or DELETE with expectedRevision on backups/web.')
    if service == 'pocketrisu' and (method != 'POST' or path not in ('db/flush', 'backup/server/save')):
        raise ToolError('Use POST to flush or save a backup. Respect the current session lock.')
    if service == 'qbittorrent' and method != 'POST':
        raise ToolError('Use POST for qBittorrent changes.')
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
            accounts.authenticate_kuma(client)
            accounts.rpc(client, 'get' + kind.title() + 'List')
            if not ready.wait(5):
                raise TimeoutError
    except Exception:
        raise ToolError('Kuma inventory unavailable. Check sign-in.') from None
    return dict(total=len(rows), rows=rows[offset:offset+20])


def kuma_call(event, *args):
    try:
        with accounts.kuma() as client:
            accounts.authenticate_kuma(client)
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
def nextcloud(view: Literal['status', 'apps', 'push-metrics'] = 'status') -> dict:
    """Nextcloud AIO status, notify-push metrics or installed apps with versions via the local occ interface."""
    if view == 'push-metrics':
        return {key: int(value) for key, value in re.findall(r'(?m)^([^:\r\n]+): (\d+)$', occ('notify_push:metrics'))}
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
    """Models available (tags) or resident (ps) via the local AWAC gateway. For residency changes see awac_set_27b or awac_set_35b."""
    response = accounts.httpx.get('http://127.0.0.1:11434/api/' + view, trust_env=False, timeout=10)
    return [{k: row[k] for k in ('name', 'size', 'size_vram', 'expires_at', 'context_length') if k in row}
            for row in response.raise_for_status().json()['models']]


@mcp.tool(annotations=READ)
def check_services(service: str = '') -> dict:
    """Check each native connection with a live read. No changes to service settings. Use fleet for container coverage."""
    from providers import native
    names = [*RESOURCES, 'dockge', 'kuma', 'nextcloud', 'ollama', 'rustdesk', 'whispersubs', *native.OLLAMA[1:], *native.DATABASES, *native.PROBES, 'artex-web']
    if service and service not in names:
        raise ToolError('Choose a name from services.')

    def check(name):
        try:
            if name in native.DATABASES:
                native.database_status(name)
            elif name in native.PROBES or name == 'artex-web':
                report = native.component_probe(name)
                healthy = ('ok', 'idle') if name.startswith('local-whispersubs-') else ('ok',)
                if report.get('ok') is False or report.get('status', 'ok') not in healthy:
                    return 'probe failed'
                if report.get('scan', {}).get('errors'):
                    return 'probe verified with scan warnings'
                return 'probe verified'
            elif name == 'dockge':
                dockge_stacks()
            elif name == 'kuma':
                kuma_call('getMonitorList')
            elif name == 'nextcloud':
                if not nextcloud()['installed']:
                    return 'not installed'
            elif name in native.OLLAMA:
                native.ollama_backend(name)
                if name == 'ollama':
                    ollama()
            elif name == 'rustdesk':
                native.rustdesk_settings()
            elif name == 'whispersubs':
                native.whisper_settings()
            else:
                if name not in accounts.ARR and name != 'seerr' and not accounts.stored(name) and not (name in accounts.LOGIN and accounts.stored('login/' + name)):
                    return 'sign-in needed'
                path = accounts.APIS[name][2]
                if name == 'qbittorrent':
                    path = 'transfer/info'
                result = request(name, 'GET', path)
                if not isinstance(result['result'], (dict, list)):
                    return 'unexpected response'
            return 'read verified'
        except ToolError as exc:
            return str(exc) if str(exc).startswith(('Check ', 'Seerr ', name + ' returned HTTP')) else 'read failed'
        except Exception:
            return 'read failed'

    selected = [service] if service else names
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(selected, pool.map(check, selected)))
