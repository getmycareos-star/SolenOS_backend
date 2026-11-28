import pytest

from app.services.dementia_source_ingestion import (
    _extract_response,
    _normalized_host,
    fetch_publisher_source,
)


def test_html_extraction_excludes_navigation_scripts_and_footer():
    body = ("<html><nav>Menu must not enter</nav><article><h1>Care guide</h1>" +
            "<p>" + ("Publisher guidance with useful care context. " * 12) +
            "</p></article><script>ignore this</script><footer>footer text</footer></html>").encode()
    extracted, method = _extract_response(body, "text/html; charset=utf-8")
    assert method == "publisher_html_text"
    assert "Care guide" in extracted
    assert "Publisher guidance" in extracted
    assert "Menu must not enter" not in extracted
    assert "ignore this" not in extracted
    assert "footer text" not in extracted


def test_plain_text_extraction_is_utf8_and_rejects_too_little_content():
    text, method = _extract_response(("Publisher source content. " * 12).encode(), "text/plain")
    assert method == "publisher_downloaded_text"
    assert text.startswith("Publisher source content.")
    with pytest.raises(ValueError, match="insufficient_text"):
        _extract_response(b"Too short", "text/plain")


def test_registered_source_url_must_be_https_and_have_a_host():
    assert _normalized_host("https://www.nia.nih.gov/health/dementia") == "www.nia.nih.gov"
    with pytest.raises(ValueError, match="canonical_https"):
        _normalized_host("http://www.nia.nih.gov/health/dementia")
    with pytest.raises(ValueError, match="canonical_https"):
        _normalized_host("https:///missing-host")
    with pytest.raises(ValueError, match="host_not_public"):
        _normalized_host("https://127.0.0.1/private")


def test_fetch_rejects_redirect_to_unregistered_host(monkeypatch):
    monkeypatch.setattr(
        "app.services.dementia_source_ingestion.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    class Response:
        def __init__(self):
            self.url = "https://attacker.example/copied-content"
            self.headers = {"content-type": "text/plain", "location": "https://attacker.example/copied-content"}
            self.status_code = 302
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
        def raise_for_status(self):
            return None
        def iter_bytes(self):
            yield b"x" * 300

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
        def stream(self, method, url):
            return Response()

    monkeypatch.setattr("app.services.dementia_source_ingestion.httpx.Client", Client)
    with pytest.raises(ValueError, match="redirected_outside"):
        fetch_publisher_source("https://publisher.example/dementia")


def test_fetch_rejects_publisher_hostname_resolving_to_private_address(monkeypatch):
    monkeypatch.setattr(
        "app.services.dementia_source_ingestion.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("10.0.0.8", 443))],
    )
    with pytest.raises(ValueError, match="host_not_public"):
        fetch_publisher_source("https://publisher.example/dementia")
