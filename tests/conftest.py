import json, os, shutil, sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parent))
import fixture_site

BROWSER = os.environ.get("WEBDIG_TEST_BROWSER", "")
BROWSER_ARGS = json.loads(os.environ.get("WEBDIG_TEST_BROWSER_ARGS", "[]"))

@pytest.fixture(scope="session")
def web():
    srv, base = fixture_site.serve()
    yield srv, base
    srv.shutdown()

@pytest.fixture()
def home(web, tmp_path, monkeypatch):
    """A clean configuration per test: empty home, no API keys in the environment."""
    srv, base = web
    for k in list(os.environ):
        if any(s in k.upper() for s in ("API_KEY", "TAVILY", "BRAVE", "EXA_", "SERP", "FIRECRAWL", "JINA")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("WEBDIG_HOME", str(tmp_path))
    monkeypatch.delenv("WEBDIG_CONFIG", raising=False)
    (tmp_path / "config.toml").write_text(fixture_site.config_toml(base, BROWSER, BROWSER_ARGS))
    from webdig import browser, config, fetch, engines
    config.load(reload=True)
    fetch._session = None
    fetch._last_hit.clear()
    srv.requests.clear()
    yield tmp_path
    browser.close()

def have_browser() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return bool(BROWSER) or bool(list(Path.home().glob(".cache/ms-playwright/chromium*")))
