"""Durable, guarded edits on one existing virtual copy; no Session store."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .artifacts import build_artifact_ref, MAX_BYTES
from .studio.engine import Studio, Conflict, fingerprint, same_value, valid_id
from .studio.settings import validate, WB_KEYS
from .copy_policy import require_editable_copy
from .lrops import QueueBackpressure
from .settings_snapshots import lookup, remember


def settings_scope(photo_uuid, probe, client):
    return {'photo_uuid': photo_uuid, 'catalog_identity': probe['catalog_identity'],
            'access_mode': probe['access_mode'],
            'target_id': getattr(client, 'target_id', None),
            'endpoint_fingerprint': fingerprint(str(getattr(client, 'base', '')))}


def settings_token(photo_uuid, settings, probe, client, copy_name=''):
    return fingerprint({'scope': settings_scope(photo_uuid, probe, client),
                        'settings': settings})


def claim_key(scope):
    return fingerprint({key: value for key, value in scope.items() if key != 'access_mode'})


class SettingsOperations:
    """Record logical writes durably without locking a copy to a Runtime owner.

    The plugin checks requested fields at the Catalog write gate. The per-request
    lock only coordinates submission, deduplication and cancellation of that ID.
    """
    def __init__(self, wb):
        self.wb = wb
        self.root = Path(wb.store.root) / 'settings-operations'
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / 'operations.sqlite3'
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS operations '
                       '(id TEXT PRIMARY KEY, payload TEXT NOT NULL, '
                       'scope TEXT NOT NULL, record TEXT NOT NULL)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def encode(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)

    def _raw(self, operation_id):
        valid_id(operation_id)
        with self.connect() as db:
            row = db.execute('SELECT record FROM operations WHERE id=?',
                             (operation_id,)).fetchone()
        if not row:
            raise ValueError('Settings operation not found')
        return json.loads(row[0])

    def get(self, operation_id, details=False):
        if type(details) is not bool:
            raise ValueError('details must be boolean')
        record = self._raw(operation_id)
        if details:
            return record
        summary = {key: value for key, value in record.items()
                   if key not in ('before', 'after', 'input', 'write_result')}
        if isinstance(summary.get('recovery'), dict):
            recovery = dict(summary['recovery'])
            recovery.pop('historical_result', None)
            if 'current' in recovery:
                current = recovery.pop('current')
                recovery['current_settings_sha256'] = fingerprint(current)
                recovery['current_field_count'] = len(current)
            summary['recovery'] = recovery
        return summary

    def _existing(self, request_id, payload):
        with self.connect() as db:
            row = db.execute('SELECT payload, record FROM operations WHERE id=?',
                             (request_id,)).fetchone()
        if row:
            if row[0] != self.encode(payload):
                raise Conflict('request_id was already used with different arguments')
            return self.get(request_id)

    def _prepare(self, request_id, payload, scope):
        scope_key = claim_key(scope)
        record = {'operation_id': request_id, 'status': 'prepared',
                  'scope': scope, 'photo_uuid': scope['photo_uuid'],
                  'input': payload, 'created_at': time.time(),
                  'new_virtual_copies': 0}
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT payload FROM operations WHERE id=?',
                             (request_id,)).fetchone()
            if row:
                if row[0] != self.encode(payload):
                    raise Conflict('request_id was already used with different arguments')
                return False
            db.execute('INSERT INTO operations VALUES (?,?,?,?)',
                       (request_id, self.encode(payload), scope_key, self.encode(record)))
        return True

    def _save(self, record):
        record['updated_at'] = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE operations SET record=? WHERE id=?',
                       (self.encode(record), record['operation_id']))

    @staticmethod
    def _capture(reader, photo_uuid, identity, *, check_protection=True):
        snapshot = reader.snapshot(photo_uuid, identity)
        if (not isinstance(snapshot, dict) or not isinstance(snapshot.get('photo'), dict)
                or snapshot['photo'].get('uuid') != photo_uuid
                or snapshot['photo'].get('is_virtual_copy') is not True
                or not isinstance(snapshot.get('settings'), dict)):
            raise ValueError('In-place edits require the exact existing virtual copy; masters refused')
        if check_protection:
            require_editable_copy(snapshot['photo'])
        return snapshot

    @contextmanager
    def _owner_lock(self, key):
        from lr_ops.bridge_lifecycle import bridge_lock, BridgeStartError
        try:
            with bridge_lock(self.root / (key + '.owner.lock'), timeout=0):
                yield
        except BridgeStartError as exc:
            if 'bridge.busy:' in str(exc):
                raise Conflict('This request is still being prepared or settled; other requests may continue') from exc
            raise

    def apply(self, photo_uuid, settings, expected_settings_token, request_id,
              render=True, *, reset_operation_id=None):
        try:
            valid_id(request_id)
        except ValueError as exc:
            raise ValueError('request_id must be a lowercase UUID with hyphens (8-4-4-4-12)') from exc
        payload = {'photo_uuid': photo_uuid, 'settings': settings,
            'expected_settings_token': expected_settings_token, 'render': render,
            'reset_operation_id': reset_operation_id}
        previous = self._existing(request_id, payload)
        if previous is not None:
            return previous
        try:
            with self._owner_lock(request_id):
                return self._apply(photo_uuid, settings, expected_settings_token, request_id,
                                   render, reset_operation_id=reset_operation_id)
        except Conflict:
            previous = self._existing(request_id, payload)
            if previous is not None:
                return previous
            raise

    def _apply(self, photo_uuid, settings, expected_settings_token, request_id,
              render=True, *, reset_operation_id=None):
        valid_id(request_id)
        if not isinstance(photo_uuid, str) or not photo_uuid.strip() or len(photo_uuid) > 256:
            raise ValueError('photo_uuid must be a nonempty string of at most 256 characters')
        if (not isinstance(expected_settings_token, str)
                or len(expected_settings_token) != 64
                or any(c not in '0123456789abcdef' for c in expected_settings_token)):
            raise ValueError('A fresh settings_token from trlr_get_photo_settings is required')
        if type(render) is not bool:
            raise ValueError('render must be boolean')
        settings = validate(settings)
        payload = {'photo_uuid': photo_uuid, 'settings': settings,
                   'expected_settings_token': expected_settings_token, 'render': render,
                   'reset_operation_id': reset_operation_id}
        previous = self._existing(request_id, payload)
        if previous is not None:
            return previous
        client = self.wb.lrops.pin() if hasattr(self.wb.lrops, 'pin') else self.wb.lrops
        reader = Studio(self.wb.store.root, client)
        probe = reader.probe()
        if probe.get('capabilities', {}).get('in_place_settings_v1') is not True:
            raise ValueError('Load the Lightroom plugin with in_place_settings_v1 before editing')
        if probe.get('capabilities', {}).get('field_guard_v1') is not True:
            raise ValueError('Load the matching field_guard_v1 plugin before concurrent editing')
        scope = settings_scope(photo_uuid, probe, client)
        identity = scope['catalog_identity']
        captured = self._capture(reader, photo_uuid, identity)
        before = captured['settings']
        observed = lookup(self.wb.store.root, expected_settings_token, scope)
        if observed is None:
            if settings_token(photo_uuid, before, probe, client) != expected_settings_token:
                raise Conflict('Observation unavailable for this Target/Catalog; read fresh settings')
            observed = before
        conflicts = [key for key in settings if not same_value(observed.get(key), before.get(key))]
        if conflicts:
            raise Conflict('Requested fields changed; re-observe and decide: ' + ', '.join(conflicts))
        if reset_operation_id:
            original = self._raw(reset_operation_id)
            if original['scope'] != scope or any(
                    not same_value(original['undoable_fields'][key]['after'], before.get(key))
                    for key in settings):
                raise Conflict('A field being reset changed since that edit; preserve the later value')
        for key in settings:
            if key in WB_KEYS and key not in before:
                raise ValueError(key + ' is not supported by this source')
        if not self._prepare(request_id, payload, scope):
            return self.get(request_id)
        record = self._raw(request_id)
        dispatched = False
        try:
            record.update(before=before, status='dispatching')
            self._save(record)
            # The plugin checks the requested fields again inside its
            # Catalog write gate. Python's preflight alone is not a write CAS.
            dispatched = True
            applied = reader.run('apply_candidate', {
                'photo_uuid': photo_uuid, 'settings': settings,
                'require_in_place_guard': True, 'expected_settings_snapshot': before,
                'field_guard_v1': True,
                'request_id': request_id,
            }, catalog_identity=identity, on_submitted=self._submitted(record, 'write'))
            record['write_result'] = applied
            record['write_completed'] = True
            record['write_applied'] = applied.get('applied') is not False
            self._save(record)
            if applied.get('status') == 'conflict' and applied.get('applied') is False:
                record.update(status='rejected', code=applied.get('code'), conflicts=applied.get('conflicts', []),
                              error='Photo changed or is protected inside the write gate; read fresh settings')
                self._save(record)
                return self.get(request_id)
            # The name may change after a successful write. Audit the actual
            # result without mislabelling that known write as unknown.
            after_read = self._read_recorded(record, reader, 'readback_1', identity)
            if applied.get('after_pending'):
                for attempt, pause in enumerate((0.15, 0.3, 0.6), start=1):
                    observed_after = after_read['settings']
                    if not any(key in before and not same_value(observed_after.get(key), value)
                               and same_value(observed_after.get(key), before[key])
                               for key, value in settings.items()):
                        break
                    time.sleep(pause)
                    after_read = self._read_recorded(record, reader, f'readback_wait_{attempt}', identity)
            sdk_before = applied.get('before') or {}
            sdk_after = applied.get('after') or {}
            if sdk_after and fingerprint(sdk_after) == fingerprint(after_read['settings']):
                second_read = after_read
            else:
                second_read = self._read_recorded(record, reader, 'readback_2', identity)
            after = after_read['settings']
            second = second_read['settings']
            record['concurrent_changes'] = [key for key in after.keys() | second.keys()
                                             if not same_value(after.get(key), second.get(key))]
            after = second
            if record['concurrent_changes']:
                record['readback_state'] = 'changed_during_observation'
            record['after'] = after
            # Live reads can include a manual edit. Only the SDK's immediate
            # before/after pair can establish which values belong to this write.
            record['undoable_fields'] = {
                key: {'before': sdk_before[key], 'after': sdk_after[key]}
                for key, value in settings.items()
                if key in sdk_before and key in sdk_after
                and not same_value(sdk_before[key], sdk_after[key])
                and same_value(sdk_after[key], value)
                and same_value(after_read['settings'].get(key), sdk_after[key])
                and same_value(after.get(key), sdk_after[key])
            }
            mismatches = [{'key': key, 'requested': value, 'applied': after.get(key)}
                          for key, value in settings.items()
                          if not same_value(after.get(key), value)]
            if applied.get('after_pending'):
                record['readback_pending_reported'] = True
            record.update(settings_token=settings_token(
                              photo_uuid, after, probe, client,
                              second_read['photo'].get('copy_name', '')),
                          before_settings_sha256=fingerprint(before),
                          after_settings_sha256=fingerprint(after),
                          readback_mismatches=mismatches,
                          applied={key: after.get(key) for key in settings})
            remember(self.wb.store.root, record['settings_token'], scope, after)
            derived = {'WhiteBalance', 'ToneCurveName2012', 'ToneCurveName'}
            # Missing fields are not numeric changes. Report shape separately
            # and avoid attributing concurrent user changes to the SDK.
            record['fields_added'] = sorted(after.keys() - before.keys())
            record['fields_removed'] = sorted(before.keys() - after.keys())
            unexpected = [key for key in sorted(before.keys() & after.keys())
                          if key not in settings and key not in derived
                          and not same_value(before[key], after[key])]
            record['other_observed_changes'] = unexpected
            record['unrequested_changes'] = unexpected
            self._save(record)
            if render:
                try:
                    directory = self.root / request_id
                    directory.mkdir(exist_ok=True)
                    exported = reader.run('export_preview', {
                        'photo_uuid': photo_uuid,
                        'long_edge': self.wb.presentation.get()['edit_render_max_edge'],
                    }, catalog_identity=identity, on_submitted=self._submitted(record, 'render'))
                    if exported.get('color_space') != 'sRGB' or not exported.get('output_ref'):
                        raise ValueError('Invalid controlled export response')
                    path = directory / 'preview.jpg'
                    client.fetch_output(exported['output_ref'], path)
                    from PIL import Image, ImageChops
                    with Image.open(path) as im:
                        rgb = im.convert('RGB')
                        rgb.thumbnail((512, 512))
                        red, green, blue = rgb.split()
                        spread = ImageChops.lighter(
                            ImageChops.difference(red, blue),
                            ImageChops.lighter(ImageChops.difference(red, green),
                                               ImageChops.difference(green, blue)))
                        histogram = spread.histogram()
                        record['render_measurement'] = {
                            'kind': 'rgb_channel_spread', 'sample_size': list(rgb.size),
                            'fraction_spread_above_3': sum(histogram[4:]) / (rgb.width * rgb.height),
                            'scope': 'Rendered RGB neutrality observation, not an aesthetic or native-mode verdict'}
                    look = after.get('Look', {})
                    if isinstance(look, dict):
                        record['look_monochrome_support'] = look.get('SupportsMonochrome')
                    rendered = self._read_recorded(record, reader, 'render_readback', identity)
                    if fingerprint(rendered['settings']) != fingerprint(after):
                        raise Conflict('Photo changed during render')
                    record['preview'] = build_artifact_ref(
                        path, artifact_id=f'settings-operation:{request_id}',
                        source={'kind': 'settings_operation', 'operation_id': request_id,
                                **scope}, purpose='verified', method='LrExportSession',
                        freshness='verified', evidence_status='verified_render', color_space='sRGB')
                except Exception as exc:
                    # The edit already has durable, verified value readback.
                    # A failed preview must not turn that known write into an
                    # unknown operation or permanently lock further edits.
                    record['preview_error'] = str(exc)
            record['status'] = 'completed_with_mismatches' if mismatches or unexpected else 'completed'
            self._save(record)
        except QueueBackpressure as exc:
            known = record.get('write_completed', False)
            record.update(status='readback_pending' if known else 'rejected',
                          code='queue_full', error=str(exc))
            self._save(record)
        except Exception as exc:
            known = record.get('write_completed', False)
            record.update(status=('readback_pending' if known else 'unknown') if dispatched else 'rejected', error=str(exc))
            self._save(record)
        return self.get(request_id)

    def _submitted(self, record, stage):
        def save_job(job_id):
            record.setdefault('jobs', {})[stage] = job_id
            record['stage'] = stage
            self._save(record)
        return save_job

    def _read_recorded(self, record, reader, stage, identity):
        result = reader.run('get_develop_snapshot', {'photo_uuid': record['photo_uuid']},
                            catalog_identity=identity, on_submitted=self._submitted(record, stage))
        if (result.get('photo', {}).get('uuid') != record['photo_uuid']
                or not isinstance(result.get('settings'), dict)):
            raise ValueError('Readback target mismatch')
        return result

    def reconcile(self, operation_id):
        self._raw(operation_id)
        client = self.wb.lrops.pin() if hasattr(self.wb.lrops, 'pin') else self.wb.lrops
        with self._owner_lock(operation_id):
            reader = Studio(self.wb.store.root, client)
            return self._reconcile(operation_id, client, reader)

    def _reconcile(self, operation_id, client, reader):
        record = self._raw(operation_id)
        write_id = record.get('jobs', {}).get('write')
        recovery = record.get('recovery', {})
        already_observed = record['status'] == 'reconciled_current_state'
        if already_observed:
            # Backfill legacy records or a late receipt without changing the
            # current-state observation previously saved.
            if not write_id or 'historical_result' in recovery:
                return self.get(operation_id)
        elif record['status'] not in ('prepared', 'dispatching', 'unknown', 'readback_pending'):
            return self.get(operation_id)
        # Inspect or cancel on the original Bridge before enqueueing any live
        # Lightroom probe, which could sit behind the abandoned write.
        configured = {'catalog_identity': getattr(client, 'catalog_identity', None),
                      'access_mode': getattr(client, 'access_mode', None)}
        if settings_scope(record['photo_uuid'], configured, client) != record['scope']:
            raise Conflict('Recovery Target/Catalog differs from the original operation')
        if not write_id:
            candidates = client.find_jobs(operation_id)
            candidates = [j for j in candidates if j['command'] == 'apply_candidate'
                          and j.get('params', {}).get('photo_uuid') == record['photo_uuid']]
            if not candidates:
                cancelled = client.cancel_request(operation_id, record['photo_uuid'], record['scope']['catalog_identity'])
                if cancelled.get('cancelled'):
                    record.update(status='rejected', code='cancelled_before_dispatch', recovery=cancelled)
                    self._save(record)
                    return self.get(operation_id)
                write_id = cancelled.get('job_id')
            elif len(candidates) == 1:
                write_id = candidates[0]['job_id']
            if not write_id:
                record['recovery_pending'] = 'original_write_not_uniquely_identified'
                self._save(record)
                return self.get(operation_id)
            record.setdefault('jobs', {})['write'] = write_id
        job = client.get_job(write_id)
        params = job.get('params', {})
        if (job.get('command') not in ('apply_candidate', 'cancel_request') or params.get('request_id') != operation_id
                or params.get('photo_uuid') != record['photo_uuid']
                or params.get('expected_catalog_identity') != record['scope']['catalog_identity']):
            raise Conflict('Original job identity mismatch')
        if job['command'] == 'cancel_request':
            record.update(status='rejected', code='cancelled_before_dispatch',
                          recovery={'cancelled': True, 'marker_id': write_id})
            self._save(record)
            return self.get(operation_id)
        if job['status'] == 'queued':
            cancelled = client.cancel_request(operation_id, record['photo_uuid'], record['scope']['catalog_identity'])
            if cancelled.get('cancelled'):
                record.update(status='rejected', code='cancelled_before_dispatch', recovery=cancelled)
                self._save(record)
                return self.get(operation_id)
            job = client.get_job(write_id)
        if job['status'] in ('queued', 'dispatched', 'finalizing'):
            record['recovery_pending'] = 'original_job_' + job['status']
            self._save(record)
            return self.get(operation_id)
        outcome = job.get('result')
        historical_known = (job['status'] in ('done', 'failed')
                            and isinstance(outcome, dict) and type(outcome.get('ok')) is bool)
        if historical_known:
            recovery.update(job_status=job['status'], historical_result_known=True,
                            historical_result=outcome)
        elif 'historical_result' not in recovery:
            recovery.update(job_status=job['status'], historical_result_known=False)
        record['recovery'] = recovery
        record.pop('recovery_pending', None)
        # Keep the original receipt even when a fresh Lightroom read fails.
        self._save(record)
        if already_observed:
            return self.get(operation_id)
        # No old queued write can execute later. A new SDK read is a barrier
        # behind any retained old-generation operation token. It describes NOW,
        # and never invents the missing historical after/preview.
        probe = reader.probe()
        if settings_scope(record['photo_uuid'], probe, client) != record['scope']:
            raise Conflict('Recovery Target/Catalog differs from the original operation')
        live = self._read_recorded(record, reader, 'recovery_read', record['scope']['catalog_identity'])
        if live.get('photo', {}).get('is_virtual_copy') is not True:
            raise Conflict('Recovery target is not the recorded virtual copy')
        recovery.update(previous_status=record['status'], observed_at=time.time(),
                        current=live['settings'], previous_error=record.pop('error', None))
        record['status'] = 'reconciled_current_state'
        self._save(record)
        return self.get(operation_id)

    def reset(self, operation_id, expected_settings_token, request_id, render=True):
        original = self._raw(operation_id)
        if original['status'] not in ('completed', 'completed_with_mismatches'):
            raise Conflict('Only a completed edit can be reset')
        fields = original.get('undoable_fields', {})
        if not fields:
            raise Conflict('No changed field has an attributable before and after value')
        return self.apply(original['photo_uuid'], {key: values['before'] for key, values in fields.items()},
                          expected_settings_token, request_id, render,
                          reset_operation_id=operation_id)

    def preview_bytes(self, operation_id):
        record = self._raw(operation_id)
        artifact = record.get('preview')
        if not artifact:
            raise ValueError('This operation has no verified preview')
        path = self.root / operation_id / 'preview.jpg'
        if path.stat().st_size > MAX_BYTES:
            raise ValueError('Saved preview exceeds artifact limit')
        content = path.read_bytes()
        import hashlib
        if hashlib.sha256(content).hexdigest() != artifact['sha256']:
            raise ValueError('Saved preview hash mismatch')
        return content
