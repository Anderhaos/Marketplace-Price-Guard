"""Host writer and reader schema, stale/malformed/untrusted boundary."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from nosale_mcp.runtime_evidence import (empty,validate,publish,read_status,MAX_AGE,MAX_BYTES,
    APP_SERVICES,publish_release,attach_release,validate_release,RELEASE_MAX_AGE)


class RuntimeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"evidence"/"status.json"
        self.now=2000000000
        self.uid=getattr(os,"getuid",lambda:0)()

    def sample(self):
        data=empty(self.now)
        data["services"]["worker"]={"health":"healthy","image":"sha256:"+"a"*64,"container":"b"*64}
        data["public_health"]="pass"
        data["backup"].update(timer="pass",service="pass",local_checksum="pass",
            archive="20261205T091902Z",cloud_compare="pass",snapshot="182cfdad")
        data["release"].update(checkout_sha="c"*40,tracked_clean=True)
        return data

    def write(self,data):
        publish(data,self.path,owner_uid=self.uid)

    def read(self,now=None):
        return read_status(self.path,now=self.now if now is None else now,owner_uid=self.uid)

    @unittest.skipIf(os.name=="nt","POSIX receipt permissions")
    def test_roundtrip_and_observation_boundaries(self):
        data=self.sample()
        self.assertTrue(validate(data))
        self.write(data)
        result=self.read()
        self.assertEqual(result["status"],"observed")
        self.assertEqual(result["services"]["worker"]["health"],"healthy")
        self.assertEqual(result["services"]["notifications"]["health"],"unknown")
        self.assertEqual(result["backup"]["cloud_compare"],"pass")
        self.assertEqual(result["backup"]["decrypted_database_restore"],"not_verified")
        self.assertEqual(result["release"]["runtime_source_match"],"not_verified")
        self.assertFalse(result["release"]["release_authorized"])
        self.assertEqual(self.read(self.now+MAX_AGE+1),{"status":"unavailable","reason":"stale_or_future"})
        self.assertEqual(self.read(self.now-1)["reason"],"stale_or_future")
        self.write(empty(self.now))
        self.assertEqual(self.read()["services"]["worker"]["health"],"unknown")

    def test_reject_secret_or_unproven_claim(self):
        for mutate in (
            lambda d:d.update(secret="PRIVATE TOKEN"),
            lambda d:d["services"]["worker"].update(image="PRIVATE TOKEN"),
            lambda d:d["services"]["worker"].update(container=None),
            lambda d:d["backup"].update(service="fail"),
            lambda d:d["backup"].update(snapshot=None),
            lambda d:d["release"].update(checkout_sha="PRIVATE TOKEN"),
            lambda d:d["release"].update(tracked_clean="true"),
            lambda d:d.update(observed_at=True)):
            data=self.sample()
            mutate(data)
            self.assertFalse(validate(data))
            with self.assertRaises(ValueError):
                self.write(data)

    @unittest.skipIf(os.name=="nt","POSIX receipt permissions")
    def test_missing_oversize_malformed_and_atomic_replace(self):
        self.assertEqual(self.read()["reason"],"missing")
        self.write(self.sample())
        self.path.write_bytes(b"x"*(MAX_BYTES+1))
        self.assertEqual(self.read()["reason"],"invalid")
        self.path.write_text('{"private":"secret"}',encoding="ascii")
        self.assertEqual(self.read(),{"status":"unavailable","reason":"invalid"})
        self.write(self.sample())
        self.assertEqual(self.read()["status"],"observed")
        self.assertEqual([p.name for p in self.path.parent.iterdir()],["status.json"])

    @unittest.skipIf(os.name=="nt","POSIX host ownership and mode")
    def test_untrusted_mode_and_symlink(self):
        self.write(self.sample())
        self.path.chmod(0o666)
        self.assertEqual(self.read()["reason"],"untrusted")
        self.write(self.sample())
        self.path.parent.chmod(0o777)
        self.assertEqual(self.read()["reason"],"untrusted")
        with self.assertRaises(PermissionError):
            self.write(self.sample())
        self.path.parent.chmod(0o755)
        actual=self.path.with_name("elsewhere")
        self.path.rename(actual)
        self.path.symlink_to(actual)
        self.assertEqual(self.read()["reason"],"untrusted")
        self.write(self.sample())
        self.assertFalse(self.path.is_symlink())
        self.assertEqual(self.read()["status"],"observed")


    @unittest.skipIf(os.name=="nt","POSIX receipt permissions")
    def test_release_binding_and_private_umask(self):
        data=self.sample()
        for name in APP_SERVICES:
            data["services"][name]={"health":"healthy","image":"sha256:"+"a"*64,"container":"b"*64}
        proof={"version":1,"verified_at":self.now-10,"checkout_sha":"c"*40,
            "services":{name:{k:data["services"][name][k] for k in ("image","container")} for name in APP_SERVICES}}
        self.assertTrue(validate_release(proof))
        prior=os.umask(0o077)
        try:
            self.write(data)
            self.assertEqual(self.path.parent.stat().st_mode&0o777,0o755)
            proof_path=self.path.with_name("release.json")
            publish_release(proof,proof_path,owner_uid=self.uid)
        finally:
            os.umask(prior)
        attach_release(data,proof_path,owner_uid=self.uid)
        self.assertEqual(data["release"]["tracked_source_verified_at"],self.now-10)
        self.write(data)
        self.assertEqual(self.read()["release"]["runtime_source_match"],"tracked_app_files_matched_at_verification")
        proof_path.unlink()
        self.assertEqual(self.read()["release"]["runtime_source_match"],"not_verified")
        publish_release(proof,proof_path,owner_uid=self.uid)
        data["services"]["mcp"]["container"]="d"*64
        attach_release(data,proof_path,owner_uid=self.uid)
        self.assertIsNone(data["release"]["tracked_source_verified_at"])
        data["services"]["mcp"]["container"]="b"*64
        data["observed_at"]=self.now+RELEASE_MAX_AGE+1
        attach_release(data,proof_path,owner_uid=self.uid)
        self.assertIsNone(data["release"]["tracked_source_verified_at"])
