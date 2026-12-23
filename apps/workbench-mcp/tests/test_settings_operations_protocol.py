"""Same-copy iteration and durable failure contracts, through actual MCP dispatch."""
import copy
import json
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from PIL import Image

WB = Path(__file__).resolve().parents[2] / 'workbench'
sys.path.insert(0, str(WB))
sys.path.insert(0, str(WB / 'tests'))
from test_studio import FakeLR
from workbench.runtime import Workbench
from workbench.state import RuntimeState
from workbench_mcp.server import McpServer, TOOLS


class GuardedLR(FakeLR):
    def __init__(self):
        super().__init__()
        self.settings['copy9'] = copy.deepcopy(self.settings['source'])
        self.inject = None
        self.caps = True
        self.copy_caps = True
        self.clamp = False
        self.rename_after_apply = False
        self.copy_names = {'copy9': 'TRLR'}
        self.protected_copies = set()
        self.jobs = {}

    def info(self, photo):
        result = super().info(photo)
        if result['is_virtual_copy']:
            result['copy_name'] = self.copy_names.get(photo, 'TRLR')
            result['master_uuid'] = 'source'
        else:
            result['master_uuid'] = photo
        result['edit_protected'] = photo in self.protected_copies
        return result

    def get_job(self, job_id):
        return self.jobs[job_id]

    def find_jobs(self, request_id):
        return [j for j in self.jobs.values() if j['params'].get('request_id') == request_id]

    def run(self, command, params=None, on_submitted=None):
        params = params or {}
        job_id = str(uuid.uuid4())
        if on_submitted:
            self.jobs[job_id] = {'job_id': job_id, 'command': command, 'params': dict(params), 'status': 'dispatched'}
            on_submitted(job_id)
        if command == 'apply_candidate':
            if self.inject:
                callback, self.inject = self.inject, None
                callback()
            expected = params.get('expected_settings_snapshot')
            if params.get('require_in_place_guard'):
                conflicts = [key for key in params['settings'] if expected.get(key) != self.settings[params['photo_uuid']].get(key)]
                if conflicts:
                    return {'status': 'conflict', 'code': 'settings_changed', 'conflicts': conflicts, 'applied': False}
            if params['photo_uuid'] in self.protected_copies:
                return {'status': 'conflict', 'code': 'copy_protected', 'applied': False}
            before = copy.deepcopy(self.settings[params['photo_uuid']])
        result = super().run(command, params)
        if command == 'apply_candidate':
            result['before'] = before
        if command == 'probe_client':
            result['capabilities']['in_place_settings_v1'] = self.caps
            result['capabilities']['copy_protection_v1'] = self.copy_caps
            result['capabilities']['field_guard_v1'] = self.copy_caps
        if command == 'apply_candidate' and self.clamp:
            self.settings[params['photo_uuid']]['GrainAmount'] = 100
        if command == 'apply_candidate' and self.rename_after_apply:
            self.copy_names[params['photo_uuid']] = 'Protected after successful write'
            self.rename_after_apply = False
        if on_submitted:
            self.jobs[job_id].update(status='done', result={'ok': True, 'data': result})
        return result


class SettingsOperationProtocolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lr = GuardedLR()
        self.wb = Workbench(RuntimeState(self.root), self.lr)
        self.server = McpServer(self.wb)

    def rpc(self, name, **args):
        return self.server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': args}})['result']

    def data(self, name, **args):
        result = self.rpc(name, **args)
        self.assertFalse(result['isError'], result)
        return json.loads(result['content'][0]['text'])

    def token(self, photo='copy9'):
        return self.data('trlr_get_photo_settings', photo_uuid=photo, format='json')['settings_token']

    def apply(self, settings=None, **kwargs):
        params = {'photo_uuid': 'copy9', 'settings': settings or {'Exposure2012': .3},
                  'expected_settings_token': self.token(), 'request_id': str(uuid.uuid4()),
                  'render': False}
        params.update(kwargs)
        return self.data('trlr_apply_settings', **params)

    def test_temperature_delta_error_explains_final_value(self):
        from workbench.studio.settings import validate
        with self.assertRaisesRegex(ValueError, '2000..50000.*kelvin.*5200'):
            validate({'Temperature': 200})
        validate({'Temperature': 5200})

    def test_twenty_rounds_modify_one_copy_without_session_or_new_copy(self):
        original = copy.deepcopy(self.lr.settings['source'])
        for index in range(20):
            result = self.apply({'Exposure2012': index / 10})
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['photo_uuid'], 'copy9')
            self.assertEqual(result['new_virtual_copies'], 0)
            self.assertEqual(result['readback_mismatches'], [])
        self.assertEqual(self.lr.copies, 0)
        self.assertEqual(self.lr.settings['source'], original)
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], 1.9)
        self.assertFalse((self.root / 'sessions').exists())

    def test_next_edit_can_use_the_previous_write_token(self):
        first = self.apply({'Exposure2012': .3})
        second = self.data(
            'trlr_apply_settings', photo_uuid='copy9',
            settings={'Contrast2012': 5}, expected_settings_token=first['settings_token'],
            request_id=str(uuid.uuid4()), render=False,
        )
        self.assertEqual(second['status'], 'completed')
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .3)
        self.assertEqual(self.lr.settings['copy9']['Contrast2012'], 5)

    def test_episode_v0_is_the_only_copy_used_for_twenty_followup_edits(self):
        source_before = copy.deepcopy(self.lr.settings['source'])
        episode = self.data('trlr_create_episode', source_uuid='source',
                            mode='source_edit', long_edge=256)
        self.assertEqual(len(episode['versions']), 1)
        self.assertEqual(episode['versions'][0]['version'], 0)
        photo_uuid = episode['versions'][0]['photo_uuid']
        self.assertEqual(self.lr.copies, 1)
        self.assertNotEqual(photo_uuid, 'source')

        for index in range(20):
            token = self.data('trlr_get_photo_settings', photo_uuid=photo_uuid,
                              format='json')['settings_token']
            result = self.data('trlr_apply_settings', photo_uuid=photo_uuid,
                settings={'Exposure2012': index / 10}, expected_settings_token=token,
                request_id=str(uuid.uuid4()), render=False)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['photo_uuid'], photo_uuid)
            self.assertEqual(result['new_virtual_copies'], 0)

        self.assertEqual(self.lr.copies, 1)
        self.assertEqual(self.lr.settings['source'], source_before)
        self.assertEqual(self.lr.settings[photo_uuid]['Exposure2012'], 1.9)

    def test_registry_keeps_sessions_retired_and_restores_edit_and_reset(self):
        names = {tool['name'] for tool in TOOLS}
        self.assertIn('trlr_apply_settings', names)
        self.assertIn('trlr_reset', names)
        self.assertIn('trlr_get_settings_operation', names)
        self.assertNotIn('trlr_create_session', names)
        self.assertNotIn('trlr_get_session', names)
        for required in ('trlr_get_photo_settings', 'trlr_export_image',
                         'trlr_episode_artifact', 'trlr_episode_diff',
                         'trlr_replay_episode', 'trlr_native_mask',
                         'trlr_parameter_reference'):
            self.assertIn(required, names)

    def test_another_runtime_can_edit_the_same_photo_during_preview_delivery(self):
        entered, release = threading.Event(), threading.Event()
        self.lr.entered, self.lr.release = entered, release
        results = []
        def first():
            results.append(self.apply(render=True))
        worker = threading.Thread(target=first)
        worker.start()
        self.assertTrue(entered.wait(3))
        try:
            another = McpServer(Workbench(RuntimeState(self.root), self.lr))
            response = another.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'trlr_apply_settings', 'arguments': {
                    'photo_uuid': 'copy9', 'settings': {'Exposure2012': .8},
                    'expected_settings_token': self.token(), 'request_id': str(uuid.uuid4()),
                    'render': False}}})['result']
            self.assertFalse(response['isError'], response)
            self.assertEqual(json.loads(response['content'][0]['text'])['status'], 'completed')
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]['status'], 'completed')
        self.assertIn('changed during render', results[0]['preview_error'])
        self.assertNotIn('preview', results[0])
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .8)
        self.assertEqual(self.lr.copies, 0)

    def test_master_and_missing_guard_capability_refused_before_write(self):
        token = self.token('source')
        result = self.rpc('trlr_apply_settings', photo_uuid='source', settings={'Exposure2012': .3},
                          expected_settings_token=token, request_id=str(uuid.uuid4()))
        self.assertTrue(result['isError'])
        self.lr.caps = False
        result = self.rpc('trlr_apply_settings', photo_uuid='copy9', settings={'Exposure2012': .3},
                          expected_settings_token=self.token(), request_id=str(uuid.uuid4()))
        self.assertTrue(result['isError'])
        self.assertFalse(any(c == 'apply_candidate' for c, _ in self.lr.calls))

    def test_missing_copy_protection_capability_fails_closed_independently(self):
        self.lr.caps = True
        self.lr.copy_caps = False
        result = self.rpc('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .3}, expected_settings_token=self.token(),
            request_id=str(uuid.uuid4()), render=False)
        self.assertTrue(result['isError'])
        self.assertFalse(any(c == 'apply_candidate' for c, _ in self.lr.calls))

    def test_display_is_validated_before_write_and_toggle_never_replays(self):
        before = copy.deepcopy(self.lr.settings['copy9'])
        with mock.patch.dict('os.environ', {'LR_XMP_MIMIC_CLIENT_LOCAL_IMAGES': '1'}):
            invalid = self.rpc('trlr_apply_settings', photo_uuid='copy9',
                settings={'Exposure2012': .3}, expected_settings_token=self.token(),
                request_id=str(uuid.uuid4()), render=False, display='true')
            self.assertTrue(invalid['isError'])
            self.assertIn('display must be boolean', invalid['content'][0]['text'])
            self.assertEqual(self.lr.settings['copy9'], before)

            request_id = str(uuid.uuid4())
            token = self.token()
            args = {'photo_uuid': 'copy9', 'settings': {'Exposure2012': .3},
                    'expected_settings_token': token, 'request_id': request_id,
                    'render': True, 'display': False}
            first = self.rpc('trlr_apply_settings', **args)
            self.assertFalse(first['isError'], first)
            dispatched = sum(c == 'apply_candidate' for c, _ in self.lr.calls)
            calls = len(self.lr.calls)
            args['display'] = True
            second = self.rpc('trlr_apply_settings', **args)
            self.assertFalse(second['isError'], second)
            self.assertEqual(len(self.lr.calls), calls)
            self.assertEqual(sum(c == 'apply_candidate' for c, _ in self.lr.calls), dispatched)
            self.assertTrue(any(b['type'] == 'image' for b in second['content']))
            refs = [json.loads(b['text'])['display'] for b in second['content']
                    if b['type'] == 'text' and '"display"' in b['text']]
            self.assertTrue(refs)
            self.assertEqual(refs[0]['kind'], 'local_file')

    def test_successful_write_stays_completed_if_user_renames_copy_protected_afterward(self):
        self.lr.rename_after_apply = True
        result = self.apply()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .3)

    def test_stale_wrong_photo_and_catalog_tokens_fail_without_write(self):
        old = self.token()
        self.lr.settings['copy9']['Exposure2012'] = .8
        with self.subTest('settings drift'):
            self.assertTrue(self.rpc('trlr_apply_settings', photo_uuid='copy9',
                settings={'Exposure2012': .3}, expected_settings_token=old,
                request_id=str(uuid.uuid4()))['isError'])
        old = self.token()
        self.lr.active_catalog_identity = 'catalog-md5-v1:ffffffffffffffffffffffffffffffff'
        self.assertTrue(self.rpc('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .3}, expected_settings_token=old,
            request_id=str(uuid.uuid4()))['isError'])
        self.assertFalse(any(c == 'apply_candidate' for c, _ in self.lr.calls))

    def test_duplicate_across_restart_is_offline_and_different_payload_refused(self):
        request = str(uuid.uuid4())
        token = self.token()
        first = self.apply(request_id=request, expected_settings_token=token)
        self.server = McpServer(Workbench(RuntimeState(self.root), self.lr))
        calls = len(self.lr.calls)
        duplicate = self.data('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .3}, expected_settings_token=token,
            request_id=request, render=False)
        self.assertEqual(first, duplicate)
        self.assertEqual(len(self.lr.calls), calls)
        self.assertTrue(self.rpc('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .4}, expected_settings_token=token,
            request_id=request, render=False)['isError'])

    def test_unknown_write_is_not_replayed_and_does_not_block_new_edits(self):
        self.lr.fail = 'apply_candidate'
        token, request = self.token(), str(uuid.uuid4())
        first = self.apply(expected_settings_token=token, request_id=request)
        self.assertEqual(first['status'], 'unknown')
        calls = len(self.lr.calls)
        self.assertEqual(self.data('trlr_get_settings_operation', operation_id=request)['status'], 'unknown')
        self.assertEqual(self.data('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .3}, expected_settings_token=token,
            request_id=request, render=False)['status'], 'unknown')
        self.assertEqual(len(self.lr.calls), calls)
        self.lr.fail = None
        self.assertEqual(self.data('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .4}, expected_settings_token=token,
            request_id=str(uuid.uuid4()), render=False)['status'], 'completed')
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .4)
        self.assertEqual(sum(c == 'apply_candidate' for c, _ in self.lr.calls), 2)

    def test_user_change_inside_write_gate_is_not_overwritten(self):
        self.lr.inject = lambda: self.lr.settings['copy9'].update(Exposure2012=1.1)
        result = self.apply()
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], 1.1)
        self.assertEqual(self.apply({'Contrast2012': 4})['status'], 'completed')

    def test_protected_copy_rejection_is_recoverable_and_does_not_poison_writer(self):
        self.lr.copy_names['copy9'] = 'Portrait 勿改'
        self.lr.protected_copies.add('copy9')
        rejected = self.rpc('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .3}, expected_settings_token=self.token(),
            request_id=str(uuid.uuid4()), render=False)
        self.assertTrue(rejected['isError'])
        self.lr.copy_names['copy9'] = 'TRLR'
        self.lr.protected_copies.discard('copy9')
        self.assertEqual(self.apply({'Contrast2012': 4})['status'], 'completed')

    def test_rename_between_read_and_write_gate_does_not_reject(self):
        before = copy.deepcopy(self.lr.settings['copy9'])
        self.lr.inject = lambda: self.lr.copy_names.update(copy9='renamed by user')
        result = self.apply()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .3)
        self.assertEqual(self.apply({'Contrast2012': 4})['status'], 'completed')

    def test_copy_name_is_not_bound_into_settings_token(self):
        token = self.token()
        self.lr.copy_names['copy9'] = 'Renamed work copy'
        result = self.rpc('trlr_apply_settings', photo_uuid='copy9',
            settings={'Exposure2012': .3}, expected_settings_token=token,
            request_id=str(uuid.uuid4()), render=False)
        self.assertFalse(result['isError'])
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .3)

    def test_reset_uses_captured_values_and_refuses_later_changes(self):
        first = self.apply({'Exposure2012': .7, 'Contrast2012': 9})
        reset = self.data('trlr_reset', operation_id=first['operation_id'],
            expected_settings_token=self.token(), request_id=str(uuid.uuid4()), render=False)
        self.assertEqual(reset['status'], 'completed')
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], 0)
        self.assertEqual(self.lr.copies, 0)
        second = self.apply()
        self.lr.settings['copy9']['Contrast2012'] = 3
        reset = self.data('trlr_reset', operation_id=second['operation_id'],
            expected_settings_token=self.token(), request_id=str(uuid.uuid4()), render=False)
        self.assertEqual(reset['status'], 'completed')
        self.assertEqual(self.lr.settings['copy9']['Contrast2012'], 3)

    def test_reset_cannot_treat_a_users_post_write_adjustment_as_our_edit(self):
        base_run = self.lr.run

        def edit_during_readback(command, params=None, **kwargs):
            if command == 'get_develop_snapshot' and kwargs.get('on_submitted'):
                self.lr.settings['copy9']['Exposure2012'] = .9
            return base_run(command, params, **kwargs)

        with mock.patch.object(self.lr, 'run', side_effect=edit_during_readback):
            first = self.apply({'Exposure2012': .3})
        self.assertEqual(first['status'], 'completed_with_mismatches')
        result = self.rpc('trlr_reset', operation_id=first['operation_id'],
                          expected_settings_token=self.token(), request_id=str(uuid.uuid4()), render=False)
        self.assertTrue(result['isError'], result)
        self.assertEqual(self.lr.settings['copy9']['Exposure2012'], .9)

    def test_render_is_controlled_and_historical_image_is_hash_checked(self):
        result = self.apply(render=True)
        self.assertEqual(result['preview']['evidence_status'], 'verified_render')
        render_job = self.lr.jobs[result['jobs']['render']]
        self.assertEqual(render_job['params']['long_edge'], 1024)
        self.assertEqual(self.lr.copies, 0)
        calls = len(self.lr.calls)
        preview = self.rpc('trlr_get_settings_operation', operation_id=result['operation_id'],
                           include_preview=True)
        self.assertFalse(preview['isError'])
        self.assertTrue(any(c['type'] == 'image' for c in preview['content']))
        self.assertEqual(len(self.lr.calls), calls)
        (self.root / 'settings-operations' / result['operation_id'] / 'preview.jpg').write_bytes(b'bad')
        self.assertTrue(self.rpc('trlr_get_settings_operation', operation_id=result['operation_id'],
                                include_preview=True)['isError'])

    def test_high_resolution_render_is_saved_but_agent_delivery_is_capped(self):
        self.data('trlr_set_presentation_config', edit_render_max_edge=3000, codex_preview_max_edge=3000)
        capture = self.lr.capture
        with (
            Image.new('RGB', (3000, 2000)) as frame,
            mock.patch.object(self.lr, 'capture', side_effect=lambda _: capture(frame)),
        ):
            response = self.rpc('trlr_apply_settings', photo_uuid='copy9', settings={'Exposure2012': .3},
                                expected_settings_token=self.token(), request_id=str(uuid.uuid4()),
                                render=True, display=False)
        self.assertFalse(response['isError'], response)
        record = json.loads(response['content'][0]['text'])
        self.assertEqual(self.lr.jobs[record['jobs']['render']]['params']['long_edge'], 3000)
        delivered = json.loads(response['content'][1]['text'])['delivered_image']
        with Image.open(self.root / 'settings-operations' / record['operation_id'] / 'preview.jpg') as saved:
            self.assertEqual(saved.size, (3000, 2000))
        self.assertEqual(delivered['dimensions'], [2048, 1365])

    def test_readback_clamping_is_reported(self):
        self.lr.clamp = True
        result = self.apply({'GrainAmount': 1000})
        self.assertEqual(result['status'], 'completed_with_mismatches')
        self.assertEqual(result['readback_mismatches'][0]['applied'], 100)

    def test_preview_failure_does_not_replay_a_verified_edit_or_lock_the_photo(self):
        for stage in ('export', 'download', 'drift_during_render'):
            with self.subTest(stage=stage):
                base_run = self.lr.run

                def run(command, params=None, **kwargs):
                    if command == 'export_preview' and stage == 'export':
                        raise OSError('export unavailable')
                    result = base_run(command, params, **kwargs)
                    if command == 'export_preview' and stage == 'drift_during_render':
                        self.lr.settings['copy9']['Exposure2012'] = 2
                    return result

                download = (mock.patch.object(self.lr, 'fetch_output',
                            side_effect=OSError('download unavailable'))
                            if stage == 'download' else nullcontext())
                token, request = self.token(), str(uuid.uuid4())
                with mock.patch.object(self.lr, 'run', side_effect=run), download:
                    first = self.apply(expected_settings_token=token, request_id=request, render=True)
                self.assertEqual(first['status'], 'completed')
                self.assertIn('preview_error', first)
                self.assertNotIn('preview', first)
                calls = len(self.lr.calls)
                duplicate = self.data('trlr_apply_settings', photo_uuid='copy9',
                    settings={'Exposure2012': .3}, expected_settings_token=token,
                    request_id=request, render=True)
                self.assertEqual(first, duplicate)
                self.assertEqual(len(self.lr.calls), calls)
                self.assertEqual(self.apply({'Contrast2012': 8})['status'], 'completed')
                self.assertEqual(self.lr.copies, 0)

    def test_white_balance_other_fields_and_curve_survive_later_edits(self):
        self.lr.settings['copy9'].update(Temperature=4500, Tint=7, GrainAmount=25)
        curve = [0, 4, 128, 139, 255, 255]
        self.apply({'ToneCurvePV2012': curve})
        self.apply({'Exposure2012': .4})
        self.assertEqual(self.lr.settings['copy9']['ToneCurvePV2012'], curve)
        self.assertEqual(self.lr.settings['copy9']['Temperature'], 4500)
        self.assertEqual(self.lr.settings['copy9']['Tint'], 7)
        self.assertEqual(self.lr.settings['copy9']['GrainAmount'], 25)


if __name__ == '__main__':
    unittest.main()
