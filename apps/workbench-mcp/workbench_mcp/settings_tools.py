"""Photo-addressed working-copy tools, independent of legacy Sessions."""

UUID = {'type': 'string', 'pattern': '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'}
TOKEN = {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}


def tool(name, description, properties, required):
    return {'name': name, 'description': description, 'inputSchema': {
        'type': 'object', 'additionalProperties': False,
        'properties': properties, 'required': required}}


TOOLS = [
    tool('trlr_recover_connection',
         'Recover the configured owned local Bridge within an authorized task. Starts a stopped service '
         'without changing configuration, stopping Lightroom, rebinding Catalogs or replaying writes. '
         'Outstanding read-only jobs or historical unknown operations do not forbid this service start. '
         'Returns service state and a fresh health observation.', {}, []),
    tool('trlr_get_queue_status',
         'Read the shared Lightroom queue summary, job IDs, groups and wait/execution states. '
         'Supply job_id to check one original job including finished jobs. '
         'Contains no photo paths, credentials or Catalog bindings. Does not submit Lightroom work.',
         {'job_id': UUID}, []),
    tool('trlr_set_copy_protection',
         'Explicitly protect or unlock one virtual copy by UUID. Names are display metadata only. '
         'Use only when the user requests protection or unlocking of this copy.',
         {'photo_uuid': {'type': 'string', 'minLength': 1}, 'protected': {'type': 'boolean'}},
         ['photo_uuid', 'protected']),
    tool('trlr_apply_settings',
         'Apply an explicit develop patch directly to one existing virtual copy by photo_uuid. '
         'Set final values, not deltas. For +0.45 EV minus 0.10 set Exposure2012=0.35. RAW Temperature uses kelvin. '
         'Creates NO virtual copy and NO Session. Repeated edits keep the same UUID. '
         'Default for continuing an ordinary edit on the established working copy. '
         'Explicitly protected copies are refused; ordinary names do not lock edits. '
         'Requires a settings_token for this copy from either a recent trlr_get_photo_settings result or '
         'the preceding successful edit, plus a unique lowercase hyphenated UUID as request_id. '
         'The token identifies a saved observation of settings, photo, Target, Catalog and access mode. '
         'Inside the write gate, requested fields are compared with the observation; unrelated current fields are preserved. Same-field changes return explicit conflicts; masters are refused. '
         'Returns actual-value readback, mismatches, durable operation_id and optionally a '
         'controlled preview image. Set render=false to apply without requesting an image. '
         'preview_error means the edit has verified value readback '
         'but no verified image; it does not make the write unknown. '
         'A duplicate request returns its stored result without rewriting. '
         'An unresolved operation does not block new edits on the same copy with a fresh observation. '
         'Query trlr_get_settings_operation(reconcile=true) for the original result, and do not replay the old write under another ID. '
         'Explicitly editing an Episode copy changes its live '
         'state; old Episode snapshots/renders remain historical and are not updated.',
         {'photo_uuid': {'type': 'string', 'minLength': 1, 'maxLength': 256},
          'settings': {'type': 'object', 'minProperties': 1, 'additionalProperties': True},
          'expected_settings_token': TOKEN, 'request_id': UUID,
          'render': {'type': 'boolean', 'default': True}},
         ['photo_uuid', 'settings', 'expected_settings_token', 'request_id']),
    tool('trlr_get_settings_operation',
         'Read a durable edit record. reconcile=true queries original jobs, can cancel queued writes and records current SDK state without replaying writes; default only reads the saved record. '
         'details=true includes captured before/after settings, any recovered original Bridge result, '
         'and any separate current-state observation. include_preview=true returns '
         'the saved hash-verified render if available. prepared/dispatching/unknown is not '
         'permission to retry. Records survive Runtime restart.',
         {'operation_id': UUID, 'details': {'type': 'boolean', 'default': False},
          'include_preview': {'type': 'boolean', 'default': False},
          'reconcile': {'type': 'boolean', 'default': False}}, ['operation_id']),
    tool('trlr_reset',
         'Restore parameter values with an attributable change from one completed in-place edit on the same '
         'virtual copy, using its captured before values. Does not create a copy or revive '
         'Session. Requires a fresh settings_token and unique request_id; refuses if the '
         'fields being restored have changed since the original operation; unrelated edits are preserved. Fields absent from the original '
         'snapshot cannot be restored. This is parameter-value undo, not a full snapshot '
         'restore: derived LR metadata such as WhiteBalance mode may remain Custom.',
         {'operation_id': UUID, 'expected_settings_token': TOKEN, 'request_id': UUID,
          'render': {'type': 'boolean', 'default': True}},
         ['operation_id', 'expected_settings_token', 'request_id']),
]
