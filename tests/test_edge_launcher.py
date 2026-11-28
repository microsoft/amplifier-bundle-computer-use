from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from amplifier_module_tool_computer_use import edge_launcher, shared_transport
from amplifier_module_tool_computer_use.edge_media import FixtureUnavailable
from amplifier_module_tool_computer_use.ssh_transport import SshConnectError


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/media",
        "file:///tmp/q",
        "http://user@localhost/",
        "http://localhost/\n",
    ],
)
def test_only_local_fixture_urls(url):
    with pytest.raises(ValueError):
        edge_launcher.fixture_url(url)


def test_generic_transport_cannot_share_edge_fixture():
    key = ("ssh", "edge-test-host", None)
    fixture = shared_transport.acquire_shared_transport(
        key, Mock, edge_media_url="http://localhost/test"
    )
    try:
        with pytest.raises(SshConnectError):
            shared_transport.acquire_shared_transport(key, Mock)
    finally:
        fixture.close()


def test_target_launch_yields_and_pins_first_window(tmp_path, monkeypatch):
    import amplifier_module_tool_computer_use as package

    backend = Mock()
    backend.presence_idle_ms.return_value = 12
    launcher = edge_launcher.EdgeLauncher("http://localhost/test", backend)
    app = Mock(pid=492)
    app.poll.return_value = None
    create = Mock(return_value=app)
    windows = [object()]
    ax = SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: pid,
        AXUIElementCopyAttributeValue=lambda *args: (0, windows),
    )
    monkeypatch.setattr(package, "macos_accessibility", ax, raising=False)
    monkeypatch.setattr(edge_launcher, "EdgeApplication", create)
    monkeypatch.setattr(edge_launcher.tempfile, "mkdtemp", lambda **kw: str(tmp_path))
    fixture = Mock()
    fixture.foreground.return_value = False
    bind = Mock(return_value=fixture)
    monkeypatch.setattr(edge_launcher, "MacEdgeFixture", bind)
    assert launcher() is None
    create.assert_not_called()
    backend.presence_idle_ms.return_value = 6000
    assert launcher() is None
    create.assert_called_once()
    (tmp_path / "SingletonLock").symlink_to("machine-492")
    assert launcher() is None
    fixture.foreground.return_value = True
    result = launcher()
    assert result["process"] is app and result["window"] is fixture
    assert result["companion_tab_title"] == "Edge media companion"
    bind.assert_called_once()
    windows[0] = object()
    with pytest.raises(FixtureUnavailable, match="window changed"):
        launcher()
    (tmp_path / "SingletonLock").unlink()
    with pytest.raises(FixtureUnavailable):
        result["check_binding"]()
    launcher.close()
    app.app.terminate.assert_not_called()
    assert Path(launcher.profile).is_dir()


def test_activity_does_not_consume_the_window_startup_timeout(monkeypatch):
    import amplifier_module_tool_computer_use as package

    monkeypatch.setattr(package, "macos_accessibility", Mock(), raising=False)
    clock = Mock(return_value=1)
    monkeypatch.setattr(edge_launcher, "time", SimpleNamespace(monotonic=clock))
    backend = Mock()
    backend.presence_idle_ms.return_value = 6000
    launcher = edge_launcher.EdgeLauncher("http://localhost/test", backend)
    launcher.process = Mock()
    launcher.process.poll.return_value = None
    monkeypatch.setattr(launcher, "owns_profile", lambda: False)
    assert launcher() is None
    clock.return_value = 12
    backend.presence_idle_ms.return_value = 10
    assert launcher() is None
    clock.return_value = 180
    backend.presence_idle_ms.return_value = 6000
    assert launcher() is None
    clock.return_value = 241
    with pytest.raises(FixtureUnavailable, match="one idle minute"):
        launcher()
