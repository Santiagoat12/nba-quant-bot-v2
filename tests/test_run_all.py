import config
import run_all


class _FakeProc:
    _next_pid = 1000

    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.kwargs = kwargs
        self.pid = _FakeProc._next_pid
        _FakeProc._next_pid += 1
        self.returncode = None

    def poll(self):
        return None

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def kill(self):
        self.returncode = -9


def _patch(monkeypatch, tmp_path, token="token-present"):
    calls = []

    def fake_popen(cmd, **kwargs):
        proc = _FakeProc(cmd, **kwargs)
        calls.append(proc)
        return proc

    monkeypatch.setattr(run_all.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(run_all.config, "TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setattr(run_all, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(run_all, "wait_for_health", lambda timeout_seconds=40: _stop_now())
    return calls


def _stop_now():
    run_all._stop = True
    return True


def test_parser_api_only():
    args = run_all.build_parser().parse_args(["--api-only"])
    assert args.api_only is True
    assert run_all.build_parser().parse_args([]).api_only is False


def test_main_api_only_starts_only_api(monkeypatch, tmp_path, capsys):
    calls = _patch(monkeypatch, tmp_path)
    code = run_all.main(["--api-only"])
    assert code == 0
    assert len(calls) == 1
    assert "uvicorn" in calls[0].cmd
    assert "bot.telegram_bot" not in calls[0].cmd
    out = capsys.readouterr().out
    assert "Dashboard:" in out


def test_main_without_token_starts_only_api(monkeypatch, tmp_path, capsys):
    calls = _patch(monkeypatch, tmp_path, token="")
    code = run_all.main([])
    assert code == 0
    assert len(calls) == 1
    assert "uvicorn" in calls[0].cmd
    out = capsys.readouterr().out
    assert "TELEGRAM_BOT_TOKEN ausente" in out


def test_main_with_token_starts_api_and_bot(monkeypatch, tmp_path):
    calls = []

    def fake_popen(cmd, **kwargs):
        proc = _FakeProc(cmd, **kwargs)
        calls.append(proc)
        if "bot.telegram_bot" in cmd:
            run_all._stop = True
        return proc

    monkeypatch.setattr(run_all.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(run_all.config, "TELEGRAM_BOT_TOKEN", "token-present")
    monkeypatch.setattr(run_all, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(run_all, "wait_for_health", lambda timeout_seconds=40: True)
    code = run_all.main([])
    assert code == 0
    assert len(calls) == 2
    assert "uvicorn" in calls[0].cmd
    assert "bot.telegram_bot" in calls[1].cmd
