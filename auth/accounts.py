"""Windows-only credentials for local service APIs. Never return secrets to MCP."""
from contextlib import contextmanager
import os
import json
from pathlib import Path
import re
import subprocess
import ssl
import time
from uuid import uuid4
import xml.etree.ElementTree as XML

import httpx
import jwt
import pywintypes
import requests
import socketio
import win32cred
import win32event

ARR = {'sonarr': 8989, 'radarr': 7878, 'lidarr': 8686, 'prowlarr': 9696}
DOCKER_ROOT = Path(os.environ.get('LABMCP_DOCKER_ROOT', 'D:/Docker'))
DOCKER = r'C:\Program Files\Docker\Docker\resources\bin\docker.exe'


def arr_access(service):
    # Match HLV media.endpoint and media.credential. Never cache or export the app key.
    port = ARR[service]
    template = '{{json .Config.Image}} {{range .Mounts}}{{if eq .Destination "/config"}}{{.Source}}{{end}}{{end}}'
    command = [DOCKER, '--context', 'desktop-linux']
    name = 'local-' + service
    image, mount = subprocess.check_output(command + ['inspect', '--format', template, name],
                                            text=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW).strip().split(' ', 1)
    address = subprocess.check_output(command + ['port', name, str(port) + '/tcp'],
                                      text=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW).strip()
    folder = DOCKER_ROOT / 'Volumes' / service
    path = folder / 'config.xml'
    if (not json.loads(image).startswith('lscr.io/linuxserver/' + service + '@sha256:')
            or Path(mount) != folder or address != f'127.0.0.1:{APIS[service][0]}'
            or path.resolve(strict=True) != path or path.stat().st_size > 65536):
        raise ValueError('Media binding changed')
    data = path.read_bytes()
    if b'<!DOCTYPE' in data.upper():
        raise ValueError('Unexpected media configuration')
    key = XML.fromstring(data).findtext('ApiKey', '')
    if not re.fullmatch('[0-9A-Fa-f]{32}', key):
        raise ValueError('Missing media authorization')
    return key


# Loopback port, API prefix, protected verification resource, authentication header.
APIS = {
    'dashboarr': (443, '/ui/api', 'overview', 'Cookie'),
    'pocketrisu': (6001, '/api', 'backup/server/list', 'risu-auth'),
    'npm': (81, '/api', 'nginx/proxy-hosts', 'Authorization'),
    'sonarr': (8989, '/api/v3', 'system/status', 'X-Api-Key'),
    'radarr': (7878, '/api/v3', 'system/status', 'X-Api-Key'),
    'lidarr': (9435, '/api/v1', 'system/status', 'X-Api-Key'),
    'prowlarr': (9696, '/api/v1', 'system/status', 'X-Api-Key'),
    'seerr': (9535, '/api/v1', 'auth/me', 'X-Api-Key'),
    'audiobookshelf': (9436, '/api', 'libraries', 'Authorization'),
    'open-webui': (3000, '/api/v1', 'auths/', 'Authorization'),
    'photoprism': (9434, '/api/v1', 'photos?count=1', 'Authorization'),
    'qbittorrent': (9432, '/api/v2', 'app/version', 'Cookie'),
    'kavita': (9437, '/api', 'Library/libraries', 'Authorization'),
    'wud': (4302, '/api', 'containers', 'Cookie'),
    'jellyfin': (8096, '', 'System/Info', 'Authorization'),
}


def stored(service):
    try:
        row = win32cred.CredRead('LabMCP/' + service, win32cred.CRED_TYPE_GENERIC)
    except pywintypes.error as exc:
        if exc.winerror == 1168:
            return {}
        raise
    return json.loads(row['CredentialBlob'].decode('utf-16-le'))


def save(service, record):
    win32cred.CredWrite(dict(Type=win32cred.CRED_TYPE_GENERIC, TargetName='LabMCP/' + service,
                             UserName='LabMCP', CredentialBlob=json.dumps(record),
                             Persist=win32cred.CRED_PERSIST_LOCAL_MACHINE), 0)


@contextmanager
def socket_client(port, on_agent=None):
    with requests.Session() as session:
        session.trust_env = False
        client = socketio.Client(reconnection=False, http_session=session)
        if on_agent:
            client.on('agent', on_agent)
        client.connect(f'http://127.0.0.1:{port}', transports=['websocket'], wait_timeout=8)
        try:
            yield client
        finally:
            client.disconnect()


def kuma():
    return socket_client(4301)


def rpc(client, event, *args):
    result = client.call(event, args, timeout=15)
    if not isinstance(result, dict) or result.get('ok') is not True:
        raise ValueError('Kuma rejected the request')
    return result


def http(service):
    if service == 'dashboarr':
        return httpx.Client(base_url='https://dashboarr.lab.home.arpa/ui/api/',
                            verify=ssl.create_default_context(), trust_env=False, timeout=15)
    port, prefix, _, _ = APIS[service]
    return httpx.Client(base_url=f'http://127.0.0.1:{port}{prefix}/', trust_env=False, timeout=15)


def headers(service, token):
    key = APIS[service][3]
    if service == 'dashboarr':
        return {'Cookie': token, 'Origin': 'https://dashboarr.lab.home.arpa'}
    if service == 'jellyfin':
        if not re.fullmatch('[A-Za-z0-9_-]+', token):
            raise ValueError('Invalid Jellyfin token')
        return {key: 'MediaBrowser Client="LabMCP", Device="Windows", DeviceId="LabMCP-Windows", '
                     f'Version="1.0", Token="{token}"'}
    if service == 'qbittorrent':
        auth = {'Authorization': 'Bearer ' + token} if token.startswith('qbt_') else {key: token}
        return {**auth, 'Referer': 'http://127.0.0.1:9432/'}
    return {key: ('Bearer ' if key == 'Authorization' else '') + token}


def refresh(client, token):
    data = client.get('tokens', params={'expiry': '30d'}, headers=headers('npm', token)).raise_for_status().json()
    return dict(token=data['token'], expires=data['expires'])


def save_audio(client, user):
    token = user['accessToken']
    client.get('libraries', headers=headers('audiobookshelf', token)).raise_for_status()
    save('audiobookshelf', dict(token=token, refresh=user['refreshToken']))


def renew(service, record):
    with http(service) as client:
        if service == 'pocketrisu':
            response = client.post('token/refresh', headers=headers(service, record['token']))
            save(service, dict(token=response.raise_for_status().json()['token']))
        elif service == 'npm':
            save(service, refresh(client, record['token']))
        elif service == 'audiobookshelf':
            result = client.post('http://127.0.0.1:9436/auth/refresh',
                                 headers={'x-refresh-token': record['refresh']}).raise_for_status().json()
            save_audio(client, result['user'])
        elif service == 'open-webui':
            result = client.post('auths/sessions/refresh', json={
                'refresh_token': record['refresh'], 'request_id': str(uuid4())}).raise_for_status().json()
            save(service, dict(token=result['token'], refresh=result['refresh_token']))
        elif service == 'kavita':
            result = client.post('account/refresh-token', json={
                'token': record['token'], 'refreshToken': record['refresh']}).raise_for_status().json()
            save(service, dict(token=result['token'], refresh=result['refreshToken']))


# Only the local enrollment command can enable password sign-in for these services.
LOGIN = {'npm': 'local-nginx-proxy-manager', 'kuma': 'local-uptime-kuma', 'wud': 'wud',
         'photoprism': 'photoprism', 'kavita': 'kavita', 'audiobookshelf': 'local-audiobookshelf',
         'open-webui': 'open-webui', 'dashboarr': 'dashboarr-backend', 'pocketrisu': 'local-pocketrisu'}


def binding(service):
    template = '{{.Id}} {{.Image}} {{.State.Status}} {{json .NetworkSettings.Ports}}'
    info = subprocess.check_output([DOCKER, '--context', 'desktop-linux', 'inspect',
                                    '--format', template, 'dockge' if service == 'dockge' else LOGIN[service]], text=True, timeout=8,
                                   stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    cid, image, state, ports = info.strip().split(' ', 3)
    if state != 'running':
        raise ValueError('Login service offline')
    if service != 'dashboarr':
        port = {'kuma': 4301, 'dockge': 5001}.get(service) or APIS[service][0]
        if not any(b['HostIp'] == '127.0.0.1' and b['HostPort'] == str(port)
                   for group in json.loads(ports).values() for b in group or []):
            raise ValueError('Local login address changed')
    return image


@contextmanager
def session_lock(service):
    lock = win32event.CreateMutex(None, False, 'Local\\LabMCP-' + service)
    try:
        if win32event.WaitForSingleObject(lock, 45000) not in (0, 128):
            raise TimeoutError('Session renewal is busy')
        try:
            yield
        finally:
            win32event.ReleaseMutex(lock)
    finally:
        lock.Close()


def reconnect(service, previous):
    from auth import signin
    if service not in LOGIN:
        raise ValueError('Manual authorization required')
    with session_lock(service):
        current = stored(service)
        if current.get('token') and current.get('token') != previous:
            return current['token']
        profile = stored('login/' + service)
        if not profile or profile.get('blocked') or profile['image'] != binding(service):
            raise ValueError('Check local login authorization')
        try:
            signin.login(service, profile['user'], profile['password'])
        except httpx.TransportError:
            raise ValueError('Automatic sign-in service unavailable') from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 401, 403):
                raise
            save('login/' + service, dict(profile, blocked=True))
            raise ValueError('Automatic sign-in paused after a failed attempt') from None
        except ValueError:
            save('login/' + service, dict(profile, blocked=True))
            raise ValueError('Automatic sign-in paused after a failed attempt') from None
        return stored(service)['token']


def access(service):
    if service in ARR:
        return arr_access(service)
    record = stored(service)
    if not record:
        return reconnect(service, None)
    if service in ('npm', 'pocketrisu') or record.get('refresh'):
        expires = jwt.decode(record['token'], options={'verify_signature': False})['exp']
        if expires < time.time() + (604800 if service == 'npm' else 120):
            with session_lock(service):
                if stored(service) == record:
                    try:
                        renew(service, record)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code not in (400, 401, 403):
                            raise
                        return reconnect(service, record['token'])
                record = stored(service)
    return record['token']


def authenticate_kuma(client):
    token = access('kuma')
    try:
        rpc(client, 'loginByToken', token)
    except ValueError:
        rpc(client, 'loginByToken', reconnect('kuma', token))


def authenticated_request(service, client, method, path, query, body):
    token = access(service)
    payload = {'data': body} if service == 'qbittorrent' else {'json': body}

    def send():
        return client.request(method, path, params=query, **payload, headers=headers(service, token))

    if method != 'GET' and service in LOGIN:
        # Reauthenticate before a write. A submitted write is never replayed.
        probe = client.get(APIS[service][2], headers=headers(service, token))
        if probe.status_code == 401:
            token = reconnect(service, token)
        else:
            probe.raise_for_status()
    response = send()
    if method == 'GET' and response.status_code == 401 and service in LOGIN:
        token = reconnect(service, token)
        response = send()
    return response


def enroll(service, user, secret, otp):
    if service == 'kuma':
        with kuma() as client:
            record = dict(token=rpc(client, 'login', dict(username=user, password=secret, token=otp))['token'])
        with kuma() as client:
            rpc(client, 'loginByToken', record['token'])
            rpc(client, 'getMonitorList')
    else:
        with http(service) as client:
            if service == 'npm':
                result = client.post('tokens', json=dict(identity=user, secret=secret)).raise_for_status().json()
                if 'challenge_token' in result:
                    result = client.post('tokens/2fa', json=dict(challenge_token=result['challenge_token'], code=otp)).raise_for_status().json()
                record = refresh(client, result['token'])
            else:
                record = dict(token=secret)
            auth = headers(service, record['token'])
            if service == 'qbittorrent':
                if not re.fullmatch('qbt_[A-Za-z0-9]{28}', secret):
                    raise ValueError('Invalid API key format')
                data = client.get('transfer/info', headers=auth).raise_for_status().json()
                if 'dl_info_speed' not in data:
                    raise ValueError('Missing transfer information')
            else:
                data = client.get(APIS[service][2], headers=auth).raise_for_status().json()
                if service == 'jellyfin' and not data.get('Version'):
                    raise ValueError('Missing server information')
    save(service, record)
