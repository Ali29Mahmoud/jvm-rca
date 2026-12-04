from scripts.day20_provider_relay import parse_allowed_connect


def test_provider_relay_allows_only_configured_provider_https_hosts():
    assert parse_allowed_connect(b"CONNECT generativelanguage.googleapis.com:443 HTTP/1.1") == (
        "generativelanguage.googleapis.com",
        443,
    )
    assert parse_allowed_connect(b"CONNECT openrouter.ai:443 HTTP/1.1") == (
        "openrouter.ai",
        443,
    )
    assert parse_allowed_connect(b"CONNECT example.com:443 HTTP/1.1") is None
    assert parse_allowed_connect(b"CONNECT openrouter.ai:80 HTTP/1.1") is None
    assert parse_allowed_connect(b"GET https://openrouter.ai/ HTTP/1.1") is None
