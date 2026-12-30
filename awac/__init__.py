"""AWAC controller operations for LabMCP."""
import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Annotated, Any, Literal
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import winreg

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field


AWAC_ROOT = Path(r'C:\Program Files\HomeLab\AWAC\Controller')
OLLAMA_HTTPS = 'https://ollama.lab.home.arpa'
OLLAMA_LOOPBACK = 'http://127.0.0.1:11434'
CODING_DIGESTS = {
    '27b': 'b0ea21f0484288689102d58e3ac3f45528dd5b42441627b4cab1df027d6aa10b',
    '35b': '40c7bdd2fd62becb73f69e1a2b921892047deff976376091ceba6419f8064e01',
}
WaitSeconds = Annotated[int, Field(strict=True, ge=1, le=240)]
MODELS = {
    '4b': 'qwen3.5:4b-q4_K_M',
    '27b': 'DavidAU/Qwen3.8-27B-Turbo-Fable-Cold-Fusion:iq4_xs',
    '35b': 'OS-Software/Qwen4-35B-A3B-Heretic-v3:ud-iq4_xs',
}
mcp = FastMCP('AWAC')
sys.path.insert(0, str(AWAC_ROOT))
try:
    from win_pipe import client
finally:
    sys.path.pop(0)


def _request(pipe: str, action: str, *, timeout: float = 8,
             fields: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        reply = client(pipe, {**(fields or {}), 'action': action}, timeout=timeout)
    except (OSError, TimeoutError) as exc:
        raise RuntimeError('The AWAC pipe did not acknowledge the request. Read status before retrying.') from exc
    if not isinstance(reply, dict) or reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
        raise RuntimeError('AWAC rejected the request. Read the controller status before retrying.')
    return reply['result']


def _host_memory() -> dict[str, int]:
    class PerformanceInfo(ctypes.Structure):
        _fields_ = [('cb', ctypes.c_uint32)] + [(field, ctypes.c_size_t) for field in (
            'commit_total', 'commit_limit', 'commit_peak', 'physical_total', 'physical_available',
            'system_cache', 'kernel_total', 'kernel_paged', 'kernel_nonpaged', 'page_size',
        )] + [(field, ctypes.c_uint32) for field in ('handle_count', 'process_count', 'thread_count')]

    info = PerformanceInfo()
    info.cb = ctypes.sizeof(info)
    query = ctypes.WinDLL('kernel32.dll', use_last_error=True).K32GetPerformanceInfo
    query.argtypes = (ctypes.POINTER(PerformanceInfo), ctypes.c_uint32)
    if not query(ctypes.byref(info), info.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {'available_ram_bytes': info.physical_available * info.page_size,
            'committed_bytes': info.commit_total * info.page_size,
            'commit_limit_bytes': info.commit_limit * info.page_size,
            'commit_headroom_bytes': max(0, info.commit_limit - info.commit_total) * info.page_size}


def _nvidia_memory() -> dict[str, int | bool | None]:
    class DeviceMemory(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ('total', 'free', 'used')]

    class DeviceUtilization(ctypes.Structure):
        _fields_ = [('gpu', ctypes.c_uint), ('memory', ctypes.c_uint)]

    nvml = ctypes.CDLL(str(Path(os.environ['SystemRoot']) / 'System32' / 'nvml.dll'))
    if nvml.nvmlInit_v2():
        raise RuntimeError('Unable to initialize NVML')
    try:
        count = ctypes.c_uint()
        if nvml.nvmlDeviceGetCount_v2(ctypes.byref(count)) or count.value != 1:
            raise RuntimeError('GPU memory requires one NVIDIA adapter')
        device = ctypes.c_void_p()
        if nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(device)):
            raise RuntimeError('Unable to identify the NVIDIA adapter')
        memory = DeviceMemory()
        if nvml.nvmlDeviceGetMemoryInfo(device, ctypes.byref(memory)):
            raise RuntimeError('Unable to read NVIDIA memory')
        utilization = DeviceUtilization()
        query_utilization = getattr(nvml, 'nvmlDeviceGetUtilizationRates', None)
        utilization_pct = (utilization.gpu if query_utilization is not None
                           and query_utilization(device, ctypes.byref(utilization)) == 0 else None)
        display = ctypes.c_uint()
        query_display = getattr(nvml, 'nvmlDeviceGetDisplayActive', None)
        display_active = (bool(display.value) if query_display is not None
                          and query_display(device, ctypes.byref(display)) == 0 else None)
        return {'total_bytes': memory.total, 'free_bytes': memory.free, 'used_bytes': memory.used,
                'gpu_utilization_pct': utilization_pct, 'display_active': display_active}
    finally:
        nvml.nvmlShutdown()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def awac_status(include_resources: bool = False) -> dict[str, Any]:
    """Read mode, producer gates and model progress. Optionally include physical RAM, commit and GPU headroom."""
    try:
        return _status(include_resources)
    except RuntimeError as exc:
        # During model changes the command pipe may be occupied while telemetry stays live.
        telemetry = _request('AWAC-Telemetry', 'telemetry', timeout=4)
        return {'partial': True, 'reason': str(exc), 'controller': None, 'storage': None,
                'residency': telemetry.get('Native residency'), 'health': telemetry.get('Controller health'),
                'transition': telemetry.get('Transition')}


def _status(include_resources=False):
    controller = _request('AWAC-Production', 'status')
    storage = _request('AWAC-Production', 'native-storage-status')
    telemetry = _request('AWAC-Telemetry', 'telemetry')
    with (AWAC_ROOT / 'Start-AWACController.ps1').open('rb') as launcher:
        launcher_sha256 = hashlib.file_digest(launcher, 'sha256').hexdigest().upper()
    result = {'controller': controller, 'storage': storage, 'residency': telemetry.get('Native residency'),
              'ollama': telemetry.get('Ollama'), 'health': telemetry.get('Controller health'),
              'transition': telemetry.get('Transition'), 'monitoring': telemetry.get('Monitoring'),
              'ai_availability': telemetry.get('AI availability'), 'last_event': telemetry.get('Last event'),
              'launcher_sha256': launcher_sha256}
    if include_resources:
        resources = {}
        for name, query in (('host', _host_memory), ('nvidia', _nvidia_memory)):
            try:
                resources[name] = query()
            except (AttributeError, KeyError, OSError, RuntimeError):
                resources[name] = None
        try:
            config = json.loads((AWAC_ROOT / 'state/config.pending.json').read_text(encoding='utf-8-sig'))
            ceiling = config.get('max_used_mib') if isinstance(config, dict) else None
        except (OSError, ValueError):
            ceiling = None
        resources['training_vram_ceiling_mib'] = ceiling if type(ceiling) is int else None
        result['resources'] = resources
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def awac_residency_progress() -> dict[str, Any]:
    """Read model handoff progress from AWAC's separate read-only telemetry pipe."""
    return _residency_progress(timeout=4)


def _residency_progress(*, timeout: float) -> dict[str, Any]:
    telemetry = _request('AWAC-Telemetry', 'telemetry', timeout=timeout)
    residency = telemetry.get('Native residency')
    if not isinstance(residency, dict):
        raise RuntimeError('AWAC native residency telemetry is unavailable')
    return residency


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def awac_desktop_startup_status() -> dict[str, Any]:
    """Inspect the current user's AWAC startup target and its package without launching AWAC."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
            command, kind = winreg.QueryValueEx(key, 'AWAC.Native')
    except FileNotFoundError:
        return {'registration': 'absent'}

    if not isinstance(command, str) or kind != winreg.REG_SZ:
        return {'registration': 'unsupported'}
    entry = re.fullmatch(r'"([^"]+)"(?: (--tray|--minimized))?', command)
    if not entry:
        return {'registration': 'unsupported'}
    root = AWAC_ROOT.parent
    target = Path(entry[1])
    relative = target.relative_to(root) if target.is_relative_to(root) else None
    if (relative is None or len(relative.parts) != 2 or relative.name.casefold() != 'awac.exe'
            or relative.parts[0].casefold() != 'desktop'):
        return {'registration': 'unsupported'}
    if target.resolve() != root / 'Desktop' / 'AWAC.exe':
        return {'registration': 'unsupported'}

    package = target.parent
    assembly = package / 'AWAC.dll'
    digest = None
    if assembly.is_file() and assembly.resolve() == root / 'Desktop' / 'AWAC.dll':
        with assembly.open('rb') as payload:
            digest = hashlib.file_digest(payload, 'sha256').hexdigest().upper()
    return {'registration': 'configured', 'launch_mode': (entry[2] or 'dashboard').removeprefix('--'),
            'package': relative.parts[0], 'executable_present': target.is_file(), 'assembly_sha256': digest,
            'external_startup_icons_present': all((package / 'Assets' / icon).is_file()
                                                  for icon in ('awac.ico', 'starting.ico'))}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_set_27b(action: Literal['load', 'unload'], context: Literal[65536, 131072] | None = None,
                 wait_timeout_seconds: WaitSeconds | None = None) -> dict[str, Any]:
    """Queue one 27B load or unload in Normal mode. Optionally wait 1 to 240 seconds after acceptance."""
    return _set_coding_model('27b', action, context, wait_timeout_seconds)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_set_35b(action: Literal['load', 'unload'], context: Literal[65536, 131072] | None = None,
                 wait_timeout_seconds: WaitSeconds | None = None) -> dict[str, Any]:
    """Load Qwen4 35B at 64K or 128K (default), or unload it. Optionally wait up to 240 seconds."""
    return _set_coding_model('35b', action, context, wait_timeout_seconds)


def _load_coding_model(command):
    # The desktop bridge coordinates the WhisperSubs drain with the session's other clients.
    root = AWAC_ROOT.parent
    client_dir = root / 'Desktop' / 'Client'
    approved = {
        'bridge.py': {
            '994702cd058df7506a2deaa0645ce2441af751948198401595eb77822c1dc883',
            'e9b6301a3a1a14122a54ed0efde994f4e0a8fc8e9cfd12f44850532a56ff3844',
        },
        'win_pipe.py': {'1a25c832a67cde85a3bdb695281fb437beffa108569c9fec7978f18de94630e7'},
    }
    for name, hashes in approved.items():
        path = client_dir / name
        if path.resolve(strict=True) != path or hashlib.sha256(path.read_bytes()).hexdigest() not in hashes:
            raise RuntimeError('AWAC desktop client changed. Verify the installed release before loading.')
    try:
        reply = subprocess.run([root / 'Runtime/Scripts/python.exe', '-I', '-B', client_dir / 'bridge.py',
                                'command', command], capture_output=True, timeout=105,
                               creationflags=subprocess.CREATE_NO_WINDOW, check=True)
        data = json.loads(reply.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError('Model request unconfirmed. Check residency before retrying.') from exc
    if not isinstance(data, dict) or type(data.get('ok')) is not bool:
        raise RuntimeError('Invalid desktop receipt. Check residency before retrying.')
    if not data['ok']:
        return {'accepted': False, 'message': data.get('message', 'GPU reservation unavailable.')}
    return {'accepted': True}


def _set_coding_model(model, action, context, wait_timeout_seconds):
    if action not in ('load', 'unload'):
        raise ValueError('Choose load or unload')
    if context is not None and (action != 'load' or context not in (65536, 131072)):
        raise ValueError('Choose 64K or 128K only when loading a model')
    if wait_timeout_seconds is not None:
        _validate_wait_timeout(wait_timeout_seconds)
    if action == 'unload':
        # AWAC has one shared unload command for all models.
        current = _residency_progress(timeout=4)
        if current.get('state') != 'unloaded' and (
                current.get('target') != 'large' or bool(current.get('qwen4')) != (model == '35b')):
            raise ValueError('Select the currently active coding model to unload')
        command = 'residency-unload'
    elif model == '35b':
        context = context or 131072
        command = 'residency-load-qwen4-64k' if context == 65536 else 'residency-load-qwen4'
    else:
        command = 'residency-load' + (f'-{context // 1024}k' if context is not None else '')
    receipt = _load_coding_model(command) if action == 'load' else _request('AWAC-Production', command, timeout=12)
    if wait_timeout_seconds is None or receipt.get('accepted') is not True:
        return receipt
    target = 'loaded' if action == 'load' else 'unloaded'
    return {**receipt, 'wait': _wait_for_state(target, context, wait_timeout_seconds, model=model,
                                               accepted_load=action == 'load')}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_start_acceptance() -> dict[str, Any]:
    """Enter the existing bounded native Normal acceptance from verified Maintenance."""
    return _request('AWAC-Production', 'native-storage-acceptance-start', timeout=180)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_finish_acceptance() -> dict[str, Any]:
    """Drain native inference and return a bounded acceptance to committed Maintenance."""
    return _request('AWAC-Production', 'maintenance', timeout=180)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_acceptance_ingress(action: Literal['pause', 'resume']) -> dict[str, Any]:
    """Pause or resume public ingress for an active recovery test on the reviewed controller overlay."""
    if action not in ('pause', 'resume'):
        raise ValueError('Choose pause or resume')
    return _request('AWAC-Production', 'native-storage-acceptance-ingress', timeout=30,
                    fields={'open': action == 'resume'})


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False))
def awac_acceptance_runner_exit(backend: Literal['rtx-4b', 'intel-4b', 'rtx-27b']) -> dict[str, Any]:
    """Inject one controlled AWAC-owned runner exit after public ingress is closed and drained."""
    if backend not in ('rtx-4b', 'intel-4b', 'rtx-27b'):
        raise ValueError('Choose a supported AWAC runner')
    return _request('AWAC-Production', 'native-storage-acceptance-runner-exit', timeout=45,
                    fields={'backend': backend})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _resident_models(opener, *, base_url=OLLAMA_HTTPS, timeout=8):
    with opener.open(base_url + '/api/ps', timeout=timeout) as response:
        rows = json.loads(response.read(65536))['models']
    placements = {row['name']: row for row in rows if row.get('residency_epoch')}
    if len(placements) != len(rows):
        raise RuntimeError('Ollama did not report unique AWAC-managed placements')
    return placements


def _validate_wait_timeout(timeout_seconds: int) -> None:
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 240:
        raise ValueError('Choose a timeout from 1 to 240 seconds')


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def awac_wait_for_state(target: Literal['loaded', 'unloaded'],
                        context: Literal[65536, 131072] | None = None,
                        timeout_seconds: WaitSeconds = 60, model: Literal['27b', '35b'] = '27b') -> dict[str, Any]:
    """Wait for verified 27B or Qwen4 35B residency, a failure, or a timeout of 1 to 240 seconds. This call queues no changes."""
    if target not in ('loaded', 'unloaded') or (context is not None and (target != 'loaded' or context not in (65536, 131072))):
        raise ValueError('Choose loaded or unloaded and optionally a 64K or 128K load context')
    _validate_wait_timeout(timeout_seconds)
    return _wait_for_state(target, context, timeout_seconds, model=model)


def _wait_for_state(target: str, context: int | None, timeout_seconds: int, *,
                    model: str, accepted_load: bool = False) -> dict[str, Any]:
    opener = build_opener(ProxyHandler({}), NoRedirect)
    deadline = time.monotonic() + timeout_seconds
    result: dict[str, Any] = {'outcome': 'timeout', 'target': target, 'requested_context': context,
                              'residency': None, 'model': None}
    observed_load = accepted_load
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            residency = _residency_progress(timeout=min(4, remaining))
            result['residency'] = residency
            result.pop('last_error', None)
            state = residency.get('state')
            if target == 'loaded' and state in ('loading', 'recovering') and residency.get('desired') is True:
                observed_load = True
            if state == 'failed':
                return {**result, 'outcome': 'failed'}
            if target == 'loaded' and observed_load and state == 'unloaded' and not residency.get('pressure_hold'):
                return {**result, 'outcome': 'failed', 'reason': 'observed_load_ended_unloaded'}
            if state == target and (remaining := deadline - time.monotonic()) > 0:
                row = _resident_models(opener, base_url=OLLAMA_LOOPBACK, timeout=min(4, remaining)).get(MODELS[model])
                result['model'] = {key: row.get(key) for key in ('digest', 'device', 'context_length', 'residency_epoch')} if row else None
                if target == 'unloaded' and row is None:
                    return {**result, 'outcome': 'reached'}
                if (target == 'loaded' and row and row.get('digest') == CODING_DIGESTS[model]
                        and row.get('device') == 'CUDA0' and row.get('context_length') == residency.get('context')
                        and row['context_length'] in (65536, 131072) and context in (None, row['context_length'])):
                    return {**result, 'outcome': 'reached'}
        except (OSError, RuntimeError, ValueError, KeyError):
            result['last_error'] = 'AWAC telemetry or resident model metadata was unavailable.'
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    return result


def _probe_https(model: str, context_probe: str | None = None, *, request_27b=False) -> dict[str, Any]:
    status = _status()
    if (status['controller'].get('mode') != 'normal' or not status['controller'].get('ready')
            or not status['storage'].get('gateway', {}).get('admitting')):
        raise RuntimeError('Wait for ready Normal with public ingress open')
    opener = build_opener(ProxyHandler({}), NoRedirect)
    name = MODELS[model]

    def placement():
        row = _resident_models(opener).get(name)
        if row is None:
            raise RuntimeError('The selected AWAC model is not already resident')
        return {'device': row['device'], 'epoch': row['residency_epoch'], 'context_length': row.get('context_length')}

    if request_27b:
        before_models = _resident_models(opener)
        before = before_models.get(MODELS['4b'])
        closed = {'closed': True, 'active': 0}
        gates = status['storage'].get('gates', {})
        residency = status.get('residency') or {}
        if (set(before_models) != {MODELS['4b']} or before['device'] != 'CUDA0'
                or residency.get('state') != 'unloaded' or residency.get('desired') is not False
                or any(gates.get(gate) != closed for gate in ('hevc', 'whisper'))):
            raise RuntimeError('Request-driven 27B verification requires AWAC acceptance with RTX 4B alone')
    else:
        before = placement()
    options = {'num_predict': 16, 'temperature': 0}
    content, expected = 'Reply with exactly READY.', 'READY'
    # The cold 27B probe covers both the residency handoff and the first real prefill.
    timeout = 420 if request_27b else 160
    if context_probe is not None:
        device = before['device']
        correct_device = device == 'CUDA0' if context_probe == 'rtx' else re.fullmatch(r'Vulkan[0-9]+', device)
        context = before['context_length']
        accepted = (32768,) if context_probe == 'rtx' else (16384, 32768)
        if not correct_device or context not in accepted:
            raise RuntimeError('The requested 4B device and a supported context are not resident')
        expected = 'HARBOR-2574' if context_probe == 'rtx' else 'HARBOR-8926'
        # The approved GGUF vocabulary has a single token for the word with its leading space.
        content = f'The unique audit reference is {expected}.\n' + ' alpha' * (context - 1768)
        content += '\nReturn only the audit reference from the first sentence.'
        options.update(seed=42)
        timeout = 90 if context_probe == 'rtx' else 900
    body = json.dumps({'model': name, 'messages': [{'role': 'user', 'content': content}],
                       'stream': False, 'think': False, 'options': options}).encode()
    started = time.monotonic()
    try:
        with opener.open(Request(OLLAMA_HTTPS + '/api/chat', data=body,
                                 headers={'Content-Type': 'application/json'}), timeout=timeout) as response:
            reply = json.loads(response.read(65536))
    except HTTPError as error:
        code = None
        with error:
            try:
                payload = json.loads(error.read(4096))
                code = payload.get('code') if isinstance(payload, dict) else None
            except (ValueError, OSError):
                pass
        detail = f' ({code})' if isinstance(code, str) and re.fullmatch(r'[A-Z_]{1,64}', code) else ''
        raise RuntimeError(f'Ollama HTTPS returned HTTP {error.code}{detail}') from None
    elapsed = round(time.monotonic() - started, 3)
    text = reply.get('message', {}).get('content', '').strip().rstrip('.')
    if reply.get('done') is not True or reply.get('model') != name or text != expected:
        raise RuntimeError('The model reply did not verify')
    if request_27b:
        after_models = _resident_models(opener)
        large, small = after_models.get(name), after_models.get(MODELS['4b'])
        if (set(after_models) != {MODELS['4b'], name} or large['device'] != 'CUDA0'
                or not re.fullmatch(r'Vulkan[0-9]+', small['device'])
                or large['residency_epoch'] != small['residency_epoch']
                or large['residency_epoch'] <= before['residency_epoch']
                or large['expires_at'] != '9999-12-31T23:59:59Z'):
            raise RuntimeError('The request did not verify split residency with an unlimited 27B lease')
        return {'model': name, 'device': large['device'], 'epoch': large['residency_epoch'],
                'context_length': large['context_length'],
                '4b_device': small['device'], '4b_context': small['context_length'],
                'expires_at': large['expires_at'], 'result': text, 'seconds': elapsed}
    if placement() != before:
        raise RuntimeError('Model placement changed during the HTTPS request')
    result = {'model': name, 'device': before['device'], 'epoch': before['epoch'],
              'context_length': before['context_length'], 'result': text, 'seconds': elapsed}
    if context_probe is not None:
        tokens = reply.get('prompt_eval_count')
        if type(tokens) is not int or not context - 2768 <= tokens < context or elapsed >= timeout:
            raise RuntimeError('The 4B probe did not verify near-limit recall within its device deadline')
        result.update(prompt_tokens=tokens, timeout_seconds=timeout)
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_probe_https(model: Literal['4b', '27b', '35b']) -> dict[str, Any]:
    """Check residency, then verify a fixed HTTPS chat and the model's placement after ingress opens."""
    if model not in MODELS:
        raise ValueError('Choose 4b, 27b or 35b')
    return _probe_https(model)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_probe_4b_context(device: Literal['rtx', 'intel']) -> dict[str, Any]:
    """Run one near-limit 4B recall request through HTTPS using the resident context."""
    if device not in ('rtx', 'intel'):
        raise ValueError('Choose rtx or intel')
    return _probe_https('4b', device)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_probe_request_27b() -> dict[str, Any]:
    """Send a fixed 27B request during AWAC acceptance and verify the resulting split placement."""
    return _probe_https('27b', request_27b=True)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_probe_4b_compatibility(device: Literal['rtx', 'intel'] = 'rtx') -> dict[str, Any]:
    """Verify fixed 4B discovery, stream, image, and tool requests on its committed device."""
    if device not in ('rtx', 'intel'):
        raise ValueError('Choose rtx or intel')
    status = _status()
    gates = status['storage']['gates']
    closed = {'closed': True, 'active': 0}
    if (status['controller'] != {'mode': 'normal', 'target': None, 'ready': True, 'fault': False}
            or not status['storage']['gateway']['admitting']
            or any(gates.get(name) != closed for name in ('hevc', 'whisper'))):
        raise RuntimeError('Compatibility checks require bounded Normal acceptance')
    opener = build_opener(ProxyHandler({}), NoRedirect)
    name = MODELS['4b']
    before = _resident_models(opener)
    if device == 'rtx':
        if set(before) != {name} or before[name]['device'] != 'CUDA0':
            raise RuntimeError('RTX compatibility checks require RTX 4B alone')
    else:
        coding = MODELS['35b' if status['residency'].get('qwen4') else '27b']
        large = before.get(coding)
        if (set(before) != {name, coding} or not re.fullmatch(r'Vulkan[0-9]+', before[name]['device'])
                or large['device'] != 'CUDA0' or large['residency_epoch'] != before[name]['residency_epoch']
                or large['expires_at'] != '9999-12-31T23:59:59Z'):
            raise RuntimeError('Intel compatibility checks require Intel 4B and an unlimited RTX 27B or 35B lease')
    epoch = before[name]['residency_epoch']
    timeout = 45 if device == 'rtx' else 180

    def response(path, payload=None):
        if payload is None:
            return opener.open(OLLAMA_HTTPS + path, timeout=12)
        return opener.open(Request(OLLAMA_HTTPS + path, data=json.dumps(payload).encode(),
                                   headers={'Content-Type': 'application/json'}), timeout=timeout)

    def reply(path, payload=None):
        with response(path, payload) as stream:
            return json.loads(stream.read(131072))

    expected = set(MODELS.values())
    checks = {'catalog_ollama': expected <= {row['name'] for row in reply('/api/tags')['models']},
              'catalog_openai': expected <= {row['id'] for row in reply('/v1/models')['data']}}
    base = {'model': name, 'think': False, 'options': {'temperature': 0, 'num_predict': 96}}
    message = {'role': 'user', 'content': 'Reply with exactly READY.'}
    fragments = []
    complete = False
    with response('/api/chat', dict(base, messages=[message], stream=True)) as stream:
        for _ in range(256):
            line = stream.readline(8193)
            if not line or len(line) > 8192:
                break
            frame = json.loads(line)
            if frame.get('model') != name or frame.get('error'):
                break
            fragments.append(frame.get('message', {}).get('content') or '')
            if frame['done'] is True:
                complete = True
                break
    checks['stream'] = complete and ''.join(fragments).strip().rstrip('.') == 'READY'

    image = (Path(__file__).resolve().parent.parent / 'acceptance-red.png').read_bytes()
    if hashlib.sha256(image).hexdigest() != 'f5f3d6c2e3c7e5436effc7a08ecaa2f345014901ee015e91c6dfa0ed7966eae6':
        raise RuntimeError('Approved compatibility image changed')
    pictured = reply('/api/generate', dict(base, prompt='Reply with just the dominant color in this image.',
                                           images=[base64.b64encode(image).decode()], stream=False))
    checks['image_generate'] = (pictured.get('done') is True and pictured.get('model') == name
                                and pictured.get('response', '').strip().rstrip('.').casefold() == 'red')

    tool = {'type': 'function', 'function': {'name': 'lookup_temperature', 'description': 'Return a city temperature.',
                                             'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}},
                                                            'required': ['city']}}}
    messages = [{'role': 'user', 'content': 'Call lookup_temperature to get the temperature for Amman in Celsius.'}]
    called = reply('/api/chat', dict(base, messages=messages, tools=[tool], stream=False))
    calls = called.get('message', {}).get('tool_calls') or []
    checks['tool_call'] = (called.get('done') is True and called.get('model') == name and len(calls) == 1
                           and calls[0]['function'] == {'name': 'lookup_temperature', 'arguments': {'city': 'Amman'}})
    checks['tool_result'] = False
    if checks['tool_call']:
        messages += [{'role': 'assistant', 'content': '', 'tool_calls': calls},
                     {'role': 'tool', 'tool_name': 'lookup_temperature', 'content': '{"temperature_c":23}'},
                     {'role': 'user', 'content': 'Answer from the tool result. Reply with only the number.'}]
        resolved = reply('/api/chat', dict(base, messages=messages, tools=[tool], stream=False))
        checks['tool_result'] = (resolved.get('done') is True and resolved.get('model') == name
                                 and resolved.get('message', {}).get('content', '').strip().rstrip('.') == '23')
    after = _resident_models(opener)
    checks['stable_placement'] = set(after) == set(before) and all(
        after[model]['device'] == row['device'] and after[model]['residency_epoch'] == epoch
        for model, row in before.items())
    return {'model': name, 'device': before[name]['device'], 'epoch': epoch, 'checks': checks,
            'passed': all(checks.values())}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def awac_benchmark_start(case: str) -> dict[str, Any]:
    """Queue one named 27B screening case when the installed controller supports screening."""
    if not re.fullmatch(r'[a-z0-9_][a-z0-9_-]{0,31}', case):
        raise ValueError('Use a named 27B screening case')
    return _request('AWAC-Production', 'native-benchmark-start', timeout=45, fields={'case': case})


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def awac_benchmark_status() -> dict[str, Any]:
    """Read the case currently owned by this AWAC benchmark operator."""
    return _request('AWAC-Production', 'native-benchmark-status')


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def awac_check_opencode_context(model: Literal['27b', '35b'] = '27b') -> dict[str, Any]:
    """Compare the live AWAC, Ollama and OpenCode 27B or 35B limits using the existing local service."""
    result: dict[str, Any] = {'outcome': 'unavailable', 'awac': None, 'ollama': None, 'opencode': None}
    opener = build_opener(ProxyHandler({}), NoRedirect)
    try:
        residency = _residency_progress(timeout=4)
        result['awac'] = {'state': residency.get('state'), 'context': residency.get('context')}
        row = _resident_models(opener, base_url=OLLAMA_LOOPBACK, timeout=4).get(MODELS[model])
        if row:
            result['ollama'] = {key: row.get(key) for key in ('context_length', 'digest', 'device', 'residency_epoch')}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return {**result, 'reason': 'awac_or_ollama_metadata_unavailable'}

    try:
        service = Path(os.environ['LOCALAPPDATA']) / 'OpenCode-Local27B' / 'state' / 'opencode' / 'service.json'
        entry = json.loads(service.read_text(encoding='utf-8-sig'))
        loopback = re.fullmatch(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})/?', entry['url'])
        password = entry['password']
        if not loopback or int(loopback[1]) > 65535 or not isinstance(password, str) or not password:
            return {**result, 'reason': 'invalid_opencode_service_registration'}
        credential = base64.b64encode(('opencode:' + password).encode()).decode('ascii')
        request = Request(f'http://127.0.0.1:{loopback[1]}/api/model',
                          headers={'Authorization': 'Basic ' + credential})
        expected = residency.get('context')
        for attempt in range(7):
            with opener.open(request, timeout=4) as response:
                catalog = json.loads(response.read(1048576))['data']
            matches = [item['limit'] for item in catalog if item.get('providerID') == 'ollama'
                       and item.get('id') == MODELS[model]]
            if len(matches) == 1 and (expected not in (65536, 131072)
                    or all(matches[0].get(key) == expected for key in ('context', 'input'))):
                break
            if attempt < 6:
                time.sleep(0.5)
        if len(matches) != 1:
            return {**result, 'reason': 'opencode_model_not_found'}
        result['opencode'] = {key: matches[0].get(key) for key in ('context', 'input')}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {**result, 'reason': 'opencode_catalog_unavailable'}

    if residency.get('state') != 'loaded' or not row:
        return {**result, 'reason': f'{model}_not_resident'}
    if row.get('digest') != CODING_DIGESTS[model] or row.get('device') != 'CUDA0':
        return {**result, 'outcome': 'mismatch', 'reason': 'unexpected_resident_identity'}
    limits = (row.get('context_length'), result['opencode']['context'], result['opencode']['input'])
    if expected not in (65536, 131072) or any(limit != expected for limit in limits):
        return {**result, 'outcome': 'mismatch', 'reason': 'context_limits_differ'}
    return {**result, 'outcome': 'matched'}
