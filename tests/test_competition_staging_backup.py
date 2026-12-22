"""Offline tests for the competition workflow's mutation and archive guards."""
import unittest
import tempfile
from pathlib import Path

from scripts.competition_staging_migration import validate_urls, validate_dispatch, verify_owner, GuardError
from scripts.competition_backup_encryption import encrypt, decrypt, ArchiveError

RUNTIME = ("postgresql://shuddho_staging_runtime.bsmbvjenpvcyfjzwtuax:fixture-password"
           "@aws-0-us-west-1.pooler.supabase.com:5432/postgres?sslmode=verify-full&sslrootcert=infra/supabase-root-2021.pem")
OWNER = RUNTIME.replace("shuddho_staging_runtime.", "postgres.")

class BackupTests(unittest.TestCase):
    def test_owner_url(self):
        validate_urls(RUNTIME, OWNER)
        for bad in (RUNTIME, OWNER.replace("5432", "6543"), OWNER.replace("verify-full","require"),
                    OWNER.replace("bsmbvjenpvcyfjzwtuax","other-project"),
                    OWNER.replace("aws-0-us-west-1.pooler.supabase.com","example.com"), OWNER+"&sslmode=disable"):
            with self.assertRaises(GuardError) as e:
                validate_urls(RUNTIME, bad)
            self.assertNotIn("fixture-password",str(e.exception))

    def test_dispatch_guard(self):
        env = {"GITHUB_REPOSITORY":"rumman52/Shuddho","GITHUB_REF":"refs/heads/main","GITHUB_SHA":"a"*40,
               "SHUDDHO_COWORKER_ENV":"staging","COMPETITION_CONFIRM":"BACKUP_AND_MIGRATE",
               "COMPETITION_WRITERS_QUIESCED":"true","COMPETITION_BACKUP_ARTIFACT_ID":"123"}
        validate_dispatch(env)
        for name in env:
            with self.assertRaises(GuardError):
                validate_dispatch({**env,name:""})

    def test_migration_requires_original_owner_and_inventory(self):
        b={"source_database_fingerprint":"a"*64}; inv={"revision":"0070"}
        verify_owner(b,inv,inv,"a"*64,"postgres","postgres")
        for actual,fp,user,owner in (({"revision":"0073"},"a"*64,"postgres","postgres"),
                                     (inv,"b"*64,"postgres","postgres"),(inv,"a"*64,"other","postgres"),
                                     (inv,"a"*64,"postgres","other")):
            with self.assertRaises(GuardError):
                verify_owner(b,inv,actual,fp,user,owner)

    def test_authenticated_archive(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); src=p/"src"; enc=p/"enc"; out=p/"out"
            src.write_bytes(b"synthetic backup")
            secret="fixture-only-randomized-passphrase-123456789"
            encrypt(src,enc,secret)
            self.assertNotIn(src.read_bytes(),enc.read_bytes())
            decrypt(enc,out,secret)
            self.assertEqual(src.read_bytes(),out.read_bytes())
            with self.assertRaises(ArchiveError): encrypt(src,enc,secret)
            with self.assertRaises(ArchiveError): encrypt(src,p/"short","short")
            with self.assertRaises(ArchiveError): decrypt(enc,p/"wrong","different-fixture-only-passphrase-123456789")
            data=bytearray(enc.read_bytes()); data[-1]^=1; enc.write_bytes(data)
            with self.assertRaises(ArchiveError): decrypt(enc,p/"bad",secret)
            self.assertFalse((p/"bad").exists())

    def test_workflow_runner_location_is_step_scoped(self):
        # GitHub Actions rejects runner context in jobs.<id>.env before any job starts.
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/competition-staging-backup-migrate.yml").read_text()
        protected = workflow.split("  protected_backup:\n", 1)[1]
        job_config, steps = protected.split("    steps:\n", 1)
        self.assertNotIn("runner.", job_config)
        self.assertNotIn("BACKUP_ROOT:", job_config)
        self.assertIn("id: backup-location", steps)
        self.assertIn('"$GITHUB_ENV"', steps)
        self.assertIn('"$GITHUB_OUTPUT"', steps)
        self.assertIn("${{ steps.backup-location.outputs.root }}.tar.enc", steps)
        self.assertIn("${{ steps.backup-location.outputs.root }}-readback", steps)
        self.assertIn("always() && steps.backup-location.outcome == 'success'", steps)
