"""Process-level tests for the opt-in competition launcher; no providers."""
import importlib.util
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path


def launcher():
    if importlib.util.find_spec("scripts.competition_staging_supervisor") is None:
        raise AssertionError("Competition staging supervisor is missing")
    from scripts import competition_staging_supervisor
    return competition_staging_supervisor


def env():
    return {
        "SHUDDHO_COMPETITION_COLOCATED_WORKER": "true",
        "RENDER_SERVICE_NAME": "shuddho-api-staging",
        "RENDER_GIT_COMMIT": "a" * 40,
        "PORT": "10000",
        "SHUDDHO_COWORKER_ENV": "staging",
        "SHUDDHO_COWORKER_ENABLED": "true",
        "SHUDDHO_COWORKER_ACTIVE_TASKS": "1",
        "SHUDDHO_COWORKER_ACTIVE_AGENT_RUNS": "1",
        "SHUDDHO_PROVIDER_MAX_CONCURRENT_CALLS": "1",
        "SHUDDHO_PROVIDER_MAX_CONCURRENT_PER_WORKSPACE": "1",
        "SHUDDHO_COWORKER_COHORT_ENFORCED": "true",
        "SHUDDHO_COWORKER_COHORT_ACCOUNT_IDS": "b" * 64,
        "SHUDDHO_LLM_PROVIDER": "deepseek",
        "DEEPSEEK_API_KEY": "fixture-only",
        "DEEPSEEK_MODEL": "deepseek-flash",
        "SHUDDHO_COWORKER_DATABASE_URL": (
            "postgresql://shuddho_staging_runtime.bsmbvjenpvcyfjzwtuax:fixture-only"
            "@aws-0-us-west-1.pooler.supabase.com:5432/postgres?sslmode=verify-full&sslrootcert=infra/supabase-root-2021.pem"
        ),
        "SHUDDHO_AUTH_ISSUER": "https://bsmbvjenpvcyfjzwtuax.supabase.co/auth/v1",
        "SHUDDHO_AUTH_AUDIENCE": "authenticated",
        "SHUDDHO_TEMPORAL_ADDRESS": "fixture.example.com:7233",
        "SHUDDHO_TEMPORAL_NAMESPACE": "fixture-staging",
        "SHUDDHO_TEMPORAL_API_KEY": "fixture-only",
        "SHUDDHO_TEMPORAL_TLS": "true",
        "SHUDDHO_TEMPORAL_TASK_QUEUE": "shuddho-documents-v1",
        "SHUDDHO_COWORKER_STORAGE": "s3",
        "SHUDDHO_COWORKER_BUCKET": "shuddho-coworker-staging",
        "SHUDDHO_COWORKER_S3_ENDPOINT": "https://bsmbvjenpvcyfjzwtuax.storage.supabase.co/storage/v1/s3",
        "AWS_DEFAULT_REGION": "us-west-1",
        "AWS_ACCESS_KEY_ID": "fixture-only",
        "AWS_SECRET_ACCESS_KEY": "fixture-only",
    }


def command(code, *args):
    return [sys.executable, "-c", code, *map(str, args)]


@unittest.skipUnless(sys.platform.startswith("linux"), "Render launcher is Linux-only")
class CompetitionLauncherTests(unittest.TestCase):
    def test_requires_pinned_staging_and_explicit_demo_opt_in(self):
        module = launcher()
        self.assertEqual(module.validate(env()), 10000)
        for name, value in (
            ("SHUDDHO_COMPETITION_COLOCATED_WORKER", ""),
            ("SHUDDHO_COWORKER_ENV", "production"),
            ("RENDER_SERVICE_NAME", "shuddho-api"),
            ("SHUDDHO_AUTH_ISSUER", "https://different.supabase.co/auth/v1"),
            ("SHUDDHO_COWORKER_COHORT_ENFORCED", "false"),
            ("SHUDDHO_COWORKER_ACTIVE_TASKS", "2"),
            ("SHUDDHO_PROVIDER_MAX_CONCURRENT_CALLS", "8"),
            ("DEEPSEEK_API_KEY", ""),
            ("SHUDDHO_TEMPORAL_API_KEY", ""),
            ("AWS_SECRET_ACCESS_KEY", ""),
            ("SHUDDHO_ACTIONS_ENABLED", "true"),
            ("SHUDDHO_FLY_REPOSITORY_EXECUTION_ENABLED", "true"),
            ("RENDER_GIT_COMMIT", "unknown"),
            ("PORT", "0"),
        ):
            with self.subTest(name=name):
                candidate = env()
                candidate[name] = value
                with self.assertRaises(module.LauncherError):
                    module.validate(candidate)

    def test_failed_migration_never_starts_either_process(self):
        module = launcher()
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "started"
            child = command("from pathlib import Path; import sys; Path(sys.argv[1]).touch()", marker)
            result = module.supervise(command("raise SystemExit(4)"), child, child, threading.Event(), grace_seconds=1)
            self.assertNotEqual(result, 0)
            self.assertFalse(marker.exists())

    def test_worker_exit_drains_api_and_fails_service(self):
        module = launcher()
        with tempfile.TemporaryDirectory() as tmp:
            started = Path(tmp) / "api-started"
            stopped = Path(tmp) / "api-stopped"
            api = command(
                "import signal,time,sys; from pathlib import Path;"
                "signal.signal(signal.SIGTERM, lambda *_: (Path(sys.argv[2]).touch(), sys.exit(0)));"
                "Path(sys.argv[1]).touch(); time.sleep(30)",
                started, stopped,
            )
            worker = command(
                "import time,sys; from pathlib import Path;"
                "\nfor _ in range(100):\n if Path(sys.argv[1]).exists(): break\n time.sleep(0.02)\n"
                "raise SystemExit(7)", started
            )
            result = module.supervise(command("pass"), api, worker, threading.Event(), grace_seconds=2)
            self.assertNotEqual(result, 0)
            self.assertTrue(started.exists())
            self.assertTrue(stopped.exists())

    def test_requested_shutdown_drains_both_processes(self):
        module = launcher()
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            markers = [Path(tmp) / name for name in ("api-ready", "worker-ready", "api-stop", "worker-stop")]
            code = (
                "import signal,time,sys; from pathlib import Path;"
                "signal.signal(signal.SIGTERM, lambda *_: (Path(sys.argv[2]).touch(), sys.exit(0)));"
                "Path(sys.argv[1]).touch(); time.sleep(30)"
            )
            def request_stop():
                import time
                for _ in range(200):
                    if all(p.exists() for p in markers[:2]):
                        break
                    time.sleep(.02)
                stop.set()
            waiter = threading.Thread(target=request_stop, daemon=True)
            waiter.start()
            result = module.supervise(command("pass"), command(code, markers[0], markers[2]),
                                      command(code, markers[1], markers[3]), stop, grace_seconds=2)
            waiter.join(5)
            self.assertEqual(result, 0)
            self.assertTrue(all(p.exists() for p in markers))

if __name__ == "__main__":
    unittest.main()
