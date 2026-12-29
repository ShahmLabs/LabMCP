"""Fixed native maintenance commands for the local homelab."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import re
import subprocess
from typing import Literal

from mcp.server.fastmcp.exceptions import ToolError

import httpx
from auth.accounts import DOCKER, DOCKER_ROOT
from providers.services import mcp, READ, WRITE, occ

POSTGRES = ('databases-postgres-1', 'artex-db', 'nextcloud-aio-database')
REDIS = ('databases-redis-1', 'nextcloud-aio-redis')
MARIA = 'photoprism-mariadb'
DATABASES = (*POSTGRES, *REDIS, MARIA)


def execute(container, *command, user=None, timeout=45):
    args = [DOCKER, '--context', 'desktop-linux', 'exec']
    if user:
        args.extend(['--user', user])
    try:
        return subprocess.check_output([*args, container, *command], text=True, timeout=timeout,
                                       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW).strip()
    except (OSError, subprocess.SubprocessError):
        raise ToolError(f'{container} command did not complete successfully. Check state before retrying.') from None


def postgres(name, sql):
    # Use the configured database and role inside the container. Only fixed SQL is supplied.
    return execute(name, 'sh', '-c',
                   'exec psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
                   'labmcp', sql, user='postgres', timeout=180)


def maria(sql):
    return execute(MARIA, 'sh', '-c',
                   'export MYSQL_PWD="$MARIADB_PASSWORD"; exec mariadb --user="$MARIADB_USER" '
                   '--database="$MARIADB_DATABASE" -NB -e "$1"', 'labmcp', sql, timeout=180)


def redis(name, *command):
    if name == 'nextcloud-aio-redis':
        return execute(name, 'sh', '-c', 'export REDISCLI_AUTH="$REDIS_HOST_PASSWORD"; '
                       'exec redis-cli -e --raw "$@"', 'labmcp', *command)
    return execute(name, 'redis-cli', '-e', '--raw', *command)


@mcp.tool(annotations=READ)
def database_status(container: str) -> dict:
    """Database size, workload and persistence. Use exact names from services. No application records."""
    if container in POSTGRES:
        sql = """SELECT json_build_object('database',datname,'bytes',pg_database_size(datname),
                 'connections',numbackends,'commits',xact_commit,'rollbacks',xact_rollback,
                 'deadlocks',deadlocks,'tables',(SELECT count(*) FROM pg_stat_user_tables),
                 'deadTuples',(SELECT sum(n_dead_tup) FROM pg_stat_user_tables))
                 FROM pg_stat_database WHERE datname=current_database()"""
        return json.loads(postgres(container, sql))
    if container == MARIA:
        return json.loads(maria("""SELECT JSON_OBJECT('database',DATABASE(),'tables',COUNT(*),
                       'bytes',SUM(DATA_LENGTH+INDEX_LENGTH),'estimatedRows',SUM(TABLE_ROWS))
                       FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()"""))
    if container in REDIS:
        keys = {'redis_version', 'used_memory', 'maxmemory', 'connected_clients', 'keyspace_hits',
                'keyspace_misses', 'evicted_keys', 'rdb_last_save_time', 'rdb_last_bgsave_status',
                'rdb_bgsave_in_progress', 'aof_enabled', 'aof_rewrite_in_progress', 'role'}
        info = dict(line.split(':', 1) for line in redis(container, 'INFO').splitlines() if ':' in line)
        if 'redis_version' not in info:
            raise ToolError('Redis statistics unavailable.')
        return {k: v for k, v in info.items() if k in keys or re.fullmatch(r'db\d+', k)}
    raise ToolError('Select a database from services.')


@mcp.tool(annotations=WRITE)
def database_maintenance(container: str, action: Literal['analyze', 'vacuum', 'checkpoint', 'snapshot',
                                                        'rewrite-aof', 'check-tables']) -> dict:
    """PostgreSQL analyze, vacuum or checkpoint. Redis snapshot or rewrite-aof. MariaDB check-tables or analyze. Can increase I/O."""
    if container in POSTGRES and action in ('analyze', 'vacuum', 'checkpoint'):
        postgres(container, {'analyze': 'ANALYZE', 'vacuum': 'VACUUM (ANALYZE)', 'checkpoint': 'CHECKPOINT'}[action])
    elif container in REDIS and action in ('snapshot', 'rewrite-aof'):
        if action == 'rewrite-aof' and database_status(container)['aof_enabled'] != '1':
            raise ToolError('Append-only persistence is disabled.')
        reply = redis(container, 'BGSAVE' if action == 'snapshot' else 'BGREWRITEAOF')
        return dict(acknowledgement=reply, asynchronous=True, status=database_status(container))
    elif container == MARIA and action in ('check-tables', 'analyze'):
        flag = '--check' if action == 'check-tables' else '--analyze'
        result = execute(container, 'sh', '-c',
                         'export MYSQL_PWD="$MARIADB_PASSWORD"; exec mariadb-check --user="$MARIADB_USER" '
                         '"$1" "$MARIADB_DATABASE"', 'labmcp', flag, timeout=180)
        return dict(tablesOK=sum(line.endswith('OK') for line in result.splitlines()),
                    attentionNeeded=any(not line.endswith('OK') for line in result.splitlines()))
    else:
        raise ToolError('Unsupported database/action combination.')
    return database_status(container)


# No general command, network destination, or file path comes from an MCP caller.
PROBES = {
    'rustdesk-hbbs': ('/health-probe', 'tcp', '127.0.0.1:21115'),
    'rustdesk-hbbr': ('/health-probe', 'tcp', '127.0.0.1:21117'),
    'private-coredns': ('/health-probe', 'dns', '127.0.0.1:53', 'kuma.lab.home.arpa'),
    'local-whispersubs-gpu-worker': ('curl', '-fsS', '--max-time', '6', 'http://127.0.0.1:8080/health'),
    'local-whispersubs-chunk-proxy': ('python', '-c', 'import urllib.request;print(urllib.request.urlopen('
                                     '"http://127.0.0.1:8080/health",timeout=6).read(256).decode())'),
    'wud-test-discord-watcher': ('python3', '-c', 'import json;d=json.load(open("/state/events.json"));'
                                  's=json.load(open("/state/kuma-scan.json"));'
                                  'print(json.dumps({"started":d["started_at"],"seen":len(d["seen"]),'
                                  '"scan":{k:s.get(k) for k in ("reported_day","status","watched","errors","level")}}))'),
    'artex-runner': ('sh', '-c', 'curl -fsS --max-time 6 -H "Authorization: Bearer $ARTEX_RUNNER_TOKEN" '
                            'http://127.0.0.1:8789/v1/health >/dev/null'),
    'nextcloud-aio-collabora': ('/usr/bin/coolwsd', '--probe', '--use-env-vars'),
    **{f'nextcloud-aio-{name}': ('/healthcheck.sh',) for name in ('apache', 'notify-push', 'imaginary', 'mastercontainer')},
}


@mcp.tool(annotations=READ)
def component_probe(container: str) -> dict:
    """Check a sidecar directly. CoreDNS resolves a lab name, RustDesk checks listeners, Whisper checks readiness, WUD reports watcher counts."""
    if container == 'artex-web':
        result = httpx.get('http://127.0.0.1:8787/api/health', trust_env=False, timeout=6).raise_for_status()
        return {'ok': result.json()['ok'] is True}
    if container not in PROBES:
        raise ToolError('Select a component with a probe from services.')
    result = execute(container, *PROBES[container], timeout=15)
    if container.startswith('local-whispersubs-'):
        return {'status': json.loads(result)['status']}
    if container == 'wud-test-discord-watcher':
        return json.loads(result)
    return {'ok': True}


@mcp.tool(annotations=WRITE)
def nextcloud_maintenance(action: Literal['repair', 'add-indices', 'scan-app-data', 'reset-push',
                                         'activate-office', 'update-app'], app: str = '') -> dict:
    """Nextcloud OCC maintenance. Reset-push disconnects notification clients. Update-app requires an installed app ID."""
    if action == 'update-app':
        apps = json.loads(occ('app:list', '--output=json'))
        if not re.fullmatch('[a-z][a-z0-9_-]*', app) or not any(app in items for items in apps.values()):
            raise ToolError('Choose an installed Nextcloud app.')
        command = ['app:update', app]
    elif app:
        raise ToolError('Only update-app takes an app ID.')
    else:
        command = [{'repair': 'maintenance:repair', 'add-indices': 'db:add-missing-indices',
                    'scan-app-data': 'files:scan-app-data', 'reset-push': 'notify_push:reset',
                    'activate-office': 'richdocuments:activate-config'}[action]]
    occ(*command, '--no-interaction')
    return dict(command=command, status=json.loads(occ('status', '--output=json')))


OLLAMA = ('ollama', 'ollama-cpu')


@mcp.tool(annotations=READ)
def ollama_backend(container: Literal['ollama', 'ollama-cpu']) -> dict:
    """Inspect installed and running models directly on the GPU or CPU Ollama server."""
    return {verb: execute(container, 'ollama', verb).splitlines()[1:] for verb in ('list', 'ps')}


@mcp.tool(annotations=WRITE)
def ollama_model(container: Literal['ollama', 'ollama-cpu'], action: Literal['pull', 'copy', 'remove', 'stop'],
                 model: str, destination: str = '') -> dict:
    """Manage local models. Pull accepts official library names. Copy to a new tag. AWAC-owned models stay under awac_set_27b or awac_set_35b."""
    from awac import MODELS
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]*(?::[a-zA-Z0-9_.-]+)?', model):
        raise ToolError('Use a local library model name and optional tag.')
    installed = {row.split()[0] for row in ollama_backend(container)['list']}
    canonical = model if ':' in model else model + ':latest'
    if action != 'pull' and canonical not in installed:
        raise ToolError('Choose an installed model.')
    if action != 'copy' and canonical.casefold() in {v.casefold() for v in MODELS.values()}:
        raise ToolError('Use AWAC for managed models.')
    if action == 'copy':
        if not re.fullmatch(r'[a-z0-9][a-z0-9._-]*:[a-z0-9._-]+', destination) or destination in installed:
            raise ToolError('Provide a new local name:tag.')
        execute(container, 'ollama', 'cp', model, destination)
    elif destination:
        raise ToolError('Only copy accepts a destination.')
    else:
        execute(container, 'ollama', 'rm' if action == 'remove' else action, model, timeout=900)
    return ollama_backend(container)


WHISPER = DOCKER_ROOT / 'Compose/whispersubs-worker'
WHISPER_FILES = ('compose.yaml', 'compose.chunk.yaml')
WHISPER_FIELDS = {
    'WHISPER_IDLE_MINUTES': (0, 0, 1440), 'WHISPER_MAX_LEN': (0, 0, 500),
    'WHISPER_MAX_CONTEXT': (0, 0, 16384), 'CHUNK_SECONDS': (1, 10, 600), 'MAX_CUE_SECONDS': (1, 1, 60),
}


def compose_files(folder, names):
    paths = [folder / name for name in names]
    if any(p.resolve(strict=True) != p or not p.is_file() for p in paths):
        raise ToolError('Compose configuration paths changed.')
    return [p.read_bytes() for p in paths]


def whisper_field(data, name):
    pattern = rb'(?m)^      ' + name.encode() + rb': "([0-9]+)"\r?$'
    matches = list(re.finditer(pattern, data))
    if len(matches) != 1:
        raise ToolError('Expected one literal integer setting.')
    return matches[0]


@mcp.tool(annotations=READ)
def whisper_settings() -> dict:
    """WhisperSubs worker and proxy settings on disk. Use revision when changing one field."""
    files = compose_files(WHISPER, WHISPER_FILES)
    return dict(revision=hashlib.sha256(b'\0'.join(files)).hexdigest(),
                settings={key: int(whisper_field(files[i], key)[1]) for key, (i, _, _) in WHISPER_FIELDS.items()})


@mcp.tool(annotations=WRITE)
def whisper_configure(setting: str, value: int, revision: str) -> dict:
    """Save one validated WhisperSubs setting for the next owner-managed deployment. Does not interrupt transcription."""
    if setting not in WHISPER_FIELDS:
        raise ToolError('Choose a field from whisper_settings.')
    index, low, high = WHISPER_FIELDS[setting]
    files = compose_files(WHISPER, WHISPER_FILES)
    if revision != hashlib.sha256(b'\0'.join(files)).hexdigest() or not low <= value <= high:
        raise ToolError(f'Refresh the revision and use a value in {low}–{high}.')
    match = whisper_field(files[index], setting)
    start, end = match.span(1)
    content = files[index][:start] + str(value).encode() + files[index][end:]
    save_compose(WHISPER, WHISPER_FILES, 'whispersubs-worker', files, index, content)
    return dict(previous=int(match[1]), pendingDeployment=content != files[index], **whisper_settings())


def save_compose(folder, names, project, files, index, content):
    paths = [folder / name for name in names]
    with tempfile.NamedTemporaryFile(dir=folder, suffix='.yaml', delete=False) as handle:
        staging = Path(handle.name)
        handle.write(content)
    try:
        target = paths[index]
        paths[index] = staging
        subprocess.run([DOCKER, '--context', 'desktop-linux', 'compose', '-p', project,
                        *(arg for path in paths for arg in ('-f', str(path))), 'config', '--quiet'],
                       capture_output=True, check=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        if files != compose_files(folder, names):
            raise ToolError('Settings changed during validation.')
        if content != files[index]:
            os.replace(staging, target)
    finally:
        staging.unlink(missing_ok=True)


RUST = DOCKER_ROOT / 'RustDesk'
RUST_FILES = ('compose.yaml', 'compose.security.yaml', 'rustdesk.health.json')


def rendezvous(files):
    matches = list(re.finditer(rb'(?m)^(    command: hbbs -r [a-zA-Z0-9.-]+:21117)'
                               rb'(?: -M (\d+))?(?: -s (\d+))?(?=\r?$)', files[0]))
    if len(matches) != 1:
        raise ToolError('Review the RustDesk command before editing.')
    match = matches[0]
    return match, dict(revision=hashlib.sha256(b'\0'.join(files)).hexdigest(),
                       receive_buffer=int(match[2] or 0), serial=int(match[3] or 0))


@mcp.tool(annotations=READ)
def rustdesk_settings() -> dict:
    """RustDesk hbbs UDP receive buffer and config serial on disk. Zero uses default."""
    return rendezvous(compose_files(RUST, RUST_FILES))[1]


@mcp.tool(annotations=WRITE)
def rustdesk_configure(revision: str, receive_buffer: int, serial: int) -> dict:
    """Set RustDesk hbbs receive buffer (bytes, subject to host limits) and config serial for next deployment."""
    files = compose_files(RUST, RUST_FILES)
    match, current = rendezvous(files)
    if revision != current['revision'] or not 0 <= receive_buffer <= 16777216 or not 0 <= serial <= 4294967295:
        raise ToolError('Check revision, buffer (0–16777216) and serial (0–4294967295).')
    flags = (f' -M {receive_buffer}' if receive_buffer else '') + (f' -s {serial}' if serial else '')
    content = files[0][:match.end(1)] + flags.encode() + files[0][match.end():]
    save_compose(RUST, RUST_FILES, 'rustdesk', files, 0, content)
    return dict(pendingDeployment=content != files[0], **rustdesk_settings())
