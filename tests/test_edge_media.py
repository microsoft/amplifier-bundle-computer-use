"""The recipient is an element in the fixture, never the foreground window."""

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from amplifier_module_tool_computer_use.edge_media import (
    EdgeMediaRun,
    FixtureUnavailable,
    MacEdgeFixture,
    UncertainDelivery,
)
from amplifier_module_tool_computer_use.episode import Episode, EpisodeError


class Fixture:
    def __init__(self):
        self.focus = "fixture"
        self.idle = 20
        self.received = []
        self.sampled = threading.Event()
        self.before_press = lambda: None

    def idle_seconds(self):
        self.sampled.set()
        return self.idle

    def foreground(self):
        return self.focus == "fixture"

    def locate(self, control):
        return "fixture", control

    def press(self, recipient):
        self.before_press()
        self.received.append(recipient)


class EdgeRunTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.identity = {"target": "mac", "owner": "fixture", "generation": "one"}
        indicator = Mock()
        indicator.start.return_value = indicator.update.return_value = (
            indicator.status.return_value
        ) = {"available": True, "ready": True, "healthy": True}
        self.episode = Episode("mac", lambda: indicator, lambda: True)
        self.episode.begin(self.identity)
        self.addCleanup(self.episode.close, self.identity)
        self.guard = Mock()
        self.run = EdgeMediaRun(
            self.episode, self.identity, self.guard, self.fixture, quiet_seconds=0.06
        )

    def test_user_input_during_lookup_yields_and_retries_after_idle(self):
        interrupted = threading.Event()
        original = self.fixture.locate

        def locate(control):
            if not interrupted.is_set():
                self.fixture.idle = 0
                interrupted.set()
            return original(control)

        self.fixture.locate = locate
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(self.run.press, "mute", timeout=3)
            self.assertTrue(interrupted.wait(1))
            time.sleep(0.15)
            self.assertFalse(work.done())
            self.assertEqual(self.fixture.received, [])
            self.fixture.idle = 10
            work.result(2)
        self.assertEqual(self.fixture.received, [("fixture", "mute")])

    def test_focus_changes_at_delivery_never_redirect_the_action(self):
        self.fixture.before_press = lambda: setattr(
            self.fixture, "focus", "other Edge window"
        )
        self.run.press("play")
        self.assertEqual(self.fixture.received, [("fixture", "play")])

    def test_other_window_is_left_in_front(self):
        self.fixture.focus = "other Edge window"
        with self.assertRaises(TimeoutError):
            self.run.press("mute", timeout=0.1)
        self.assertEqual(self.fixture.focus, "other Edge window")
        self.assertEqual(self.fixture.received, [])

    def test_stop_while_yielded_fences_future_attempts(self):
        self.fixture.idle = 0
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(self.run.press, "play")
            self.assertTrue(self.fixture.sampled.wait(1))
            self.episode.fence(self.identity)
            self.fixture.idle = 100
            with self.assertRaises(FixtureUnavailable):
                work.result(1)
        with self.assertRaises(EpisodeError):
            self.run.press("play")
        self.assertEqual(self.fixture.received, [])

    def test_old_halt_refuses_even_on_idle_mac(self):
        self.guard.side_effect = PermissionError("persisted halt")
        with self.assertRaises(PermissionError):
            self.run.press("mute")
        self.assertEqual(self.fixture.received, [])

    def test_window_replacement_retires_binding(self):
        self.fixture.foreground = Mock(side_effect=FixtureUnavailable("closed"))
        with self.assertRaises(FixtureUnavailable):
            self.run.press("mute")
        self.fixture.foreground = lambda: True
        with self.assertRaisesRegex(FixtureUnavailable, "retired"):
            self.run.press("mute")
        self.assertFalse(self.fixture.received)

    def test_unreadable_input_is_never_idle(self):
        self.fixture.idle = float("nan")
        with self.assertRaises(FixtureUnavailable):
            self.run.press("mute")
        self.assertFalse(self.fixture.received)

    def test_uncertain_toggle_is_not_replayed(self):
        def uncertain(recipient):
            self.fixture.received.append(recipient)
            raise UncertainDelivery("no acknowledgement")

        self.fixture.press = uncertain
        with self.assertRaises(UncertainDelivery):
            self.run.press("mute")
        with self.assertRaisesRegex(FixtureUnavailable, "retired"):
            self.run.press("mute")
        self.assertEqual(self.fixture.received, [("fixture", "mute")])

    def test_native_receiver_uses_retained_element(self):
        fixture = MacEdgeFixture.__new__(MacEdgeFixture)
        fixture._ax = Mock()
        fixture._ax.AXUIElementPerformAction.return_value = 0
        recipient = object()
        fixture.press((recipient, "AXPress"))
        fixture._ax.AXUIElementPerformAction.assert_called_once_with(
            recipient, "AXPress"
        )

    def test_unsupported_keyboard_gesture_has_no_fallback(self):
        fixture = MacEdgeFixture.__new__(MacEdgeFixture)
        with self.assertRaises(FixtureUnavailable):
            fixture.locate("keyboard zoom")


class BoundControlTests(unittest.TestCase):
    def setUp(self):
        self.nodes = {
            "app": {"AXWindows": ["owned", "other"], "AXFocusedWindow": "owned"},
            "document": {"AXWindow": "owned", "AXURL": "http://localhost:8432/test"},
            "group": {
                "AXWindow": "owned",
                "AXTabs": ["main", "companion"],
                "AXValue": "main",
            },
            "main": {"AXWindow": "owned", "AXValue": 1},
            "companion": {"AXWindow": "owned", "AXValue": 0},
        }
        fixture = MacEdgeFixture.__new__(MacEdgeFixture)
        fixture._attr = lambda node, key: self.nodes[node].get(key)
        fixture._root = "app"
        fixture._app = Mock()
        fixture._app.isActive.return_value = True
        fixture._process = Mock()
        fixture._process.poll.return_value = None
        fixture._window = "owned"
        fixture._document = "document"
        fixture._url = self.nodes["document"]["AXURL"]
        fixture._tabs = ("group", "main", "companion")
        fixture._ax = Mock()
        fixture._ax.AXUIElementCopyActionNames.return_value = (0, ["AXPress"])
        fixture._ax.AXUIElementPerformAction.return_value = 0
        self.fixture = fixture

    def test_tab_roundtrip_addresses_original_elements(self):
        self.assertTrue(self.fixture.foreground())
        self.fixture.press(self.fixture.locate("background_tab"))
        self.nodes["group"]["AXValue"] = "companion"
        self.assertTrue(self.fixture.foreground())
        self.fixture.press(self.fixture.locate("restore_tab"))
        recipients = [
            call.args
            for call in self.fixture._ax.AXUIElementPerformAction.call_args_list
        ]
        self.assertEqual(recipients, [("companion", "AXPress"), ("main", "AXPress")])

    def test_user_tab_in_fixture_window_yields_until_the_fixture_returns(self):
        group = self.nodes["group"]
        group["AXTabs"].append("user")
        self.nodes["user"] = {"AXWindow": "owned", "AXValue": 1}
        group["AXValue"] = "user"
        self.assertFalse(self.fixture.foreground())
        del group["AXValue"]
        # Two conflicting AX selection flags also mean the target is uncertain.
        self.assertFalse(self.fixture.foreground())
        self.nodes["user"]["AXValue"] = 0
        self.assertTrue(self.fixture.foreground())
        self.fixture._ax.AXUIElementPerformAction.assert_not_called()

    def test_closing_original_tab_while_away_ends_run(self):
        self.nodes["group"].update(
            AXValue="companion", AXTabs=["replacement", "companion"]
        )
        with self.assertRaises(FixtureUnavailable):
            self.fixture.foreground()

    def test_navigation_ends_run(self):
        self.nodes["document"]["AXURL"] = "http://localhost:8432/replacement"
        with self.assertRaises(FixtureUnavailable):
            self.fixture.foreground()

    def test_other_edge_window_with_same_process_is_ineligible(self):
        self.nodes["app"]["AXFocusedWindow"] = "other"
        self.assertFalse(self.fixture.foreground())

    def test_moved_tab_is_ineligible(self):
        self.nodes["companion"]["AXWindow"] = "other"
        with self.assertRaises(FixtureUnavailable):
            self.fixture.locate("background_tab")
