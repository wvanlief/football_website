"""The suite runs offline: conftest's no_network guard blocks real hosts (issue #40)."""
import socket
import urllib.request

import pytest


def test_a_real_host_is_refused_before_any_connection():
    with pytest.raises(OSError, match="tests must not use the network"):
        urllib.request.urlopen("http://api.clubelo.com/2026-01-01", timeout=5)


def test_a_literal_address_is_refused_too():
    with pytest.raises(OSError, match="tests must not use the network"):
        socket.create_connection(("192.0.2.1", 80), timeout=5)


def test_localhost_still_resolves():
    assert socket.getaddrinfo("localhost", 80)
