import tempfile
import unittest
from pathlib import Path
from lr_ops.native_mask import validate_request
from lr_ops.server import JobQueue


class NativeMaskTests(unittest.TestCase):
    def params(self, **patch):
        return {'photo_uuid': 'copy', 'action': 'create', 'mask_type': 'subject',
                'request_id': 'native-1', 'expected_token': 'native-mask-md5-v1:' + 'a' * 32, **patch}

    def test_native_units_for_local_highlights_and_shadows(self):
        for key in ("LocalHighlights2012", "LocalShadows2012"):
            for value in (-1, -.12, .18, 1):
                validate_request(self.params(settings={key: value}))
            for value in (-12, 18):
                with self.assertRaisesRegex(ValueError, key + " requires native units"):
                    validate_request(self.params(settings={key: value}))

    def test_shape_validation(self):
        args = self.params()
        del args["mask_type"]
        brush = dict(kind="brush", path=[[.1,.2]], radius=.02, flow=20, feather=70)
        validate_request(dict(args, shapes=[brush, dict(kind="linear", op="subtract", bounds=[0,0,1,1])]))
        for shape in (dict(brush, path=[]),dict(brush, radius=True),dict(brush, op="intersect"),
                      dict(kind="radial",bounds=[1,1,0,0],feather=1), dict(brush, flow=float("nan"))):
            with self.assertRaises(ValueError):
                validate_request(dict(args, shapes=[shape]))

    def test_validation(self):
        validate_request({'photo_uuid': 'copy'})
        validate_request(self.params(settings={'LocalExposure2012': .1}))
        validate_request(self.params(action='update', correction_id='mask', settings={'LocalTint': .1}))
        for patch in [{'settings': {'Exposure2012': 1}}, {'settings': {'LocalExposure2012': True}},
                      {'settings': {'LocalTint': float('inf')}}, {'mask_type': 'objects'},
                      {'expected_token': 'old'}, {'action': 'update'}, {'path': '/private.ARW'}]:
            with self.subTest(patch=patch), self.assertRaises(ValueError): validate_request(self.params(**patch))

    def test_durable_dedup_and_unknown_dispatch_are_not_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp)
            queue = JobQueue(log_dir=journal)
            params = self.params()
            job = queue.submit('native_mask', params)
            self.assertEqual(queue.submit('native_mask', params), job)
            with self.assertRaises(ValueError): queue.submit('native_mask', self.params(mask_type='sky'))
            queue.next_queued()
            recovered = JobQueue(log_dir=journal)
            self.assertEqual(recovered.submit('native_mask', params), job)
            self.assertIsNone(recovered.next_queued())


if __name__ == '__main__': unittest.main()
