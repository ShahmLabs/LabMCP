"""Import live Docker Desktop Compose projects into Dockge without touching containers."""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from auth import accounts

DOCKER = r'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
ROOT = accounts.DOCKER_ROOT / 'DockgeStacks'
STATE = Path(os.environ['LOCALAPPDATA']) / 'LabMCP/dockge-sync.json'
PROJECT = 'com.docker.compose.'
MOUNT = '/run/desktop/mnt/host/'


def docker(*args, data=None):
    return subprocess.run([DOCKER, '--context', 'desktop-linux', *args], input=data, check=True,
                          timeout=45, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout


def linux(path):
    return re.sub(r'^([A-Za-z]):/', lambda m: MOUNT + m[1].lower() + '/', path.replace('\\', '/'))


def require(valid, reason):
    if not valid:
        raise ValueError(reason)


def inventory():
    rows = docker('ps', '-a', '--no-trunc', '--filter', 'label=' + PROJECT + 'service',
                  '--filter', 'label=' + PROJECT + 'oneoff=False',
                  '--format', '{{.ID}} {{.Label "com.docker.compose.project"}}')
    projects = defaultdict(list)
    for line in rows.decode().splitlines():
        cid, name = line.split()
        if re.fullmatch('[a-z0-9][a-z0-9_-]*', name):
            projects[name].append(cid)
    return {name: sorted(ids) for name, ids in projects.items()}


def gateway(service, row, model):
    # The protected relay overlay is readable only by the controller.
    relay = next(m for m in row['Mounts'] if m['Destination'] == '/run/native-relay')
    require(relay['Type'] == 'volume' and not relay['RW'], 'relay ownership')
    service['volumes'] = [m for m in service['volumes'] if m['target'] != '/awac']
    service['volumes'].append(dict(type='volume', source=relay['Name'], target=relay['Destination'], read_only=True))
    model.setdefault('volumes', {})[relay['Name']] = dict(name=relay['Name'], external=True)
    service['image'] = row['Image']
    service['command'] = row['Config']['Cmd']


def verify(model, rows):
    for row in rows:
        conf = row['Config']
        service = model['services'][conf['Labels'][PROJECT + 'service']]
        require(service['image'] == conf['Image'], 'image')
        require(service.get('container_name', row['Name'][1:]) == row['Name'][1:], 'container name')
        for field, key in [('entrypoint', 'Entrypoint'), ('command', 'Cmd')]:
            if service.get(field) is not None:
                require(service[field] == conf[key], field)
        env = dict(v.split('=', 1) for v in conf['Env'] or [] if '=' in v)
        require(all(env.get(k) == str(v).replace('$$', '$') for k, v in service.get('environment', {}).items()
                    if v is not None), 'environment')
        nets = {model['networks'][n]['name'] for n in service.get('networks', {})}
        if service.get('network_mode') == 'none':
            require(not nets and row['HostConfig']['NetworkMode'] == 'none', 'offline network mode')
            nets = {'none'}
        require(nets == set(row['NetworkSettings']['Networks']), 'networks')
        ports = sorted((p.get('host_ip', ''), str(p['published']), str(p['target']) + '/' + p.get('protocol', 'tcp'))
                       for p in service.get('ports', []))
        live = sorted((b['HostIp'], b['HostPort'], port)
                      for port, bindings in row['HostConfig']['PortBindings'].items() for b in bindings or [])
        require(ports == live, 'ports')
        mounts = {}
        for mount in service.get('volumes', []):
            src = mount['source']
            if mount['type'] == 'volume':
                src = model['volumes'][src]['name']
            mounts[mount['target']] = (src, not mount.get('read_only', False))
        live_mounts = {}
        for mount in row['Mounts']:
            src = linux(mount.get('Name', mount['Source']))
            if src == '/run/host-services/docker.proxy.sock':
                src = '/var/run/docker.sock'
            live_mounts[mount['Destination']] = (src, mount['RW'])
        require(live_mounts == mounts, 'mounts')


def render(name, ids, prior, container):
    rows = json.loads(docker('inspect', *ids))
    labels = [r['Config']['Labels'] for r in rows]
    label = max(labels, key=lambda x: len(x[PROJECT + 'project.config_files'].split(',')))
    directory = Path(label[PROJECT + 'project.working_dir'])
    if any(l[PROJECT + 'project.working_dir'].startswith(linux(ROOT.as_posix()) + '/') for l in labels):
        return None
    files = label[PROJECT + 'project.config_files'].split(',')
    if name == 'local-ai' and files[-1].endswith(r'\native-residency\compose.native-relay-image.yaml'):
        files.pop()
    for file in [directory, *map(Path, files)]:
        require(file.is_absolute() and not str(file).startswith('\\\\') and
                any(file.resolve().is_relative_to(root) for root in (accounts.DOCKER_ROOT, Path.home() / 'Documents',
                                                                    Path(os.environ.get('LABMCP_PROJECTS', 'D:/Projects')), Path.home() / 'Desktop/Repositories')), 'source path')
    args = [part for f in files for part in ('-f', f)]
    model = json.loads(docker('compose', '-p', name, '--project-directory', str(directory), *args,
                              'config', '--format', 'json'))
    deployed = {l[PROJECT + 'service'] for l in labels}
    # A complete deployment can retire or rename a service. A partial rollout cannot.
    require(set(prior.get('services', [])) <= deployed or deployed == set(model['services']), 'partial deployment')
    require(deployed <= model['services'].keys(), 'missing service')
    model['services'] = {k: v for k, v in model['services'].items() if k in deployed}
    for key in ('volumes', 'networks'):
        for resource in model.get(key, {}).values():
            actual = resource['name']
            resource.clear()
            resource.update(name=actual, external=True)
    for row in rows:
        key = row['Config']['Labels'][PROJECT + 'service']
        service = model['services'][key]
        if (name, key) == ('local-ai', 'awac-gateway'):
            gateway(service, row, model)
        if service.pop('build', None):
            service.setdefault('image', row['Config']['Image'])
            service['pull_policy'] = 'never'
        for mount in service.get('volumes', []):
            if mount['type'] == 'bind':
                mount['source'] = linux(mount['source'])
                mount.setdefault('bind', {})['create_host_path'] = False
        # Preserve image-declared anonymous volumes on a Dockge redeploy.
        targets = {mount['target'] for mount in service.get('volumes', [])}
        for mount in row['Mounts']:
            target = mount['Destination']
            if (mount['Type'] == 'volume' and target not in targets and
                    target in (row['Config'].get('Volumes') or {}) and
                    re.fullmatch('[0-9a-f]{64}', mount['Name'])):
                volume = 'existing-' + mount['Name']
                model.setdefault('volumes', {})[volume] = dict(name=mount['Name'], external=True)
                service.setdefault('volumes', []).append(dict(type='volume', source=volume,
                                                              target=target, read_only=not mount['RW']))
    verify(model, rows)
    cmd = ['exec', '-i', container, 'docker', 'compose', '-p', name, '-f', '-']
    yaml = docker(*cmd, 'config', data=json.dumps(model).encode())
    effective = json.loads(docker(*cmd, 'config', '--format', 'json', data=yaml))
    verify(effective, rows)
    require(sorted(docker(*cmd, 'ps', '-aq', data=yaml).decode().split()) == ids, 'container selection')
    return yaml, sorted(deployed)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def publish(path, content, prior=None):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(content)
    try:
        if prior is None:
            tmp.rename(path)
        else:
            require(digest(path.read_bytes()) == prior, 'concurrent edit')
            tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def sync():
    require(ROOT.is_dir() and ROOT.resolve() == ROOT, 'stack directory')
    previous = STATE.read_bytes() if STATE.exists() else None
    state = json.loads(previous) if previous else {}
    check = '--check' in sys.argv
    failed = changed = False
    container = None
    for name, ids in inventory().items():
        prior = state.get(name, {})
        dest = ROOT / name / 'compose.yaml'
        if (not check and prior.get('ids') == ids) or (not prior and dest.parent.exists()):
            continue
        try:
            require(dest.resolve() == dest, 'redirected path')
            if prior and (not dest.exists() or digest(dest.read_bytes()) != prior['hash']
                          or any(f != dest for f in dest.parent.iterdir())):
                continue
            if container is None:
                container, image = docker('inspect', '-f', '{{.Id}} {{.Image}}', 'dockge').decode().split()
                require(image == accounts.stored('login/dockge').get('image'), 'Dockge image changed')
            result = render(name, ids, prior, container)
            if not result:
                continue
            content, services = result
            print(name, len(ids), 'validated')
            if check:
                continue
            dest.parent.mkdir(exist_ok=bool(prior))
            publish(dest, content, prior.get('hash'))
            state[name] = dict(ids=ids, hash=digest(content), services=services)
            changed = True
        except (ValueError, KeyError, OSError, subprocess.SubprocessError, StopIteration, TypeError) as exc:
            failed = True
            print(name, type(exc).__name__)
    if changed:
        STATE.parent.mkdir(exist_ok=True)
        publish(STATE, json.dumps(state).encode(), digest(previous) if previous else None)
    return int(failed)


if __name__ == '__main__':
    sys.exit(sync())
