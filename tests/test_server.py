"""Live read-only checks and approval boundary regression tests."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
import server as entry
import catalog as server


class LabTests(unittest.IsolatedAsyncioTestCase):
    def test_desktop_reads_limit_fields_and_preserve_component_ids(self):
        uid = "monitor:199"
        ref = server.hlv.reference(uid)
        data = {
            "views": [{"name": "Media", "uid": uid, "note": "private", "query": "offline"}],
            "notes": {"notes": {uid: {"sealed": "private", "version": "private"}}},
            "alerts": {"effective": True, "sources": {"Kuma": {
                "nodes": {uid: {"state": "down", "url": "private"}}, "latency": {uid: {"status": "slow"}}}},
                "incidents": [{"uid": uid, "id": 1}, {"uid": uid, "id": 2, "ended": 5},
                              {"uid": uid, "id": 3, "acknowledged": True}]},
            "verification/progress": {"stage": "Checking Kuma", "completed": 1, "total": 4}
        }
        with patch.object(server.hlv, "api", side_effect=data.__getitem__):
            alerts = server.homelab_alerts(unacknowledged_only=True)
            self.assertEqual(alerts["total"], 1)
            self.assertEqual(alerts["rows"][0]["kumaId"], 199)
            self.assertEqual(alerts["rows"][0]["latency"], "slow")
            self.assertEqual(server.homelab_alerts(include_closed=True)["total"], 3)
            views = server.homelab_saved_views("media")
            notes = server.homelab_note_index(ref)
            for result in (alerts, views, notes):
                self.assertEqual(result["rows"][0]["componentId"], ref)
                self.assertNotIn("private", json.dumps(result))
                self.assertNotIn(uid, json.dumps(result))
            self.assertEqual(server.homelab_note_index("other")["total"], 0)
            self.assertEqual(server.homelab_verification_progress()["completed"], 1)
            data["alerts"] = {"effective": None}
            self.assertFalse(server.homelab_alerts()["available"])
            data["verification/progress"] = {}
            self.assertEqual(server.homelab_verification_progress(), {"running": False})

    def test_fleet_uses_current_hlv_actions_and_dependency_reasons(self):
        base = dict(name='database', state='running', id='example', freshness='Current')
        blocker = dict(service='app', reason='Stop app first.', componentId='peer')
        rows = [dict(base, powerBlocker=blocker),
                dict(base, powerActions=[], stack='app'),
                dict(base, powerActions=['stop'], restartTarget='db', powerBlocker=blocker),
                dict(base, powerActions=['restart'], freshness='Stale', restartTarget='db'),
                base]
        with patch.object(server, 'containers', return_value=rows):
            blocked, empty, partial, stale, standalone = server.fleet()
        self.assertEqual(blocked['route'], 'managed')
        self.assertEqual(blocked['reason'], blocker['reason'])
        self.assertEqual(empty['actions'], [])
        self.assertEqual(partial['actions'], ['stop'])
        self.assertEqual(partial['reason'], blocker['reason'])
        self.assertEqual(partial['settings'], 'db')
        self.assertFalse(stale['actions'])
        self.assertNotIn('settings', stale)
        self.assertEqual(standalone['route'], 'standalone')
        self.assertFalse(server.standalone(rows[0]))

    def test_proxy_uses_current_local_container(self):
        with patch.object(server, 'containers', return_value=[{'name': 'local-nginx-proxy-manager'}]):
            self.assertEqual(server.native_coverage(), {'service_change/npm': ['local-nginx-proxy-manager']})

    def test_kuma_group_status(self):
        nodes = {uid: dict(kind=uid.split(":")[0], name="Media", state="up", url="private")
                 for uid in ("group:1", "group:2", "monitor:3", "monitor:4", "monitor:5")}
        nodes["monitor:4"].update(state="down", failureReason="Timeout")
        edges = [dict(a=a, b=b, relation="grouped under") for a, b in (
            ("group:2", "group:1"), ("group:1", "group:2"), ("monitor:3", "group:2"),
            ("monitor:4", "group:2"), ("monitor:4", "group:1"))]
        source = dict(nodes=nodes, edges=edges, observed=time.time())
        incidents = [dict(uid="monitor:3", source="Kuma", opened=start, ended=start+1, notes="private")
                     for start in (10, 2)]
        with patch.object(server.hlv, "api", return_value=dict(sources={"Kuma": source}, incidents=incidents)):
            result = server.homelab_kuma_status(1)
            self.assertEqual(result["freshness"], "Current")
            self.assertEqual([row["id"] for row in result["rows"]], [4, 3])
            self.assertEqual(result["rows"][0]["failureReason"], "Timeout")
            self.assertEqual(result["rows"][1]["lastIncident"], dict(opened=10, ended=11))
            self.assertNotIn("private", json.dumps(result))
            self.assertEqual(server.homelab_kuma_status(3)["rows"], result["rows"][1:])
            source["pending"] = True
            self.assertEqual(server.homelab_kuma_status(1)["freshness"], "Stale")
            self.assertFalse(server.homelab_kuma_status(6)["found"])

    def test_supervision_snapshot(self):
        now = server.datetime.now(server.timezone.utc).isoformat()
        data = {"at": now, "large": None, "gaming": False, "checks": {"Host/HLV Coordinator": {"Up": True}}}
        with patch.object(Path, "read_text") as read:
            read.return_value = json.dumps(data)
            self.assertTrue(server.supervision()["healthy"])
            read.return_value = json.dumps(dict(data, at="2020-01-01T00:00:00Z"))
            snapshot = server.supervision(True)
            self.assertTrue(snapshot["stale"])
            self.assertFalse(snapshot["healthy"])
            for invalid in ("{", json.dumps(dict(data, checks={})),
                            json.dumps(dict(data, checks={"Host/HLV Coordinator": {"Up": "false"}}))):
                read.return_value = invalid
                self.assertFalse(server.supervision()["available"])
            read.side_effect = PermissionError
            self.assertFalse(server.supervision()["healthy"])

    def test_supervision_ai_pause(self):
        now = server.datetime.now(server.timezone.utc).isoformat()
        policy = dict(recommendation="hold", reason="confirming_pressure", maintenance=False, availableMiB=2300)
        data = dict(at=now, large=True, gaming=False, checks={"Host/HLV Coordinator": {"Up": True}},
                    aiPause=dict(policy, unrelated="private"))
        with patch.object(Path, "read_text") as read:
            read.return_value = json.dumps(data)
            self.assertEqual(server.supervision(True)["ai_pause"], policy)
            for invalid in (dict(data, at="2020-01-01T00:00:00Z"), dict(data, aiPause=None),
                            dict(data, aiPause=dict(policy, reason="private")),
                            dict(data, aiPause=dict(policy, availableMiB=-1))):
                read.return_value = json.dumps(invalid)
                self.assertNotIn("ai_pause", server.supervision())

    def test_supervision_new_inventory(self):
        now = server.datetime.now(server.timezone.utc).isoformat()
        known = ["Host/HLV Coordinator", "Host/New inventory"]
        checks = {name: {"Up": True} for name in [*known, "Task/new"]}
        data = dict(at=now, large=False, gaming=False, checks=checks)
        with patch.object(Path, "read_text", side_effect=[json.dumps(data), json.dumps(known)]):
            result = server.supervision(True)
            self.assertEqual(result["new_inventory"], ["Task/new"])
            self.assertEqual(result["checks"], {})
        for invalid in (PermissionError(), "{}", "[]", "{"):
            with patch.object(Path, "read_text", side_effect=[json.dumps(data), invalid]):
                result = server.supervision(True)
                self.assertTrue(result["healthy"])
                self.assertIsNone(result["new_inventory"])
        data["at"] = "2020-01-01T00:00:00Z"
        with patch.object(Path, "read_text", side_effect=[json.dumps(data)]):
            self.assertIsNone(server.supervision()["new_inventory"])

    def test_only_fresh_verified_holds_explain_fleet_state(self):
        data = {"at": server.datetime.now(server.timezone.utc).isoformat(), "large": True, "gaming": False,
                "checks": {"Host/HLV Coordinator": {"Up": True},
                           "Docker/worker": {"Up": True, "Detail": "AWAC hold: Exited (0)"},
                           "Docker/reader": {"Up": True, "Detail": "HLV hold: Paused"},
                           "Task/encoder": {"Up": True, "Detail": "HLV workload hold: gaming"},
                           "Docker/failed": {"Up": False, "Detail": "AWAC hold: failed"},
                           "Docker/idle": {"Up": True, "Detail": "On demand: created"}}}
        rows = [dict(name="worker", state="exited", id="one", freshness="Current", powerActions=[]),
                dict(name="reader", state="paused", id="two", freshness="Stale")]
        with patch.object(Path, "read_text", return_value=json.dumps(data)) as read, \
                patch.object(server, "containers", return_value=rows):
            snapshot = server.supervision(True)
            self.assertEqual(set(snapshot["checks"]), {"Docker/failed"})
            self.assertEqual(set(snapshot["holds"]), {"Docker/worker", "Docker/reader", "Task/encoder"})
            worker, reader = server.fleet()
            self.assertEqual(worker["hold"], "AWAC hold: Exited (0)")
            self.assertEqual(worker["state"], "exited")
            self.assertEqual(worker["actions"], [])
            self.assertNotIn("hold", reader)
            rows[0]["state"] = "running"
            rows[1]["freshness"] = "Current"
            worker, reader = server.fleet()
            self.assertNotIn("hold", worker)
            self.assertEqual(reader["hold"], "HLV hold: Paused")
            rows[0]["state"] = "exited"
            read.return_value = json.dumps(dict(data, at="2020-01-01T00:00:00Z"))
            self.assertEqual(server.supervision()["holds"], {})
            self.assertNotIn("hold", server.fleet()[0])
            read.side_effect = PermissionError
            self.assertNotIn("hold", server.fleet()[0])

    def test_pause_opt_ins(self):
        checks = {"Host/Docker inventory": {"Up": True}, "Docker/reader": {"Up": True}}
        snapshot = {"available": True, "stale": False, "checks": checks}
        with TemporaryDirectory() as tmp, patch.dict(server.os.environ, LOCALAPPDATA=tmp), \
                patch.object(server, "supervision", return_value=snapshot):
            root = Path(tmp) / "HomeLab" / "Coordinator"
            root.mkdir(parents=True)
            (root / "pause-candidates.txt").write_text("reader\nremoved\n")
            self.assertEqual(server.ai_pause_settings(), {"eligible": ["reader"], "selected": []})
            snapshot["ai_pause"] = dict(recommendation="hold", reason="confirming_pressure",
                                        maintenance=False, availableMiB=2300)
            self.assertEqual(server.ai_pause_settings()["policy"], snapshot["ai_pause"])
            self.assertEqual(server.set_ai_pause("reader", True)["selected"], ["reader"])
            with self.assertRaises(ToolError):
                server.set_ai_pause("removed", True)
            self.assertEqual(server.set_ai_pause("reader", False)["selected"], [])
            (root / "pause-on-ai.txt").write_text("other\n")
            with (root / "pause-on-ai.lock").open("xb"):
                with self.assertRaises(ToolError):
                    server.set_ai_pause("reader", True)
                self.assertEqual((root / "pause-on-ai.txt").read_text(), "other\n")
            (root / "pause-on-ai.lock").unlink()
            self.assertEqual(server.set_ai_pause("reader", True)["selected"], ["other", "reader"])
            snapshot["stale"] = True
            self.assertEqual(server.set_ai_pause("reader", False)["selected"], ["other"])
            with self.assertRaises(ToolError):
                server.set_ai_pause("reader", True)
            self.assertFalse((root / "pause-on-ai.lock").exists())

    def test_approval_policy(self):
        from catalog import low_risk
        for name in ("homelab_maintenance", "homelab_verify"):
            self.assertTrue(low_risk(name, {}))
            self.assertTrue(low_risk(name, {"run": False}))
            for value in (True, 1, "true"):
                self.assertFalse(low_risk(name, {"run": value}))
        self.assertTrue(low_risk("homelab_local_review", {}))
        self.assertFalse(low_risk("homelab_local_review", {"model_id": "saved"}))
        for name in ("homelab_stack_backup", "homelab_pocketrisu_backup"):
            self.assertTrue(low_risk(name, {"action": "preview"}))
            self.assertFalse(low_risk(name, {}))
            self.assertFalse(low_risk(name, {"action": "check"}))
        self.assertFalse(low_risk("unknown_change", {}))

    async def test_approval(self):
        with patch.object(server.hlv, 'desktop_confirm', return_value=False) as confirm:
            for operation, tool in server.operations.items():
                if server.mode(tool) == 'change':
                    with self.assertRaisesRegex(ToolError, 'wrong route'):
                        await server.invoke(operation, {}, None, 'read')
            confirm.assert_not_called()
            with self.assertRaisesRegex(ToolError, 'declined'):
                await server.invoke('awac_set_27b', {'action': 'load'}, None, 'change')
            confirm.assert_called_once()
        with self.assertRaisesRegex(ToolError, 'Unknown parameter'):
            await server.invoke('homelab_apply', {'confirm': True}, None, 'change')

    async def test_view_changes_require_approval_and_current_identity(self):
        uid = "monitor:example"
        ref = server.hlv.reference(uid)
        args = dict(name="Media", kind="monitor", provider="Kuma", health="down", component_id=ref)
        rows = {uid: dict(id=ref, kind="monitor", freshness="Current", state="down")}
        with patch.object(server.hlv, "desktop_confirm", return_value=False) as confirm, \
                patch.object(server.hlv, "inventory", return_value=rows), \
                patch.object(server.hlv, "api", return_value={"sources": {"Kuma": {}}}) as api:
            with self.assertRaisesRegex(ToolError, "declined"):
                await server.invoke("homelab_remove_view", {"name": "Media"}, None, "change")
            confirm.assert_called_once()
            confirm.reset_mock()
            api.assert_not_called()
            confirm.return_value = True
            for key in ("component_id", "health", "provider", "kind"):
                with self.assertRaisesRegex(ToolError, "Unknown"):
                    await server.invoke("homelab_save_view", dict(args, **{key: "invalid"}), None, "change")
            self.assertTrue(all(call.args == ("topology",) for call in api.call_args_list))
            await server.invoke("homelab_save_view", args, None, "change")
            confirm.assert_not_called()
            api.assert_called_with("views", dict(name="Media", query="", kind="monitor", health="down",
                                                  provider="Kuma", uid=uid, note=""))
            await server.invoke("homelab_remove_view", {"name": "Media"}, None, "change")
            api.assert_called_with("views", {"name": "Media", "remove": True})

    async def test_model_preview_uses_signed_hlv_approval(self):
        before = dict(context=131072, output=4096, reserve=15, critical=2048)
        after = dict(before, reserve=20)
        request = dict(action="rp-policy-set", before=before, after=after)
        plan = dict(request, scope="awac", target="awac/residency", version=1, expires=int(time.time()) + 60)
        approval = dict(plan=plan, fingerprint="preview")
        with patch.object(server.hlv, "api", return_value=approval) as api, \
                patch.object(server.hlv, "desktop_confirm", return_value=False) as confirm, \
                patch.object(server.hlv, "pending", {}):
            with self.assertRaises(ToolError):
                server.homelab_preview_model("rp-policy-set")
            with self.assertRaises(ToolError):
                server.homelab_preview_model("residency-unload", after=after)
            api.assert_not_called()
            preview = server.homelab_preview_model(**request)
            self.assertEqual(preview["after"], after)
            self.assertEqual(preview["before"], before)
            result = await server.hlv.homelab_apply(preview["fingerprint"], None)
            self.assertFalse(result["applied"])
            confirm.assert_called_once()
            api.assert_called_once_with("awac/preview", request)
            with self.assertRaisesRegex(ToolError, "consumed"):
                await server.hlv.homelab_apply(preview["fingerprint"], None)
            confirm.return_value = True
            server.homelab_preview_model(**request)
            api.return_value = {"id": 1, "outcome": "Accepted"}
            self.assertEqual((await server.hlv.homelab_apply("preview", None))["outcome"], "Accepted")
            api.assert_called_with("awac/apply", approval)

    async def test_shared_preview_is_private_to_one_connection(self):
        from shared import Pending

        pending = Pending()
        with patch.object(server.hlv, "pending", pending), \
                patch.object(server.hlv, "desktop_confirm") as confirm, \
                patch.object(server.hlv, "api") as api:
            pending.current.set({})
            pending["same"] = ("awac", {}, {"name": "first"})
            other = pending.current.set({})
            with self.assertRaisesRegex(ToolError, "consumed"):
                await server.hlv.homelab_apply("same", None)
            confirm.assert_not_called()
            api.assert_not_called()
            pending["same"] = ("awac", {}, {"name": "second"})
            pending.current.reset(other)
            self.assertEqual(pending.pop("same")[2]["name"], "first")

    async def test_changed_release_cancels_open_confirmation(self):
        args = dict(service='npm', resource='nginx/proxy-hosts', item='5', method='POST', action='disable')
        loaded = server.hlv

        def switch_release(*_):
            server.hlv = Mock()
            return True

        with patch.object(server, 'hlv', loaded), \
                patch.object(loaded, 'desktop_confirm', side_effect=switch_release), \
                patch.object(server.services, 'request', return_value={'status': 200}) as send:
            with self.assertRaisesRegex(ToolError, 'changed'):
                await server.invoke('service_change', args, None, 'change')
            send.assert_not_called()

    async def test_confirmed_dispatch(self):
        args = dict(service='npm', resource='nginx/proxy-hosts', item='5', method='POST', action='disable')
        with patch.object(server.hlv, 'desktop_confirm', return_value=True) as confirm, \
                patch.object(server.services, 'request', return_value={'status': 200}) as send:
            await server.invoke('service_change', args, None, 'change')
            confirm.assert_called_once_with('LabMCP · Allow service_change?', args)
            send.assert_called_once_with('npm', 'POST', 'nginx/proxy-hosts/5/disable', None, None)

    async def test_coding_model_commands(self):
        with patch.object(server.hlv, 'desktop_confirm', return_value=True), \
                patch.object(server.awac, 'client', side_effect=AssertionError('Unexpected live AWAC request')) as pipe, \
                patch.object(server.awac.subprocess, 'run', side_effect=AssertionError('Unexpected live bridge')), \
                patch.object(server.awac, '_request', return_value={'accepted': True}) as direct, \
                patch.object(server.awac, '_load_coding_model', return_value={'accepted': True}) as send:
            for model, context, command in (
                    ('35b', None, 'residency-load-qwen4'),
                    ('35b', 131072, 'residency-load-qwen4'),
                    ('35b', 65536, 'residency-load-qwen4-64k'),
                    ('27b', 131072, 'residency-load-128k')):
                args = {'action': 'load', 'context': context}
                await server.invoke('awac_set_' + model, args, None, 'change')
                send.assert_called_once_with(command)
                send.reset_mock()
            active = {'state': 'loaded', 'target': 'large', 'qwen4': True}
            with patch.object(server.awac, '_residency_progress', return_value=active):
                with self.assertRaises(ValueError):
                    server.awac.awac_set_27b('unload')
                send.assert_not_called()
                direct.assert_not_called()
                server.awac.awac_set_35b('unload')
                direct.assert_called_once_with('AWAC-Production', 'residency-unload', timeout=12)
                pipe.assert_not_called()

    def test_coding_load_requires_confirmed_gpu_reservation(self):
        awac = server.awac
        with patch.object(awac, '_request') as direct, patch.object(awac, '_wait_for_state') as wait, \
                patch.object(awac.subprocess, 'run') as launch:
            launch.return_value.stdout = b'{"ok":false,"message":"WhisperSubs busy"}'
            self.assertEqual(awac.awac_set_35b('load', 131072, 1),
                             {'accepted': False, 'message': 'WhisperSubs busy'})
            self.assertEqual(launch.call_args.args[0][-2:], ['command', 'residency-load-qwen4'])
            self.assertGreater(launch.call_args.kwargs['timeout'], 88)
            self.assertTrue(launch.call_args.kwargs['creationflags'])
            launch.return_value.stdout = b'{"ok":true}'
            self.assertEqual(awac.awac_set_27b('load'), {'accepted': True})
            launch.return_value.stdout = b'{"ok":"true"}'
            with self.assertRaises(RuntimeError):
                awac.awac_set_27b('load')
            launch.side_effect = awac.subprocess.TimeoutExpired('bridge', 105)
            with self.assertRaises(RuntimeError):
                awac.awac_set_35b('load')
            self.assertEqual(launch.call_count, 4)
            wait.assert_not_called()
            direct.assert_not_called()

    def test_status_keeps_progress_when_command_pipe_is_busy(self):
        awac = server.awac
        progress = {'state': 'loading', 'target': 'large'}
        with patch.object(awac, '_request', side_effect=[RuntimeError('Busy'), {'Native residency': progress}]) as request:
            result = awac.awac_status()
            self.assertTrue(result['partial'])
            self.assertIsNone(result['controller'])
            self.assertIsNone(result['storage'])
            self.assertEqual(result['residency'], progress)
            request.assert_called_with('AWAC-Telemetry', 'telemetry', timeout=4)

    def test_35b_wait_checks_identity(self):
        awac = server.awac
        active = {'state': 'loaded', 'context': 131072, 'qwen4': True}
        row = {'device': 'CUDA0', 'context_length': 131072, 'digest': awac.CODING_DIGESTS['35b']}
        with patch.object(awac, '_residency_progress', return_value=active), \
                patch.object(awac, '_resident_models', return_value={awac.MODELS['35b']: row}):
            self.assertEqual(awac.awac_wait_for_state('loaded', 131072, 1, '35b')['outcome'], 'reached')
            row['digest'] = awac.CODING_DIGESTS['27b']
            self.assertEqual(awac.awac_wait_for_state('loaded', 131072, 1, '35b')['outcome'], 'timeout')

    def test_api_boundary(self):
        for resource in ('../tokens', '//other', 'nginx/proxy-hosts/../users'):
            with self.assertRaises(ToolError):
                server.services.resource_path('npm', resource, '')
        self.assertEqual(server.services.project({'name': 'ok', 'password': 'private', 'token': 'private'}), {'name': 'ok'})

    def test_service_authentication(self):
        accounts = server.services.accounts
        self.assertIn('Token="example"', accounts.headers('jellyfin', 'example')['Authorization'])
        self.assertEqual(accounts.headers('qbittorrent', 'qbt_example')['Authorization'], 'Bearer qbt_example')
        for endpoint in ('torrents/stop', 'app/setPreferences', 'transfer/toggleSpeedLimitsMode'):
            with self.assertRaisesRegex(ToolError, 'service_change'):
                server.services.service_read('qbittorrent', endpoint)
        with patch.object(server.services, 'seerr_request', return_value={'status': 200}) as local:
            server.services.service_read('seerr', 'request', '7')
            local.assert_called_once_with('GET', 'request/7', None, None)

    def test_login_retries_reads_only(self):
        a = server.services.accounts
        client = Mock()
        with patch.object(a, 'access', return_value='old'), patch.object(a, 'reconnect', return_value='new') as login:
            client.request.side_effect = [Mock(status_code=401), Mock(status_code=200)]
            result = a.authenticated_request('dashboarr', client, 'GET', 'overview', None, None)
            self.assertEqual(result.status_code, 200)
            login.assert_called_once_with('dashboarr', 'old')
            self.assertEqual(client.request.call_args.kwargs['headers']['Cookie'], 'new')
            client.reset_mock()
            login.reset_mock()
            client.get.return_value.status_code = 200
            client.request.side_effect = [Mock(status_code=401)]
            result = a.authenticated_request('dashboarr', client, 'PUT', 'backups/web', None, {})
            self.assertEqual(result.status_code, 401)
            client.request.assert_called_once()
            login.assert_not_called()

    def test_binding_change_blocks_password(self):
        a = server.services.accounts
        with patch.object(a, 'stored', side_effect=[{}, {'image': 'previous'}]), \
                patch.object(a, 'binding', return_value='new'), patch('auth.signin.login') as login:
            with self.assertRaisesRegex(ValueError, 'authorization'):
                a.reconnect('wud', None)
            login.assert_not_called()

    def test_whisper_probe_status(self):
        for name in ('local-whispersubs-gpu-worker', 'local-whispersubs-chunk-proxy'):
            with patch.object(server.native, 'component_probe') as probe:
                for state, expected in [('idle', 'probe verified'), ('error', 'probe failed')]:
                    probe.return_value = {'status': state}
                    self.assertEqual(server.services.check_services(name)[name], expected)

    def test_native_limits(self):
        with patch.object(server.native, 'execute') as execute:
            with self.assertRaises(ToolError):
                server.native.database_status('other')
            with self.assertRaises(ToolError):
                server.native.database_maintenance('databases-redis-1', 'checkpoint')
            with self.assertRaises(ToolError):
                server.native.ollama_model('ollama', 'pull', '--options')
            execute.assert_not_called()
        with self.assertRaises(ToolError):
            server.services.service_read('pocketrisu', 'backup/server/save')

    def test_draft_syntax_returns_only_validation(self):
        with patch.object(server.hlv, "api", side_effect=[{"values": {"key": "private"}},
                                                        {"line": 3, "error": "Duplicate input name."}]) as api:
            self.assertEqual(server.homelab_draft_syntax("settings", "key: example"), {"valid": True})
            api.assert_called_once_with("deploy/syntax", {"kind": "settings", "text": "key: example"})
            self.assertEqual(server.homelab_draft_syntax("inputs", "A=1\nB=2\nA=3"),
                             {"valid": False, "line": 3, "error": "Duplicate input name."})

    def test_runner_override_binds_values_to_reviewed_source(self):
        target = "ollama/ollama"
        editor = dict(source="current", mapped={"threads": "1", "hidden": "Masked"},
                      overrideChoices={"threads": ["1", "2"]})
        def api(route, body=None):
            if route == "registry":
                return {"editors": {target: editor}}
            self.assertEqual(route, "compose/runner-override")
            self.assertEqual(body, {"target": target, "source": "current", "values": {"threads": "2"}})
            return {"override": "draft", "unrelated": True}
        with patch.object(server.hlv, "api", side_effect=api):
            choices = server.homelab_runner_override(target)
            self.assertEqual(choices["mapped"], {"threads": "1"})
            for change in ({}, {"threads": "1"}, {"threads": "3"}, {"hidden": "2"}):
                with self.assertRaises(ToolError):
                    server.homelab_runner_override(target, choices["source"], change)
            values = {"threads": "2"}
            self.assertEqual(server.homelab_runner_override(target, choices["source"], values), {"override": "draft"})
            editor["source"] = "replaced"
            with self.assertRaises(ToolError):
                server.homelab_runner_override(target, choices["source"], values)
            editor.clear()
            with self.assertRaises(ToolError):
                server.homelab_runner_override(target)

    async def test_collector_stop_is_an_approved_change_only(self):
        with patch.object(server.hlv, "desktop_confirm", return_value=False) as approve, \
                patch.object(server.hlv, "api", return_value={"stopping": True}) as api:
            with self.assertRaisesRegex(ToolError, "declined"):
                await server.invoke("homelab_stop_collector", {}, None, "change")
            api.assert_not_called()
            approve.return_value = True
            self.assertEqual(await server.invoke("homelab_stop_collector", {}, None, "change"), {"stopping": True})
            api.assert_called_once_with("stop", {"stop": "HomelabVisualizer"})

    async def test_notes_require_approval_and_current_version(self):
        uid = "monitor:example"
        ref = server.hlv.reference(uid)
        rows = {uid: dict(id=ref, name="Test monitor")}
        args = dict(component_id=ref, action="create", text="Example", zone="Lab")
        stored = {}
        def api(route, body=None):
            if route == "topology":
                return {}
            self.assertEqual(route, "notes")
            if body is None:
                return {"notes": stored}
            self.assertEqual(body["uid"], uid)
            self.assertEqual(body["version"], stored.get(uid, {}).get("version", ""))
            if not body["sealed"]:
                del stored[uid]
                return {"version": ""}
            version = "second" if stored else "first"
            stored[uid] = dict(version=version, sealed=body["sealed"])
            return {"version": version}
        with patch.object(server.hlv, "desktop_confirm", return_value=False) as approve, \
                patch.object(server.hlv, "inventory", return_value=rows), \
                patch.object(server.hlv, "api", side_effect=api) as request:
            saved = await server.invoke("homelab_write_note", args, None, "change")
            approve.assert_not_called()
            with self.assertRaisesRegex(ToolError, "declined"):
                await server.invoke("homelab_write_note", dict(args, action="replace", revision=saved["revision"]), None, "change")
            approve.assert_called_once()
            indexed = server.homelab_note_index(ref)["rows"][0]
            self.assertEqual(saved, indexed)
            self.assertEqual(set(saved), {"componentId", "revision"})
            self.assertNotIn("Example", stored[uid]["sealed"])
            for change in (args, dict(args, action="replace"), dict(args, zone="x"*49)):
                with self.assertRaises(ToolError):
                    server.homelab_write_note(**change)
            updated = server.homelab_write_note(ref, "replace", saved["revision"], purpose="Test")
            with self.assertRaises(ToolError):
                server.homelab_write_note(ref, "remove", saved["revision"])
            self.assertEqual(server.homelab_write_note(ref, "remove", updated["revision"])["revision"], "")
            self.assertEqual(stored, {})

    async def test_shared_release_change_revalidates_and_retires_previews(self):
        import shared

        loaded = server.hlv
        next_release = Mock(mcp=loaded.mcp)
        with patch.object(server, 'hlv', loaded), patch.object(server, 'operations', server.operations), \
                patch.object(server, 'HLV_WARNING', '', create=True), \
                patch.object(loaded, 'pending', shared.Pending()), \
                patch.object(server, 'load_hlv', side_effect=[loaded, next_release, RuntimeError('invalid')]):
            loaded.pending.current.set({})
            loaded.pending['before'] = ('awac', {}, {})
            shared.prepare_catalog()
            self.assertIn('before', loaded.pending)
            shared.prepare_catalog()
            self.assertIs(server.hlv, next_release)
            self.assertNotIn('before', server.hlv.pending)
            self.assertIn('before', loaded.pending)
            shared.prepare_catalog()
            self.assertIsNone(server.hlv)
            self.assertEqual(set(server.operations), server.INDEPENDENT_READS)
            with self.assertRaisesRegex(ToolError, 'read-only'):
                await server.invoke('homelab_apply', {}, None, 'change')

    async def test_shared_catalog_reconnect_after_failed_verification(self):
        import shared

        loaded = server.hlv
        fallback = server.build_operations(None)
        with patch.object(server, 'hlv', None), patch.object(server, 'operations', fallback), \
                patch.object(server, 'HLV_WARNING', '', create=True), \
                patch.object(loaded, 'pending', {}), \
                patch.object(server, 'load_hlv', side_effect=[RuntimeError('HLV integrity check failed'), loaded, loaded]) as load:
            shared.prepare_catalog()
            self.assertEqual(set(server.operations), server.INDEPENDENT_READS)
            with self.assertRaisesRegex(ToolError, 'read-only'):
                await server.invoke('homelab_apply', {}, None, 'change')
            shared.prepare_catalog()
            self.assertIsInstance(server.hlv.pending, shared.Pending)
            self.assertIn('homelab_apply', server.operations)
            self.assertNotIn('warning', server.discover('', '', 0))
            shared.prepare_catalog()
            self.assertEqual(load.call_count, 3)

    async def test_missing_or_invalid_hlv_keeps_independent_reads(self):
        with TemporaryDirectory() as root:
            manifest = Path(root) / 'HomelabVisualizer' / 'installation.json'
            params = StdioServerParameters(command=sys.executable, args=['-I', '-B', str(Path(entry.__file__))],
                                           env={'LOCALAPPDATA': root})
            for missing in (True, False):
                if not missing:
                    manifest.parent.mkdir()
                    manifest.write_text('{"active":"broken","product":"HomelabVisualizer"}', encoding='utf-8')
                async with stdio_client(params) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    result = await session.call_tool('discover', {})
                    catalog = json.loads(result.content[0].text)
                    self.assertIn('read-only', catalog['warning'])
                    self.assertEqual(catalog['total'], len(server.INDEPENDENT_READS))
                    names = {name for name, route, _ in catalog['operations'] if route == 'read'}
                    self.assertEqual(names, server.INDEPENDENT_READS)
                    self.assertTrue({'services', 'awac_status', 'supervision'} <= names)
                    self.assertNotIn('fleet', names)
                    status = await session.call_tool('read', {'operation': 'supervision'})
                    self.assertFalse(json.loads(status.content[0].text)['available'])
                    blocked = await session.call_tool('change', {'operation': 'homelab_apply'})
                    self.assertTrue(blocked.isError)
                    self.assertIn('read-only', blocked.content[0].text)

    async def test_stdio(self):
        await self.check_stdio(StdioServerParameters(command=sys.executable, args=['-I', '-B', str(Path(entry.__file__))]))
        host = Path(entry.__file__).parent / '.venv' / 'Scripts' / 'LabMCP.Server.exe'
        if host.is_file():
            await self.check_stdio(StdioServerParameters(command=str(host), args=[]))

    async def check_stdio(self, params):
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            self.assertEqual([t.name for t in tools], ['discover', 'read', 'change'])

            async def call(route, **kwargs):
                result = await session.call_tool(route, kwargs)
                self.assertFalse(result.isError, result.content[0].text[:200])
                return json.loads(result.content[0].text)

            catalog = await call('discover')
            self.assertEqual(catalog['total'], len(server.operations))
            lookup = await call('discover', operation='homelab_kuma_status')
            self.assertEqual(lookup['via'], 'read')
            self.assertEqual(lookup['schema']['required'], ['id'])
            schema = await call('discover', operation='homelab_apply')
            self.assertEqual(schema['schema']['required'], ['fingerprint'])
            self.assertEqual(schema['via'], 'change')
            self.assertIn('controller', await call('read', operation='awac_status', limit=50000))
            for source in ('Kuma', 'Proxy', 'Docker'):
                result = await call('read', operation='homelab_components',
                                    arguments={'source': source, 'limit': 1})
                self.assertGreater(result['total'], 0)
            for operation in ('homelab_alerts', 'homelab_saved_views', 'homelab_note_index', 'homelab_verification_progress'):
                self.assertIsInstance(await call('read', operation=operation, limit=50000), dict)
            syntax = await call('read', operation='homelab_draft_syntax',
                                arguments={'kind': 'settings', 'text': 'workers: 2'})
            self.assertEqual(syntax, {'valid': True})
            profiles = await call('read', operation='homelab_deployment_profiles',
                                  arguments={'text': 'name: hv-preview\nservices: {}', 'inputs': 'A=1\nA=2'})
            self.assertEqual(profiles['project'], 'hv-preview')
            self.assertIn('errorInputs', profiles)
            self.assertNotIn('values', profiles)
            for profile in profiles['profiles']:
                self.assertIn(profile['project'], ('', 'hv-preview'))
                self.assertLessEqual(profile.keys(), {'id', 'name', 'project', 'parent'})
            self.assertEqual((await call('discover', operation='homelab_runner_override'))['via'], 'read')
            self.assertIn('npm', await call('read', operation='services'))
            self.assertTrue(await call('read', operation='fleet', limit=50000))
            self.assertTrue((await call('read', operation='nextcloud'))['installed'])
            self.assertTrue(await call('read', operation='ollama', arguments={'view': 'tags'}))
            denied = await session.call_tool('read', {'operation': 'service_change'})
            self.assertTrue(denied.isError)


if __name__ == '__main__':
    unittest.main()
