"""Strict acceptance is opt-in; regular offline tests keep their existing skips."""

import os
from urllib.parse import urlsplit

import pytest


def pytest_addoption(parser):
    parser.addoption("--strict-acceptance", action="store_true", help="Require all offline and service tests")


def pytest_configure(config):
    if not config.getoption("--strict-acceptance"):
        return
    db = urlsplit(os.getenv("TEST_DATABASE_URL", ""))
    redis = urlsplit(os.getenv("TEST_REDIS_URL", ""))
    if db.scheme != "postgresql+asyncpg" or db.path != "/zaychik_test":
        raise pytest.UsageError("Use a disposable PostgreSQL database named zaychik_test")
    if redis.scheme not in ("redis", "rediss") or not redis.hostname:
        raise pytest.UsageError("TEST_REDIS_URL must point to a dedicated test Redis instance")
    if os.getenv("DATABASE_URL") != os.getenv("TEST_DATABASE_URL"):
        raise pytest.UsageError("DATABASE_URL must equal TEST_DATABASE_URL in strict acceptance")
    if os.getenv("REDIS_URL") != os.getenv("TEST_REDIS_URL"):
        raise pytest.UsageError("REDIS_URL must equal TEST_REDIS_URL in strict acceptance")
    if os.getenv("TEAM_KEY") or os.getenv("BOT_TOKEN"):
        raise pytest.UsageError("Do not supply live credentials to automated acceptance")


def pytest_sessionfinish(session, exitstatus):
    if session.config.getoption("--strict-acceptance"):
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
        if reporter and reporter.stats.get("skipped"):
            reporter.write_sep("=", "Strict acceptance forbids skipped tests", red=True)
            if exitstatus == pytest.ExitCode.OK:
                session.exitstatus = pytest.ExitCode.TESTS_FAILED
