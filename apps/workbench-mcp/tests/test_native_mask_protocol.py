import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from workbench.runtime import Workbench
from workbench.state import RuntimeState
from workbench_mcp.server import McpServer, TOOLS


class NativeMaskProtocolTests(unittest.TestCase):
    def test_full_mask_evidence_opt_in_stays_at_adapter(self):
        wb = Mock()
        wb.native_mask.return_value = {"status":"applied", "before_settings":{"a":1},
                                       "after_settings":{"a":2}}
        server = McpServer(wb)
        for args in ({"photo_uuid":"copy"}, {"photo_uuid":"copy","details":True}):
            result = server.call_tool("trlr_native_mask", args)
            data = json.loads(result["content"][0]["text"])
            self.assertEqual(data, wb.native_mask.return_value if args.get("details") else {"status":"applied"})
            wb.native_mask.assert_called_with(photo_uuid="copy")
        with self.assertRaises(ValueError):
            server.call_tool("trlr_native_mask", {"photo_uuid":"copy","details":1})
        self.assertEqual(wb.native_mask.call_count,2)

    def test_schema_dispatch_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb = Workbench(RuntimeState(Path(tmp)), Mock())
            wb.run = Mock(return_value={'status': 'created', 'segmentation_data_present': True})
            server = McpServer(wb)
            tool = next(t for t in TOOLS if t['name'] == 'trlr_native_mask')
            self.assertFalse(tool['inputSchema']['additionalProperties'])
            args = {'photo_uuid': 'copy', 'action': 'create', 'mask_type': 'subject',
                    'expected_token': 'native-mask-md5-v1:' + 'b' * 32, 'request_id': 'test',
                    'settings': {'LocalExposure2012': .1}}
            result = server.call_tool('trlr_native_mask', args)
            self.assertEqual(json.loads(result['content'][0]['text'])['status'], 'created')
            wb.run.assert_called_once_with('native_mask', args)
            wb.run.reset_mock()
            with self.assertRaises(ValueError): server.call_tool('trlr_native_mask', {'photo_uuid': 'copy', 'action': 'create'})
            wb.run.assert_not_called()





class MaskReviewTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.wb = Mock()
        self.wb.catalog_client.return_value = self.client
        self.server = McpServer(self.wb)
        self.group = dict(CorrectionSyncID="id", CorrectionActive=True, LocalExposure2012=.4,
                          CorrectionMasks=[dict(What="Mask/Gradient",ZeroX=0,ZeroY=0,FullX=1,FullY=0)])
        self.settings = {"MaskGroupBasedCorrections":[self.group]}
        self.ref = {}
        self.response = {"expected_token":"t", "masks":[{"correction_id":"id"}]}
        self.wb.native_mask.return_value = self.response
        self.wb.presentation.get.return_value = {"codex_preview_max_edge":64}
        self.client.run.side_effect = self.run_lr
        self.client.fetch_output.side_effect = self.fetch

    def run_lr(self, command, args):
        photo = args["photo_uuid"]
        if command == "native_mask":
            return self.response
        if command == "export_preview":
            return {"output_ref": photo}
        self.assertEqual(command,"get_develop_snapshot")
        return {"photo":dict(uuid=photo,width=200,height=100,master_uuid="original",is_virtual_copy=True),
                "settings":self.settings if photo=="copy" else self.ref}

    @staticmethod
    def fetch(ref,path):
        from PIL import Image
        Image.new("RGB",(200,100),"white" if ref=="copy" else "gray").save(path)

    def inspect_view(self, view, **args):
        r = self.server.call_tool("trlr_native_mask",dict(photo_uuid="copy",correction_id="id",
                                                        view=view,display=False,**args))
        return json.loads(r["content"][0]["text"])["review"],r["content"][1:]

    def test_all(self):
        import base64,io
        from PIL import Image
        review,blocks=self.inspect_view("all",off_uuid="base")
        self.assertEqual(review["images"],["estimated_mask","estimated_overlay","mask_off_lr","current_lr"])
        self.assertEqual(review["local"]["LocalExposure2012"],.4)
        self.assertFalse(review["coverage_verified"])
        self.assertEqual(len(blocks),4)
        for block in blocks:
            self.assertEqual(Image.open(io.BytesIO(base64.b64decode(block["data"]))).size,(64,32))

    def test_no_hidden_export_or_edit(self):
        review,_=self.inspect_view("mask")
        self.assertEqual(review["images"],["estimated_mask"])
        self.client.fetch_output.assert_not_called()
        self.wb.native_mask.assert_not_called()

    def test_no_fake_alpha_or_off(self):
        self.group["CorrectionMasks"]=[{"What":"Mask/Image"}]
        review,_=self.inspect_view("all")
        self.assertEqual(review["images"],["current_lr"])
        self.assertIn("comparison_unavailable", review)
        self.assertIn("White on Black",review["coverage_note"])

    def test_no_unrelated_comparison_or_misaligned_overlay(self):
        self.settings["CropLeft"]=.2
        review,_=self.inspect_view("overlay")
        self.assertFalse(review["images"])
        review,blocks=self.inspect_view("compare",off_uuid="base")
        self.assertIn("differ",review["unavailable"])
        self.assertFalse(blocks)

    def test_review_failure_preserves_write_receipt(self):
        self.wb.native_mask.return_value={"catalog_applied":True,"correction_id":"id"}
        self.client.run.side_effect=TimeoutError("snapshot timeout")
        args=dict(action="update",photo_uuid="copy",correction_id="id",settings={"LocalExposure2012":.4},
                  request_id="review",expected_token="native-mask-md5-v1:"+"a"*32,view="effect")
        r=self.server.call_tool("trlr_native_mask",args)
        data=json.loads(r["content"][0]["text"])
        self.assertTrue(data["catalog_applied"])
        self.assertEqual(data["review"]["retry"],"inspect only")
        self.wb.native_mask.assert_called_once()

    def test_changed_mask_drops_stale_render(self):
        self.wb.native_mask.return_value={"catalog_applied":True,"correction_id":"id","expected_token":"old"}
        r=self.server.call_tool("trlr_native_mask",dict(action="update",photo_uuid="copy",
            correction_id="id",settings={"LocalExposure2012":.1},request_id="review",
            expected_token="native-mask-md5-v1:"+"a"*32,view="effect"))
        data=json.loads(r["content"][0]["text"])
        self.assertIn("Mask changed",data["review"]["unavailable"])
        self.assertTrue(data["catalog_applied"])
        self.client.fetch_output.assert_not_called()

    def test_write_automatic_pair(self):
        before=self.settings
        self.settings={}
        def apply(**params):
            self.settings=before
            return dict(self.response, correction_id="id",catalog_applied=True,
                        before_settings={},after_settings=self.settings)
        self.wb.native_mask.side_effect=apply
        args=dict(action="create",photo_uuid="copy",mask_type="subject",
                  request_id="review",expected_token="native-mask-md5-v1:"+"a"*32,view="compare",display=False)
        data=json.loads(self.server.call_tool("trlr_native_mask",args)["content"][0]["text"])
        self.assertEqual(data["review"]["images"],["before_edit_lr","current_lr"])
        self.assertNotIn("after_settings",data)

    def test_brush_intersection_subtraction(self):
        from workbench_mcp.mask_review import coverage
        self.group["CorrectionMasks"]=[
            dict(What="Mask/Aggregate",Masks=[dict(What="Mask/Paint",Radius=.45,
                 CenterWeight=1,Flow=1,Dabs=["f 1","d .5 .5"])]),
            dict(What="Mask/Gradient",ZeroX=0,ZeroY=0,FullX=1,FullY=0,MaskInverted=True,MaskBlendMode=1),
            dict(What="Mask/CircularGradient",Left=.4,Right=.6,Top=.4,Bottom=.6,Feather=0,MaskBlendMode=1)]
        mask=coverage(self.group,(100,100))
        self.assertEqual(mask.getpixel((50,50)),0)
        self.assertEqual(mask.getpixel((0,0)),0)
        self.assertGreater(mask.getpixel((75,50)),mask.getpixel((25,50)))


if __name__ == '__main__':
    unittest.main()
