"""Keep the default pytest suite offline unless a test explicitly opts out."""

from __future__ import annotations

import socket
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def block_ip_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail fast on accidental DNS or IPv4/IPv6 connections in offline tests."""

    def blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("offline tests must not access the network")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket, "gethostbyname", blocked)
    monkeypatch.setattr(socket, "gethostbyname_ex", blocked)

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def connect(instance: socket.socket, address: Any) -> Any:
        if instance.family in (socket.AF_INET, socket.AF_INET6):
            blocked()
        return original_connect(instance, address)

    def connect_ex(instance: socket.socket, address: Any) -> Any:
        if instance.family in (socket.AF_INET, socket.AF_INET6):
            blocked()
        return original_connect_ex(instance, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
