"""Wiring tests for the real text service, imported the way PIME imports it.

Everything else in this directory tests ``core`` in isolation. This file covers
the layer above: it stages a throwaway ``<python>/input_methods/cips`` tree from
the repo, adds the upstream ``textService.py`` (kept in ``_pime/``, not in the
versioned tree) to ``sys.path`` and drives the callbacks that do not touch the
clipboard, the RPC channel or the injection queue.

The test is skipped off Windows -- the backend imports ``ctypes.WinDLL`` at
import time -- and when the read-only upstream copy is absent.
"""

from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
CIPS_DIR = REPO_ROOT / "src" / "input_methods" / "cips"
UPSTREAM_TEXT_SERVICE = REPO_ROOT / "_pime" / "python" / "textService.py"


class KeyEvent:
    """Minimal stand-in for ``textService.KeyEvent``."""

    def __init__(self, key_code, ctrl=True, alt=True, repeat=1):
        self.keyCode = key_code
        self.charCode = 0
        self.repeatCount = repeat
        self.keyStates = [0] * 256
        if ctrl:
            self.keyStates[0x11] = 0x80
        if alt:
            self.keyStates[0x12] = 0x80

    def isKeyDown(self, code):
        return bool(self.keyStates[code] & 0x80)


@unittest.skipUnless(os.name == "nt", "the backend imports ctypes.WinDLL at import time")
class ServiceWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not UPSTREAM_TEXT_SERVICE.is_file():
            raise unittest.SkipTest("_pime/ upstream reference copy is not present")
        cls.tmp = tempfile.mkdtemp(prefix="cips-service-test-")
        shutil.copy(UPSTREAM_TEXT_SERVICE, cls.tmp)
        methods = Path(cls.tmp) / "input_methods"
        methods.mkdir()
        (methods / "__init__.py").write_text("", encoding="utf-8")
        shutil.copytree(CIPS_DIR, methods / "cips")
        sys.path.insert(0, cls.tmp)
        cls.cips_ime = importlib.import_module("input_methods.cips.cips_ime")
        # Never append to the developer's real cips.log.
        cls.cips_ime._LOG_PATH = os.path.join(cls.tmp, "test-cips.log")

    @classmethod
    def tearDownClass(cls):
        try:
            sys.path.remove(cls.tmp)
        except ValueError:
            pass
        shutil.rmtree(cls.tmp, ignore_errors=True)
        for name in ["textService"] + [
            name for name in sys.modules if name == "input_methods" or name.startswith("input_methods.")
        ]:
            sys.modules.pop(name, None)

    def make_service(self, *, clipboard_enabled=False, store=None):
        cips_ime = self.cips_ime
        if store is None:
            settings_dir = self.enterContext(tempfile.TemporaryDirectory())
            store = cips_ime.UiSettingsStore(os.path.join(settings_dir, "settings.json"))
            if clipboard_enabled:
                store.update(clipboard_typing_enabled=True)

        class Client:
            isWindows8Above = True

        class UnavailableEngine:
            is_available = is_ready = False

            def ensure_started(self):
                return "unavailable"

        class Service(cips_ime.CipsTextService):
            def __init__(self):
                super().__init__(Client(), rime_engine=UnavailableEngine(),
                                 ui_settings=store, candidate_ui=False)
                self.toasts = []

            def showMessage(self, message, duration=3):
                self.toasts.append(message)
                super().showMessage(message, duration=duration)

        return Service()

    def activate(self, service):
        return service.handleRequest({"method": "onActivate", "isKeyboardOpen": True})

    def toggle_clipboard(self, service):
        return service.handleRequest({"method": "onCommand", "type": 0,
                                      "id": self.cips_ime.ID_TOGGLE_CLIPBOARD_TYPING})

    def test_module_exposes_the_configured_class(self):
        self.assertTrue(hasattr(self.cips_ime, "CipsTextService"))
        self.assertEqual(self.cips_ime._WIN32_ERROR, None)

    def test_activate_loads_profiles_and_requests_five_preserved_keys(self):
        service = self.make_service(clipboard_enabled=True)
        activation = self.activate(service)
        self.assertIsNotNone(service._profiles)
        self.assertGreaterEqual(len(service._profiles), 1)
        self.assertEqual(len(activation["addPreservedKey"]), 5)
        self.assertEqual({action for _, action in self.cips_ime._PRESERVED_KEYS.values()},
                         {"auto", "human", "fast", "otp", "replay"})

    def test_reactivation_does_not_duplicate_preserved_keys(self):
        service = self.make_service(clipboard_enabled=True)
        self.assertIn("addPreservedKey", self.activate(service))
        self.assertNotIn("addPreservedKey", self.activate(service))
        deactivation = service.handleRequest({"method": "onDeactivate"})
        self.assertEqual(len(deactivation["removePreservedKey"]), 5)
        self.assertIn("addPreservedKey", self.activate(service))

    def test_filter_claims_only_the_chords(self):
        service = self.make_service(clipboard_enabled=True)
        self.activate(service)
        for key_code in (0x56, 0x5A, 0x31, 0x32, 0x33):  # V Z 1 2 3
            with self.subTest(key_code=hex(key_code)):
                self.assertTrue(service.filterKeyDown(KeyEvent(key_code)))
        for key_code in (0x41, 0x1B):  # A, Escape while not typing
            with self.subTest(key_code=hex(key_code)):
                self.assertFalse(service.filterKeyDown(KeyEvent(key_code)))
        # The chord also needs both modifiers.
        self.assertFalse(service.filterKeyDown(KeyEvent(0x56, ctrl=True, alt=False)))
        self.assertFalse(service.filterKeyDown(KeyEvent(0x56, ctrl=False, alt=True)))

    def test_default_off_leaves_hotkeys_unclaimed_and_never_reads_clipboard(self):
        service = self.make_service()
        self.assertNotIn("addPreservedKey", self.activate(service))
        with patch.object(service, "_read_payload") as read, patch.object(
            service, "_start_typing"
        ) as start:
            for key_code, (guid, action) in self.cips_ime._PRESERVED_KEYS.items():
                with self.subTest(action=action):
                    event = KeyEvent(key_code)
                    self.assertFalse(service.filterKeyDown(event))
                    self.assertFalse(service.filterKeyUp(event))
                    self.assertFalse(service.onKeyDown(event))
                    self.assertFalse(service.onPreservedKey(guid))
                    service._dispatch(action)
            read.assert_not_called()
            start.assert_not_called()

    def test_menu_toggles_and_persists_without_a_rime_session(self):
        service = self.make_service()
        self.activate(service)
        clipboard_id = self.cips_ime.ID_TOGGLE_CLIPBOARD_TYPING
        off = next(item for item in service.onMenu("windows-mode-icon") if item["id"] == clipboard_id)
        self.assertIn("（关）", off["text"])
        self.assertFalse(off["checked"])
        self.assertEqual(len(self.toggle_clipboard(service)["addPreservedKey"]), 5)
        on = next(item for item in service.onMenu("settings") if item["id"] == clipboard_id)
        self.assertIn("（开）", on["text"])
        self.assertTrue(on["checked"])
        path = service._ui_settings.path
        self.assertTrue(self.cips_ime.UiSettingsStore(path).current.clipboard_typing_enabled)

        response = self.toggle_clipboard(service)
        self.assertNotIn("addPreservedKey", response)
        self.assertEqual(set(response["removePreservedKey"]), set(self.cips_ime._PRESERVED_ACTIONS))
        self.assertFalse(self.cips_ime.UiSettingsStore(path).current.clipboard_typing_enabled)

    def test_select_candidate_layout_without_a_rime_session(self):
        service = self.make_service()
        self.activate(service)
        cips_ime = self.cips_ime

        def select(command_id):
            return service.handleRequest({"method": "onCommand", "type": 0, "id": command_id})

        reply = select(cips_ime.ID_LAYOUT_VERTICAL)
        self.assertEqual(reply["customizeUI"]["candPerRow"], 1)
        self.assertEqual(service._rime_session_id, 0)
        path = service._ui_settings.path
        self.assertEqual(cips_ime.UiSettingsStore(path).current.candidate_layout, "vertical")

        with patch.object(service._ui_settings, "_save", side_effect=OSError("read only")):
            self.assertNotIn("customizeUI", select(cips_ime.ID_LAYOUT_HORIZONTAL))
        layout = next(item for item in service.onMenu("settings") if item["id"] == cips_ime.ID_TOGGLE_LAYOUT)
        self.assertEqual([item["checked"] for item in layout["submenu"]], [False, True])
        self.assertEqual(select(cips_ime.ID_LAYOUT_HORIZONTAL)["customizeUI"]["candPerRow"], 8)
        self.assertEqual(cips_ime.UiSettingsStore(path).current.candidate_layout, "horizontal")

    def test_disable_stops_other_client_workers_and_releases_stale_preserved_keys(self):
        first = self.make_service(clipboard_enabled=True)
        second = self.make_service(store=first._ui_settings)
        for service in (first, second):
            self.activate(service)
            service._stop_event = threading.Event()
            service._last_payload = ("old",)
        events = [first._stop_event, second._stop_event]
        self.toggle_clipboard(first)
        self.assertTrue(all(event.is_set() for event in events))
        self.assertIsNone(first._last_payload)
        self.assertIsNone(second._last_payload)

        # Even a stale TSF registration must pass through. The next RPC also
        # requests removal, without a disk reload when the poll is throttled.
        response = second.handleRequest({
            "method": "onPreservedKey", "guid": self.cips_ime._PRESERVED_KEY_GUIDS["auto"],
        })
        self.assertTrue(response["success"])
        self.assertFalse(response["return"])
        self.assertEqual(len(response["removePreservedKey"]), 5)

    def test_failed_save_does_not_enable_hotkeys(self):
        service = self.make_service()
        self.activate(service)
        with patch.object(service._ui_settings, "_save", side_effect=OSError("read only")):
            self.assertNotIn("addPreservedKey", self.toggle_clipboard(service))
        self.assertFalse(service._ui_settings.current.clipboard_typing_enabled)

    def test_preserved_key_guid_maps_to_its_action(self):
        service = self.make_service()
        service.onActivate()
        for key_code, (guid, action) in self.cips_ime._PRESERVED_KEYS.items():
            with self.subTest(action=action):
                self.assertEqual(self.cips_ime._PRESERVED_ACTIONS[guid], action)
                self.assertIs(self.cips_ime._HOTKEYS[key_code], action)

    def test_replay_without_a_previous_payload_is_log_only(self):
        service = self.make_service(clipboard_enabled=True)
        self.activate(service)
        replay_guid = self.cips_ime._PRESERVED_KEY_GUIDS["replay"]
        self.assertTrue(service.onPreservedKey(replay_guid))
        # No edit session on this path, so no toast may be queued.
        self.assertEqual(service.toasts, [])

    def test_unknown_preserved_key_is_not_claimed(self):
        service = self.make_service()
        service.onActivate()
        self.assertFalse(service.onPreservedKey("{00000000-0000-0000-0000-000000000000}"))

    def test_keyboard_status_is_tracked(self):
        service = self.make_service()
        service.onActivate()
        service.onKeyboardStatusChanged(False)
        self.assertFalse(service.keyboardOpen)
        service.onKeyboardStatusChanged(True)
        self.assertTrue(service.keyboardOpen)

    def test_log_file_was_written(self):
        service = self.make_service(clipboard_enabled=True)
        self.activate(service)
        log = Path(self.cips_ime._LOG_PATH)
        self.assertTrue(log.is_file())
        content = log.read_text(encoding="utf-8")
        self.assertIn("service created", content)
        self.assertIn("preserved keys requested: 5", content)


if __name__ == "__main__":
    unittest.main()
