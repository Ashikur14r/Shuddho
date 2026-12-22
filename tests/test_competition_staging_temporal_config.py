"""Offline safety tests for the existing staging credential transfer."""
import io
import json
import unittest
from unittest.mock import Mock

from scripts.competition_staging_temporal_config import (
    API, KEYS, SERVICE_ID, WORKSPACE_ID, ConfigurationBlocked, configure, validate,
)

ENV = {"GITHUB_REPOSITORY": "rumman52/Shuddho", "GITHUB_REF": "refs/heads/main",
       "TEMPORAL_CONFIG_CONFIRM": "STAGING_ONLY_SAVE_WITHOUT_DEPLOY",
       "RENDER_API_KEY": "fixture-not-real", KEYS[0]: "example.invalid:7233",
       KEYS[1]: "fixture-staging", KEYS[2]: "fixture-temporal-secret"}
SERVICE = {"id": SERVICE_ID, "ownerId": WORKSPACE_ID, "name": "shuddho-api-staging",
           "repo": "https://github.com/rumman52/Shuddho", "branch": "main",
           "type": "web_service", "autoDeploy": "no",
           "serviceDetails": {"plan": "free", "runtime": "python"}}


class Response(io.BytesIO):
    status = 200


class TemporalConfigTests(unittest.TestCase):
    def test_only_three_puts_to_exact_service(self):
        requests = []

        def send(req, timeout):
            requests.append(req)
            return Response(json.dumps(SERVICE).encode() if req.method == "GET" else b"")

        configure(ENV, send)
        self.assertEqual(requests[0].full_url, API)
        self.assertEqual([req.method for req in requests], ["GET", "PUT", "PUT", "PUT"])
        for name, req in zip(KEYS, requests[1:]):
            self.assertEqual(req.full_url, API + "/env-vars/" + name)
            self.assertEqual(json.loads(req.data), {"value": ENV[name]})

    def test_reject_wrong_identity_before_mutation(self):
        for field, value in (("ownerId", "other"), ("name", "shuddho-api"),
                             ("autoDeploy", "yes"), ("repo", "https://github.com/other/repo"),
                             ("serviceDetails", {"plan": "starter", "runtime": "python"})):
            send = Mock(return_value=Response(json.dumps({**SERVICE, field: value}).encode()))
            with self.assertRaises(ConfigurationBlocked):
                configure(ENV, send)
            self.assertEqual(send.call_count, 1)

    def test_reject_missing_inputs_before_network(self):
        for field in ENV:
            send = Mock()
            with self.assertRaises(ConfigurationBlocked) as e:
                configure({**ENV, field: ""}, send)
            self.assertNotIn(ENV[KEYS[2]], str(e.exception))
            send.assert_not_called()

    def test_reject_local_or_protocol_address(self):
        for address in ("localhost:7233", "https://example.com:7233", "127.0.0.1:7233"):
            with self.assertRaises(ConfigurationBlocked):
                validate({**ENV, KEYS[0]: address})
