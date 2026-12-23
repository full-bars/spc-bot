"""The VirusTotal CI scan: a slow analysis can warn, a detection always fails."""

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "vt-scan.py"


@pytest.fixture
def scan(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("vt_scan", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(module, "POLL_MAX", 3)
    artifact = tmp_path / "x.whl"
    artifact.write_bytes(b"wheel")

    def run(polls, timeout_ok):
        monkeypatch.setattr(module, "TIMEOUT_OK", timeout_ok)
        answers = iter(polls)

        def api(path, **_kwargs):
            if path.startswith("/files/"):
                return 404, {}
            if path == "/files":
                return 200, {"data": {"id": "a"}}
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return 200, {"data": {"attributes": answer}}

        monkeypatch.setattr(module, "api", api)
        return module.scan_file(str(artifact))

    return run


QUEUED = {"status": "queued"}


def _done(malicious):
    return {"status": "completed", "stats": {"malicious": malicious}}


def test_a_slow_analysis_warns_only_when_allowed(scan, capsys):
    assert scan([QUEUED] * 3, timeout_ok=True) == 0
    assert "::warning::" in capsys.readouterr().out
    assert scan([QUEUED] * 3, timeout_ok=False) == 2


def test_a_detection_fails_even_when_timeouts_are_allowed(scan):
    assert scan([QUEUED, _done(40)], timeout_ok=True) == 1


def test_a_dropped_poll_is_retried(scan):
    assert scan([TimeoutError(), _done(0)], timeout_ok=False) == 0
