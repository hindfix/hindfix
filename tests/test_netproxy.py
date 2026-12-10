from hindfix.netproxy import allowed, parse_allow, target

ALLOW = parse_allow("api.anthropic.com, pypi.org,\n.pythonhosted.org")


def test_exact_and_suffix_entries():
    assert allowed("api.anthropic.com", ALLOW)
    assert allowed("PyPI.org.", ALLOW)
    assert allowed("files.pythonhosted.org", ALLOW)
    assert allowed("pythonhosted.org", ALLOW)
    assert not allowed("evil.pypi.org", ALLOW)  # exact entries don't cover subdomains
    assert not allowed("pypi.org.evil.com", ALLOW)
    assert not allowed("notpythonhosted.org", ALLOW)


def test_ip_literals_never_pass():
    assert not allowed("1.1.1.1", parse_allow("1.1.1.1"))
    assert not allowed("[::1]", ALLOW)
    assert not allowed("", ALLOW)


def test_request_lines():
    assert target("CONNECT pypi.org:443 HTTP/1.1") == ("CONNECT", "pypi.org", 443)
    assert target("CONNECT [::1]:443 HTTP/1.1") == ("CONNECT", "::1", 443)
    assert target("GET http://example.com/ HTTP/1.1") == ("GET", "http://example.com/", 0)
    assert target("CONNECT pypi.org HTTP/1.1") is None
    assert target("garbage") is None
