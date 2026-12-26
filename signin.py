"""Interactive local account enrollment. Passwords are used only during login."""
from getpass import getpass
import sys

import accounts as a


def login(name, user, password):
    if name in ('npm', 'kuma'):
        a.enroll(name, user, password, '')
        return
    port, _, probe, _ = a.APIS[name]
    base = f'http://127.0.0.1:{port}'
    with a.http(name) as client:
        auth = dict(username=user, password=password)
        if name == 'seerr':
            client.post('auth/local', json=dict(email=user, password=password)).raise_for_status()
        elif name == 'wud':
            client.post(base + '/auth/login', auth=(user, password)).raise_for_status()
        elif name == 'qbittorrent':
            response = client.post('auth/login', data=auth, headers={'Referer': base + '/'})
            if response.text.strip() != 'Ok.':
                raise ValueError('Login declined')
        elif name == 'audiobookshelf':
            result = client.post(base + '/login', json=auth, headers={'x-return-tokens': 'true'}).raise_for_status().json()['user']
            return a.save_audio(client, result)
        elif name == 'jellyfin':
            header = 'MediaBrowser Client="LabMCP", Device="Windows", DeviceId="LabMCP-Windows", Version="1.0"'
            result = client.post('Users/AuthenticateByName', headers={'Authorization': header},
                                 json=dict(Username=user, Pw=password)).raise_for_status().json()
            return a.enroll(name, '', result['AccessToken'], '')
        elif name == 'open-webui':
            result = client.post('auths/signin', json=dict(email=user, password=password)).raise_for_status().json()
            session = client.post('auths/sessions', headers=a.headers(name, result['token']),
                                  json={'name': 'LabMCP'}).raise_for_status().json()
            client.get(probe, headers=a.headers(name, session['token'])).raise_for_status()
            return a.save(name, dict(token=session['token'], refresh=session['refresh_token']))
        elif name == 'kavita':
            result = client.post('Account/login', json=auth).raise_for_status().json()
            client.get(probe, headers=a.headers(name, result['token'])).raise_for_status()
            return a.save(name, dict(token=result['token'], refresh=result['refreshToken']))
        elif name == 'photoprism':
            result = client.post('session', json=auth).raise_for_status().json()
            return a.enroll(name, '', result['access_token'], '')
        else:
            raise ValueError('Unsupported login')

        cookies = '; '.join(f'{key}={value}' for key, value in client.cookies.items())
        if not cookies:
            raise ValueError('No session returned')
        with a.http(name) as check:
            response = check.get(probe, headers=a.headers(name, cookies)).raise_for_status()
            if name != 'qbittorrent':
                response.json()
        a.save(name, dict(token=cookies))


if __name__ == '__main__':
    service, username = sys.argv[1:]
    login(service, username, getpass())
    print('Verified and saved', service)
