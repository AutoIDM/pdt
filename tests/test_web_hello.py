import importlib.util
import json
import os

from pdt import scaffold


def test_web_hello_has_its_deployed_secrets_before_it_serves(monkeypatch):
    spec = importlib.util.spec_from_file_location("web_hello", scaffold.EXAMPLES / "web-hello" / "run.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    monkeypatch.setenv("REPORT_TOKEN", "")
    monkeypatch.delenv("REPORT_TOKEN")
    monkeypatch.setenv("PDT_ENV_JSON", json.dumps({"REPORT_TOKEN": "from-the-vault"}))
    monkeypatch.setenv("PDT_HOST", "127.0.0.1")
    monkeypatch.setenv("PDT_PORT", "0")
    monkeypatch.setattr(app.signal, "signal", lambda *args: None)
    seen = []
    monkeypatch.setattr(app.ThreadingHTTPServer, "serve_forever",
                        lambda server: seen.append(os.environ.get("REPORT_TOKEN")))
    assert app.main() == 0
    assert seen == ["from-the-vault"]
