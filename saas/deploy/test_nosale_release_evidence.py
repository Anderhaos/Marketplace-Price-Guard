"""Read-only release evidence operator command; no real Docker or secrets."""
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

spec=importlib.util.spec_from_file_location("nosale_release_evidence",Path(__file__).with_name("nosale-release-evidence.py"))
mod=importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class ReleaseEvidenceTests(TestCase):
    def setUp(self):
        self.ids={name:{"image":"sha256:"+"a"*64,"container":str(i+1)*64}
                  for i,name in enumerate(mod.APP_SERVICES)}
        self.sha="b"*40
        self.tree="100644 blob "+self.sha+"\tsaas/manage.py\x00"+"100755 blob "+self.sha+"\tsaas/guard/test.py\x00"

    def test_fixed_manifest_and_forbidden_paths(self):
        with patch.object(mod,"command",return_value=self.tree):
            self.assertEqual(json.loads(mod.manifest(self.sha)),[["manage.py",self.sha],["guard/test.py",self.sha]])
        for path in ("saas/.env","saas/guard/../../secret","saas/guard/secret file","/app/.env"):
            with patch.object(mod,"command",return_value=self.tree+"100644 blob "+self.sha+"\t"+path+"\x00"):
                with self.assertRaises(ValueError):
                    mod.manifest(self.sha)

    def test_verified_only_exact_stable_runtime_and_clean_checkout(self):
        with TemporaryDirectory() as d:
            old=Path(d)/"release.json"
            old.write_text("old")
            with patch.object(mod,"RELEASE",old),patch.object(mod,"checkout_matches",return_value=True), \
                 patch.object(mod,"runtime_ids",return_value=self.ids),patch.object(mod,"manifest",return_value="[]"), \
                 patch.object(mod,"command",return_value="TRACKED_APP_SOURCE_MATCH") as cmd,patch.object(mod,"publish_release") as publish:
                proof=mod.verify_release(self.sha)
                self.assertEqual(proof["services"],self.ids)
                self.assertEqual(proof["checkout_sha"],self.sha)
                publish.assert_called_once_with(proof)
                self.assertEqual(cmd.call_count,len(mod.APP_SERVICES))
                self.assertFalse(old.exists())
                for call,row in zip(cmd.call_args_list,self.ids.values()):
                    self.assertEqual(call.args[:4],("docker","exec","-i",row["container"]))
                    self.assertEqual(call.args[4:7],("python","-I","-c"))
                    self.assertEqual(call.kwargs["input_data"],"[]")
            old.write_text("old")
            different={**self.ids,"web":{"image":"sha256:"+"f"*64,"container":"f"*64}}
            with patch.object(mod,"RELEASE",old),patch.object(mod,"checkout_matches",return_value=True), \
                 patch.object(mod,"runtime_ids",side_effect=[self.ids,different]),patch.object(mod,"manifest",return_value="[]"), \
                 patch.object(mod,"command",return_value="TRACKED_APP_SOURCE_MATCH"),patch.object(mod,"publish_release") as publish:
                with self.assertRaises(RuntimeError):
                    mod.verify_release(self.sha)
                publish.assert_not_called()
                self.assertFalse(old.exists())
            old.write_text("old")
            with patch.object(mod,"RELEASE",old),patch.object(mod,"checkout_matches",return_value=True), \
                 patch.object(mod,"runtime_ids",return_value=self.ids),patch.object(mod,"manifest",return_value="[]"), \
                 patch.object(mod,"command",return_value="MISMATCH"),patch.object(mod,"publish_release") as publish:
                with self.assertRaises(RuntimeError):
                    mod.verify_release(self.sha)
                self.assertFalse(old.exists())
                publish.assert_not_called()

    def test_dirty_checkout_never_runs_docker(self):
        with patch.object(mod,"checkout_matches",return_value=False),patch.object(mod,"runtime_ids") as runtime:
            with self.assertRaises(ValueError):
                mod.verify_release(self.sha)
            runtime.assert_not_called()


    def test_hash_comparison_rejects_modified_file(self):
        import hashlib
        import subprocess
        import sys
        with TemporaryDirectory() as d:
            root=Path(d).resolve()
            source=root/"manage.py"
            payload=b"print('synthetic')\n"
            source.write_bytes(payload)
            digest=hashlib.sha1(b"blob "+str(len(payload)).encode("ascii")+b"\x00"+payload,usedforsecurity=False).hexdigest()
            script=mod.CONTAINER_CHECK.replace('Path("/app")',"Path("+repr(str(root))+")")
            def run():
                return subprocess.run([sys.executable,"-I","-c",script],input=json.dumps([["manage.py",digest]]),
                    text=True,capture_output=True,timeout=10)
            valid=run()
            self.assertEqual(valid.returncode,0,valid.stderr)
            self.assertEqual(valid.stdout.strip(),"TRACKED_APP_SOURCE_MATCH")
            source.write_bytes(payload+b"# changed")
            invalid=run()
            self.assertNotEqual(invalid.returncode,0)
            self.assertEqual(invalid.stdout,"")
