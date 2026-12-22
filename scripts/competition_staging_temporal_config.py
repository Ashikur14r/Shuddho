"""Save already-approved staging Temporal credentials to one Render service; never deploy."""
from __future__ import annotations

import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from scripts.staging_prerequisite_preflight import _validate_temporal_address, PreflightFailure

SERVICE_ID = "srv-dav98otg1s2s73cod4gg"
WORKSPACE_ID = "tea-d6ok4okhg0os73erkdv0"
API = "https://api.render.com/v1/services/" + SERVICE_ID
KEYS = ("SHUDDHO_TEMPORAL_ADDRESS", "SHUDDHO_TEMPORAL_NAMESPACE", "SHUDDHO_TEMPORAL_API_KEY")


class ConfigurationBlocked(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ConfigurationBlocked("Render redirected the credentialed request; no redirect followed.")


def validate(env: dict[str, str]) -> None:
    for name, expected in {
        "GITHUB_REPOSITORY": "rumman52/Shuddho",
        "GITHUB_REF": "refs/heads/main",
        "TEMPORAL_CONFIG_CONFIRM": "STAGING_ONLY_SAVE_WITHOUT_DEPLOY",
    }.items():
        if env.get(name) != expected:
            raise ConfigurationBlocked(f"Incorrect {name}.")
    for name in ("RENDER_API_KEY", *KEYS):
        value = env.get(name, "")
        if not value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
            raise ConfigurationBlocked(f"Missing or malformed {name}.")
    try:
        _validate_temporal_address(env[KEYS[0]])
    except PreflightFailure:
        raise ConfigurationBlocked("Malformed staging Temporal address.") from None


def validate_service(service: object) -> None:
    if not isinstance(service, dict):
        raise ConfigurationBlocked("Render service metadata was not an object.")
    # Every property binds this credential transfer to the existing free staging service.
    expected = {"id": SERVICE_ID, "ownerId": WORKSPACE_ID, "name": "shuddho-api-staging",
                "repo": "https://github.com/rumman52/Shuddho", "branch": "main",
                "type": "web_service", "autoDeploy": "no"}
    if any(service.get(key) != value for key, value in expected.items()):
        raise ConfigurationBlocked("Render service identity or auto-deploy setting did not match staging.")
    details = service.get("serviceDetails")
    if not isinstance(details, dict) or details.get("plan") != "free" or details.get("runtime") != "python":
        raise ConfigurationBlocked("Render service is not the reviewed free Python staging service.")


def configure(env: dict[str, str], send=None) -> None:
    validate(env)
    if send is None:
        send = build_opener(NoRedirect()).open

    def request(method: str, path: str, data: dict | None = None):
        req = Request(API + path, method=method, headers={
            "Authorization": "Bearer " + env["RENDER_API_KEY"],
            "Accept": "application/json",
            "Content-Type": "application/json",
        }, data=json.dumps(data).encode() if data is not None else None)
        try:
            with send(req, timeout=15) as response:
                if response.status != 200:
                    raise ConfigurationBlocked("Render returned a non-success status.")
                if method == "GET":
                    return json.load(response)
                # Never read or print a PUT response which may contain a credential.
                return None
        except (HTTPError, URLError, OSError, ValueError):
            raise ConfigurationBlocked("Render configuration request failed; inspect status in the dashboard.") from None

    validate_service(request("GET", ""))
    for name in KEYS:
        request("PUT", "/env-vars/" + quote(name, safe=""), {"value": env[name]})
    # No deploy, scaling, service creation, deletion or database operations.


def main() -> int:
    try:
        configure(dict(os.environ))
    except ConfigurationBlocked as error:
        print(f"Blocked: {error}", file=sys.stderr)
        return 1
    print("Saved three Temporal settings on the approved free staging service. No deployment requested.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
