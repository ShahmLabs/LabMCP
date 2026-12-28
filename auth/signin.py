"""Interactive local account enrollment. Automatic sign-in uses Windows Credential Manager."""
from getpass import getpass
import hashlib
import sys

if __package__:
    from . import accounts as a
else:
    import accounts as a


def login(name, user, password):
    if name == 'dockge':
        with a.socket_client(5001) as client:
            result = client.call('login', dict(username=user, password=password), timeout=10)
            if not result.get('ok'):
                raise ValueError('Dockge rejected the login')
        return
    if name in ('npm', 'kuma'):
        a.enroll(name, user, password, '')
        return
    port, _, probe, _ = a.APIS[name]
    base = f'http://127.0.0.1:{port}'
    with a.http(name) as client:
        auth = dict(username=user, password=password)
        if name == 'pocketrisu':
            result = client.post('login', json={'password': hashlib.sha256(password.encode()).hexdigest()}).raise_for_status().json()
            return a.enroll(name, '', result['token'], '')
        elif name == 'dashboarr':
            client.post('login', json={'password': password}).raise_for_status()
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


def remember(service, username, password):
    image = a.binding(service)
    login(service, username, password)
    a.save('login/' + service, dict(image=image, user=username, password=password))


def key_window():
    import tkinter as tk
    from tkinter import ttk

    window = tk.Tk()
    window.title('LabMCP · Connect local services')
    frame = ttk.Frame(window, padding=22)
    frame.pack()
    ttk.Label(frame, text='Verify API keys on this PC', font=('Segoe UI', 13, 'bold')).pack(anchor='w')
    ttk.Label(frame, text='Verified keys are saved in Windows Credential Manager.').pack(anchor='w', pady=(4, 8))

    def add(name, title):
        ttk.Label(frame, text=title).pack(anchor='w', pady=(14, 4))
        row = ttk.Frame(frame)
        row.pack(fill='x')
        field = ttk.Entry(row, width=45, show='*')
        field.pack(side='left', fill='x', expand=True)
        status = ttk.Label(frame)
        status.pack(anchor='w')

        def verify():
            secret = field.get().strip()
            field.delete(0, 'end')
            status.config(text='Verifying…')
            window.update_idletasks()
            try:
                a.enroll(name, '', secret, '')
            except Exception as exc:
                reason = getattr(getattr(exc, 'response', None), 'status_code', type(exc).__name__)
                status.config(text=f'Unable to verify ({reason}). Check the key and service.')
            else:
                status.config(text='Verified and saved.')
                field.config(state='disabled')
                button.config(state='disabled')

        button = ttk.Button(row, text='Verify and save', command=verify)
        button.pack(side='right', padx=(10, 0))

    add('jellyfin', 'Jellyfin · Dashboard → API Keys')
    add('qbittorrent', 'qBittorrent · Web UI API key (qbt_…)')
    ttk.Button(frame, text='Close', command=window.destroy).pack(anchor='e', pady=(16, 0))
    window.attributes('-topmost', True)
    window.after(2500, lambda: window.attributes('-topmost', False))
    window.mainloop()


if __name__ == '__main__':
    if sys.argv[1:] == ['--keys']:
        key_window()
    elif sys.argv[1:2] == ['--remember']:
        service, username = sys.argv[2:]
        remember(service, username, getpass())
        print('Automatic sign-in enabled for', service)
    else:
        service, username = sys.argv[1:]
        login(service, username, getpass())
        print('Verified and saved', service)
