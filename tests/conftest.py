"""Test path bootstrap for pytest, and the verified-caller stand-in for the RCL routes."""

import re
import sys

import pytest

from paths import PROJECT_ROOT

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.application import rcl_caller_auth  # noqa: E402

USER_ONE = "7f3c2a10-1b2c-4d5e-8f90-a1b2c3d4e5f6"
USER_A = "aaaaaaaa-0000-4000-8000-00000000000a"
USER_B = "bbbbbbbb-0000-4000-8000-00000000000b"
TOKENS = {
    "test-user-token": USER_ONE,
    "user-a-token": USER_A,
    "user-a-second-token": USER_A,
    "user-b-token": USER_B,
}


class FakeDynamics:
    """Answers WhoAmI for the test tokens only, and counts the calls."""

    def __init__(self):
        self.calls = 0
        self.unavailable = False

    def __call__(self, resource, token):
        self.calls += 1
        if self.unavailable:
            raise rcl_caller_auth.CallerUnavailable("Dynamics is down (test).")
        match = re.fullmatch(r"user-(\d+)-token", token)
        if match:
            number = int(match.group(1))
            return f"{number:08x}-0000-4000-8000-{number:012x}"
        if token not in TOKENS:
            raise rcl_caller_auth.CallerRejected("INVALID_CREDENTIALS", "Dynamics rejected the Bearer token.")
        return TOKENS[token]


@pytest.fixture(autouse=True)
def verified_dynamics_callers(monkeypatch):
    """The stand-in replaces WhoAmI only. The token-claim checks are exercised separately in test_rcl_auth.py with real
    JWT-shaped tokens, so the endpoint tests here keep their plain test tokens."""
    fake = FakeDynamics()
    monkeypatch.setattr(
        rcl_caller_auth,
        "CALLERS",
        rcl_caller_auth.CallerVerifier(whoami=fake, resource=lambda: "https://org.test", require_dynamics_claims=False),
    )
    return fake
