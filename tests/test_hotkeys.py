"""Windows hotkeys: shortcuts.conf bindings as RegisterHotKey combinations,
the agent that holds them, and the AutoHotkey script written from them --
the keys, the switcher, and the cards `rcm cards` gives it.

The parsing and the install/agent logic are tested everywhere, against a
fake platform. RealWindowsHotkeys runs only on Windows and uses the real
RegisterHotKey, a real (never shown) window and the real Run key -- under a
window class and a registry value of its own, so an installed agent is left
alone, and with combinations nothing uses (Ctrl+Alt+Shift+Win+F22/F23).
RealAutoHotkey runs only where AutoHotkey v2 is installed: it has the real
one load the script, and looks for a running script that holds no key.
Run from the repository root:  python -m unittest discover -s tests
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))
if "rcm" in sys.modules:
    rcm = sys.modules["rcm"]
else:
    _loader = importlib.machinery.SourceFileLoader("rcm", str(BIN / "rcm"))
    _spec = importlib.util.spec_from_loader("rcm", _loader)
    rcm = importlib.util.module_from_spec(_spec)
    sys.modules["rcm"] = rcm
    _loader.exec_module(rcm)

import rcm_platform  # noqa: E402
from rcm_platform import (MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN,  # noqa: E402
                          binding_to_hotkey)

US_LAYOUT = {"`": 0xC0, "-": 0xBD, "ò": 0xC0}.get


class BindingToHotkey(unittest.TestCase):
    def test_a_letter_with_the_windows_key(self):
        self.assertEqual(binding_to_hotkey("<Super>r"), (MOD_WIN, 0x52))

    def test_every_modifier_and_a_digit(self):
        self.assertEqual(binding_to_hotkey("<Ctrl><Alt><Shift><Super>1"),
                         (MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_WIN, 0x31))

    def test_modifier_spellings_gtk_writes_and_people_type(self):
        for spelling in ("<Primary>", "<Control>", "<Ctrl>", "<ctrl>", "<Ctl>"):
            self.assertEqual(binding_to_hotkey(spelling + "k"),
                             (MOD_CONTROL, 0x4B), spelling)
        self.assertEqual(binding_to_hotkey("<Mod1>k"), (MOD_ALT, 0x4B))

    def test_named_keys(self):
        self.assertEqual(binding_to_hotkey("<Alt>Return"), (MOD_ALT, 0x0D))
        self.assertEqual(binding_to_hotkey("<Super>KP_3"), (MOD_WIN, 0x63))
        self.assertEqual(binding_to_hotkey("<Primary>Page_Down"),
                         (MOD_CONTROL, 0x22))
        self.assertEqual(binding_to_hotkey("<Super>F12"), (MOD_WIN, 0x7B))
        self.assertEqual(binding_to_hotkey("<Super>F13"), (MOD_WIN, 0x7C))
        self.assertEqual(binding_to_hotkey("<Super>F24"), (MOD_WIN, 0x87))

    def test_a_function_key_needs_nothing_held(self):
        self.assertEqual(binding_to_hotkey("F9"), (0, 0x78))
        self.assertEqual(binding_to_hotkey("<Shift>Pause"), (MOD_SHIFT, 0x13))

    def test_punctuation_is_asked_of_the_keyboard_layout(self):
        self.assertEqual(binding_to_hotkey("<Super>grave", US_LAYOUT),
                         (MOD_WIN, 0xC0))
        self.assertEqual(binding_to_hotkey("<Super>minus", US_LAYOUT),
                         (MOD_WIN, 0xBD))
        asked = []
        binding_to_hotkey("<Super>grave", lambda c: asked.append(c) or 0x99)
        self.assertEqual(asked, ["`"])

    def test_a_character_written_as_itself(self):
        self.assertEqual(binding_to_hotkey("<Super>ò", US_LAYOUT),
                         (MOD_WIN, 0xC0))

    def test_a_key_the_layout_does_not_have(self):
        with self.assertRaisesRegex(ValueError, "no 'grave' key"):
            binding_to_hotkey("<Super>grave", lambda char: 0)
        with self.assertRaisesRegex(ValueError, "no 'grave' key"):
            binding_to_hotkey("<Super>grave")           # no layout to ask
        with self.assertRaisesRegex(ValueError, "no 'NoSuchKey' key"):
            binding_to_hotkey("<Super>NoSuchKey", US_LAYOUT)

    def test_only_modifiers(self):
        with self.assertRaisesRegex(ValueError, "names no key"):
            binding_to_hotkey("<Super><Alt>")

    def test_a_modifier_windows_does_not_have(self):
        with self.assertRaisesRegex(ValueError, "no <Hyper> key"):
            binding_to_hotkey("<Hyper>r")

    def test_a_key_that_types_needs_ctrl_alt_or_win(self):
        # What the capture button stored on Windows before it could see the
        # Windows key: Win+R arrived as a bare "r".
        for binding in ("r", "<Shift>r", "1", "Return", "<Shift>Tab", "space"):
            with self.assertRaisesRegex(ValueError, "needs Ctrl, Alt or Win",
                                        msg=binding):
                binding_to_hotkey(binding)


class FakeWindows:
    """The hotkey half of WindowsNative, recording what it is asked."""
    name = "windows"
    system_shortcuts = True
    hotkey_agent = True
    shortcut_host = "Windows"
    super_name = "Win"

    def __init__(self):
        self.calls = []
        self.taken = set()          # combinations another program holds
        self.running = False        # an agent of ours
        self.stops = True
        self.starts = True
        self.presses = []           # what hotkey_agent_run fires
        self.acted = threading.Event()
        self.scripts = set()        # the script files AutoHotkey is running
        self.ahk = r"C:\ahk\AutoHotkey64.exe"       # "" where it is not installed
        self.at_logon = None

    def hotkey_for(self, binding):
        return binding_to_hotkey(binding, US_LAYOUT)

    def hotkey_free(self, mods, vk):
        self.calls.append(("free", mods, vk))
        return (mods, vk) not in self.taken

    def hotkey_agent_running(self):
        return self.running

    def hotkey_agent_owns(self, mods, vk):
        return (mods, vk) not in self.taken if self.running else None

    def hotkey_agent_stop(self):
        self.calls.append(("stop",))
        if self.stops:
            self.running = False
        return self.stops

    def hotkey_autostart(self, argv):
        self.calls.append(("autostart", argv))
        self.at_logon = argv

    def hotkey_autostart_command(self):
        return self.command_line(self.at_logon) if self.at_logon else ""

    def autohotkey(self):
        return self.ahk

    def spawn_detached(self, argv, env=None):
        self.calls.append(("spawn", argv))
        if argv[-1] == "agent":
            self.running = self.starts
        elif self.starts:
            self.scripts.add(Path(argv[-1]))

    def hotkey_agent_run(self, combos, fired):
        self.calls.append(("run", combos))
        for index in self.presses:
            fired(index)
        if self.presses:
            self.acted.wait(5)
        return True

    def notify(self, message):
        self.calls.append(("notify", message))

    def script_running(self, script):
        return script in self.scripts

    def command_line(self, argv):
        return subprocess.list2cmdline(argv)


class WithShortcutsConf(unittest.TestCase):
    CONF = ""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        conf = Path(self.folder.name) / "shortcuts.conf"
        conf.write_text(self.CONF, encoding="utf-8")
        self.script = Path(self.folder.name) / "rcm-shortcuts.ahk"
        self.windows = FakeWindows()
        for name, value in (("SHORTCUTS", conf), ("PLATFORM", self.windows),
                            ("AHK_SCRIPT", self.script)):
            patch = mock.patch.object(rcm, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def names(self, kind):
        return [call for call in self.windows.calls if call[0] == kind]


class ShortcutActions(WithShortcutsConf):
    CONF = """\
[global]
focus = <Ctrl><Alt><Super>r
next =
prev = <Ctrl><Alt><Super>q

[sessions]
Plant/Line 1 = <Ctrl><Alt><Super>1
Plant/Unbound =
workspace:Night shift = <Ctrl><Alt><Super>n
"""

    def test_one_action_per_bound_key_in_file_order(self):
        self.assertEqual(rcm.shortcut_actions(), [
            ("rcm-focus", "rcm: raise the manager", ["focus"],
             "<Ctrl><Alt><Super>r"),
            ("rcm-prev", "rcm: previous active session", ["prev"],
             "<Ctrl><Alt><Super>q"),
            ("rcm-goto-plant-line-1", "rcm: Plant/Line 1",
             ["goto", "Plant/Line 1"], "<Ctrl><Alt><Super>1"),
            ("rcm-workspace-night-shift", "rcm: workspace Night shift",
             ["workspace", "Night shift"], "<Ctrl><Alt><Super>n"),
        ])

    def test_specs_are_the_same_actions_as_command_lines(self):
        me = str((BIN / "rcm").resolve())
        self.assertEqual([spec[2] for spec in rcm.shortcut_specs()], [
            f"{me} focus", f"{me} prev", f"{me} goto 'Plant/Line 1'",
            f"{me} workspace 'Night shift'"])
        self.assertEqual([(s[0], s[1], s[3]) for s in rcm.shortcut_specs()],
                         [(a[0], a[1], a[3]) for a in rcm.shortcut_actions()])

    def test_labels_name_the_windows_key(self):
        self.assertEqual(rcm.binding_label("<Ctrl><Alt><Super>r"),
                         "Ctrl+Alt+Win+R")
        self.assertEqual(rcm.binding_label("<Primary><Super>grave"),
                         "Ctrl+Win+grave")
        self.assertEqual(rcm.binding_label(""), "")


class HotkeyPlan(WithShortcutsConf):
    CONF = """\
[global]
focus = <Ctrl><Alt><Super>r
next = r
prev = <Primary><Alt><Super>R

[sessions]
Plant/A = <Hyper>a
Plant/B = <Super>grave
"""

    def test_what_can_be_held_and_what_cannot(self):
        plan, problems = rcm.hotkey_plan()
        self.assertEqual(plan, [
            (["focus"], "<Ctrl><Alt><Super>r",
             (MOD_CONTROL | MOD_ALT | MOD_WIN, 0x52)),
            (["goto", "Plant/B"], "<Super>grave", (MOD_WIN, 0xC0)),
        ])
        self.assertEqual(problems, [
            "R (rcm: next active session) cannot be a shortcut: it needs "
            "Ctrl, Alt or Win -- alone it would take the key from every program",
            "Ctrl+Alt+Win+R is bound twice: rcm: raise the manager keeps it, "
            "rcm: previous active session does not get it",
            "Hyper+A (rcm: Plant/A) cannot be a shortcut: Windows has no "
            "<Hyper> key",
        ])


class AgentInstall(WithShortcutsConf):
    CONF = """\
[global]
focus = <Ctrl><Alt><Super>r
next = <Super>w
prev = <Ctrl><Alt><Super>q
"""
    FOCUS, NEXT, PREV = ((MOD_CONTROL | MOD_ALT | MOD_WIN, 0x52), (MOD_WIN, 0x57),
                         (MOD_CONTROL | MOD_ALT | MOD_WIN, 0x51))

    def test_the_old_agent_stops_before_anything_is_checked(self):
        self.windows.running = True
        rcm.shortcuts_install()
        kinds = [call[0] for call in self.windows.calls]
        self.assertEqual(kinds, ["stop", "free", "free", "free",
                                 "autostart", "spawn"])

    def test_all_free_starts_the_agent_now_and_at_logon(self):
        self.assertEqual(rcm.shortcuts_install(), (3, []))
        self.assertEqual(self.names("autostart"), [("autostart", rcm.agent_argv())])
        self.assertEqual(self.names("spawn"), [("spawn", rcm.agent_argv())])
        self.assertEqual(rcm.agent_argv()[-1], "agent")
        self.assertTrue(rcm.shortcuts_installed())

    def test_a_combination_windows_keeps_is_a_warning_not_a_failure(self):
        self.windows.taken = {self.NEXT}
        count, warnings = rcm.shortcuts_install()
        self.assertEqual(count, 2)
        self.assertEqual(warnings, [
            "Win+W is taken by Windows or another program -- pick another "
            "combination"])
        self.assertEqual(len(self.names("spawn")), 1)

    def test_nothing_to_hold_means_nothing_runs(self):
        self.windows.taken = {self.FOCUS, self.NEXT, self.PREV}
        count, warnings = rcm.shortcuts_install()
        self.assertEqual((count, len(warnings)), (0, 3))
        self.assertEqual(self.names("autostart"), [("autostart", None)])
        self.assertEqual(self.names("spawn"), [])
        self.assertFalse(rcm.shortcuts_installed())

    def test_an_agent_that_will_not_stop_is_said_not_stacked(self):
        self.windows.running, self.windows.stops = True, False
        with self.assertRaisesRegex(rcm.PlatformError, "did not stop"):
            rcm.shortcuts_install()
        self.assertEqual(self.names("spawn"), [])

    def test_an_agent_that_does_not_come_up_is_reported(self):
        self.windows.starts = False
        count, warnings = rcm.agent_install(wait_seconds=0.2)
        self.assertEqual(count, 0)
        self.assertIn("the hotkey agent did not start", warnings[-1])

    def test_remove_stops_it_and_its_start_at_logon(self):
        self.windows.running = True
        self.windows.taken = {self.NEXT}
        self.assertEqual(rcm.shortcuts_remove(), 2)     # the two it held
        self.assertFalse(self.windows.running)
        self.assertEqual(self.names("autostart"), [("autostart", None)])

    def test_no_autohotkey_script_appears_unasked(self):
        rcm.shortcuts_install()
        rcm.shortcuts_remove()
        self.assertFalse(self.script.exists())

    def test_install_writes_an_existing_autohotkey_script_again(self):
        self.script.write_text("; an older set of keys\n", encoding="utf-8")
        rcm.shortcuts_install()
        written = self.script.read_text(encoding="utf-8")
        self.assertIn("*vk52::Rcm(0xb, ", written)
        self.assertIn("*vk57::SwitchSession(0x8, 1)", written)
        self.assertNotIn("an older set", written)

    def test_with_the_script_autohotkey_holds_the_keys_and_no_agent_runs(self):
        # Win+W is the shell's, and no agent can hold it; a hook takes it.
        self.script.write_text("", encoding="utf-8")
        self.windows.running = True
        self.windows.taken = {self.FOCUS, self.NEXT, self.PREV}
        self.assertEqual(rcm.shortcuts_install(), (3, []))
        self.assertFalse(self.windows.running)
        started = [self.windows.ahk, str(self.script)]
        self.assertEqual(self.windows.calls, [
            ("stop",), ("autostart", started), ("spawn", started)])
        self.assertEqual(rcm.ahk_keys_held(self.script), 3)

    def test_with_the_script_autohotkey_is_started_on_it_now_and_at_logon(self):
        # Left to its owner to start, it ran until the PC restarted: after
        # that nothing held the keys over a viewer, and nothing said so.
        self.script.write_text("", encoding="utf-8")
        self.assertEqual(rcm.shortcuts_install(), (3, []))
        self.assertEqual(self.windows.scripts, {self.script})
        self.assertEqual(self.windows.at_logon,
                         [self.windows.ahk, str(self.script)])
        self.assertTrue(rcm.shortcuts_installed())
        # Running already, it reloads by itself: it is not started twice.
        self.windows.calls.clear()
        self.assertEqual(rcm.shortcuts_install(), (3, []))
        self.assertEqual(self.names("spawn"), [])
        self.assertEqual(self.windows.at_logon,
                         [self.windows.ahk, str(self.script)])

    def test_with_the_script_and_no_autohotkey_it_is_said(self):
        self.script.write_text("", encoding="utf-8")
        self.windows.ahk = ""
        self.windows.at_logon = rcm.agent_argv()        # from before the script
        count, warnings = rcm.shortcuts_install()
        self.assertEqual(count, 3)
        self.assertEqual(warnings, [
            f"AutoHotkey v2 was not found: start {self.script} with it "
            "yourself, now and at every logon"])
        self.assertEqual(self.names("spawn"), [])
        self.assertIsNone(self.windows.at_logon)        # no agent beside it
        self.assertFalse(rcm.shortcuts_installed())

    def test_with_the_script_an_autohotkey_that_does_not_come_up_is_reported(self):
        self.script.write_text("", encoding="utf-8")
        self.windows.starts = False
        count, warnings = rcm.agent_install(wait_seconds=0.2)
        self.assertEqual(count, 3)
        self.assertEqual(len(warnings), 1)
        self.assertIn("AutoHotkey did not start the script -- run `", warnings[0])
        self.assertIn(f"{self.script}` to see why", warnings[0])

    def test_with_the_script_and_no_key_bound_nothing_is_started(self):
        self.script.write_text("", encoding="utf-8")
        rcm.SHORTCUTS.write_text("[global]\nfocus =\n", encoding="utf-8")
        self.windows.at_logon = [self.windows.ahk, str(self.script)]
        self.assertEqual(rcm.shortcuts_install(), (0, []))
        self.assertEqual(self.names("spawn"), [])
        self.assertIsNone(self.windows.at_logon)

    def test_with_the_script_installed_means_autohotkey_is_running_it(self):
        self.script.write_text("", encoding="utf-8")
        self.windows.starts = False
        rcm.agent_install(wait_seconds=0.2)
        self.windows.running = True             # an agent is beside the point
        self.assertFalse(rcm.shortcuts_installed())
        self.windows.scripts = {self.script}
        self.assertTrue(rcm.shortcuts_installed())
        rcm.shortcuts_remove()                  # still running, holding none
        self.assertFalse(rcm.shortcuts_installed())
        self.assertIsNone(self.windows.at_logon)

    def test_with_the_script_install_and_list_speak_of_autohotkey(self):
        self.script.write_text("", encoding="utf-8")
        said = io.StringIO()
        with contextlib.redirect_stdout(said), \
                mock.patch.object(rcm, "run_gsettings", lambda *args: ""):
            self.assertEqual(rcm.main(["shortcuts", "install"]), 0)
            self.assertEqual(rcm.main(["shortcuts", "list"]), 0)
            # A key changed in shortcuts.conf and not yet written to the script.
            rcm.SHORTCUTS.write_text(self.CONF.replace("<Super>w", "<Alt>w"),
                                     encoding="utf-8")
            self.assertEqual(rcm.main(["shortcuts", "list"]), 0)
            # And AutoHotkey ended from its tray icon.
            self.windows.scripts = set()
            self.assertEqual(rcm.main(["shortcuts", "list"]), 0)
        said = said.getvalue()
        self.assertIn(f"3 shortcut(s) written to {self.script}, which holds them "
                      "in place of the hotkey agent", said)
        self.assertIn("AutoHotkey is running it and reloads it by itself; it "
                      "starts at every logon", said)
        self.assertEqual(said.count("[in the AutoHotkey script]"), 7)
        self.assertEqual(said.count("[not in the AutoHotkey script: "), 2)
        logon = subprocess.list2cmdline([self.windows.ahk, str(self.script)])
        self.assertEqual(said.count(f"AutoHotkey script: {self.script}; running; "
                                    f"at logon: {logon}"), 2)
        self.assertEqual(said.count(
            f"AutoHotkey script: {self.script}; not running -- `rcm shortcuts "
            f"install` starts it; at logon: {logon}"), 1)
        self.assertNotIn("hotkey agent:", said)

    def test_with_the_script_an_install_that_cannot_start_it_says_so(self):
        self.script.write_text("", encoding="utf-8")
        self.windows.ahk = ""
        said = io.StringIO()
        with contextlib.redirect_stdout(said), \
                mock.patch.object(rcm, "run_gsettings", lambda *args: ""):
            self.assertEqual(rcm.main(["shortcuts", "install"]), 0)
            self.assertEqual(rcm.main(["shortcuts", "list"]), 0)
        said = said.getvalue()
        self.assertIn("  warning: AutoHotkey v2 was not found: start ", said)
        self.assertIn("AutoHotkey is not running it: start the file", said)
        self.assertIn(f"AutoHotkey script: {self.script}; not running -- `rcm "
                      "shortcuts install` starts it; at logon: not started", said)

    def test_remove_leaves_the_script_holding_no_keys(self):
        rcm.write_ahk_script()
        self.assertEqual(rcm.shortcuts_remove(), 3)
        written = self.script.read_text(encoding="utf-8")
        self.assertEqual(rcm.ahk_keys_held(self.script), 0)
        self.assertNotIn("#HotIf Switcher.up", written)
        self.assertIn("; No keys: they were removed with `rcm shortcuts remove`.",
                      written)


class AutoHotkeyScript(WithShortcutsConf):
    CONF = """\
[global]
focus = <Ctrl><Alt><Super>r
next = <Alt>w
prev = q

[sessions]
Plant/Line 1 = <Shift><Alt>F5
Plant/It's `odd` ; 100% = <Super>grave
workspace:Night shift = <Ctrl><Alt>n
"""

    def lines(self, keys=True):
        return rcm.ahk_script(keys)[0].splitlines()

    def command(self, *arguments):
        return subprocess.list2cmdline(rcm.quiet_argv() + list(arguments))

    @staticmethod
    def hotkeys_in(text):
        return [line for line in text.splitlines()
                if line.startswith(("#HotIf", "*"))]

    def hotkeys(self):
        return self.hotkeys_in(rcm.ahk_script()[0])

    def test_one_hotkey_per_key_by_virtual_key_under_its_modifiers(self):
        self.assertEqual(self.hotkeys()[9:], [
            "#HotIf Held(0xb)",
            f"*vk52::Rcm(0xb, '{self.command('focus')}')"
            "    ; Ctrl+Alt+Win+R  rcm: raise the manager",
            "#HotIf Held(0x1)",
            "*vk57::SwitchSession(0x1, 1)    ; Alt+W  rcm: next active session",
            "#HotIf Held(0x5)",
            f"*vk74::Rcm(0x5, '{self.command('goto', 'Plant/Line 1')}')"
            "    ; Shift+Alt+F5  rcm: Plant/Line 1",
            "#HotIf Held(0x8)",
            "*vkC0::Rcm(0x8, '"
            + self.command("goto", "Plant/It's `odd` ; 100%")
            .replace("`", "``").replace("'", "`'").replace(";", "`;")
            + "')    ; Win+grave  rcm: Plant/It's `odd` ; 100%",
            "#HotIf Held(0x3)",
            f"*vk4E::Rcm(0x3, '{self.command('workspace', 'Night shift')}')"
            "    ; Ctrl+Alt+N  rcm: workspace Night shift",
            "#HotIf",
        ])

    def test_with_the_cards_up_the_keys_move_the_choice_first(self):
        # Above every other hotkey: AutoHotkey takes the first that applies.
        self.assertEqual(self.hotkeys()[:9], [
            "#HotIf Switcher.up",
            "*vk57::Step(1)",
            "*vk09::Step(HeldNow() & 4 ? -1 : 1)    ; Tab, back with Shift",
            "*Right::Step(1)",
            "*Down::Step(1)",
            "*Left::Step(-1)",
            "*Up::Step(-1)",
            "*vk0D::Commit()    ; Enter",
            "*vk1B::Cancel()    ; Escape",
        ])

    def test_the_keys_autohotkey_takes_only_by_name_are_named(self):
        # Measured with the real one: `*vk27::` is the number pad's 6 with
        # NumLock off, and the arrow key went past it. So did Delete and Home.
        rcm.SHORTCUTS.write_text(
            "[global]\nnext = <Ctrl><Alt>Right\nprev = <Ctrl><Alt>Left\n"
            "[sessions]\nPlant/Line 1 = <Ctrl><Alt>Delete\n"
            "Plant/Line 2 = <Ctrl><Alt>Page_Down\n", encoding="utf-8")
        self.assertEqual([line.split("::")[0] for line in self.hotkeys()
                          if line.startswith("*")],
                         ["*Right", "*Left", "*vk09", "*Down", "*Up", "*vk0D", "*vk1B",
                          "*Right", "*Left", "*Delete", "*PgDn"])
        self.assertEqual(rcm.ahk_key(0x2D), "Insert")
        self.assertEqual(rcm.ahk_key(0x41), "vk41")
        rcm.write_ahk_script()
        self.assertEqual(rcm.ahk_keys_held(self.script), 4)

    def test_next_and_previous_on_one_key_go_by_what_is_held(self):
        rcm.SHORTCUTS.write_text("[global]\nnext = <Ctrl><Alt>Tab\n"
                                 "prev = <Ctrl><Alt><Shift>Tab\n", encoding="utf-8")
        hotkeys = self.hotkeys()
        self.assertEqual(hotkeys[:2], ["#HotIf Switcher.up",
                                       "*vk09::Step(Held(0x7) ? -1 : 1)"])
        # One hotkey per key and condition, or AutoHotkey refuses the script.
        self.assertEqual(len([line for line in hotkeys if line.startswith("*vk09::")]), 3)
        self.assertNotIn("; Tab, back with Shift", "\n".join(hotkeys))
        self.assertIn("FOOTER := 'Tab next · Tab previous · Tab and the arrows move"
                      " · Enter switches · Esc cancels · click a card to pick it'",
                      self.lines())

    def test_what_cannot_be_a_key_is_named_not_dropped(self):
        text, count, problems = rcm.ahk_script()
        self.assertEqual(count, 5)
        self.assertEqual(len(problems), 1)
        self.assertIn("; left out: Q (rcm: previous active session) cannot be a "
                      "shortcut: it needs Ctrl, Alt or Win", text)

    def test_a_key_starts_rcm_and_talks_to_no_agent(self):
        lines = self.lines()
        start = lines.index("Rcm(modifiers, command) {")
        self.assertEqual(lines[start:start + 15], [
            "Rcm(modifiers, command) {",
            "    Took(command)",
            "    Blank(modifiers)",
            "    Cancel()",
            "    Start(command)",
            "}",
            "",
            "Start(command) {",
            "    try {",
            "        Run(command)",
            "        return",
            "    }",
            '    Say("rcm did not start:`n" command)',
            "}",
            "",
        ])
        self.assertNotIn("SendMessage", "\n".join(lines))
        self.assertNotIn("rcm-hotkey-agent", "\n".join(lines))

    def test_the_switcher_asks_rcm_for_its_cards(self):
        lines = self.lines()
        self.assertIn(f"RCM_CARDS := '{self.command('cards')}'", lines)
        self.assertIn("FOOTER := 'W next · Tab and the arrows move · Enter switches"
                      " · Esc cancels · click a card to pick it'", lines)
        self.assertIn("""        Run(RCM_CARDS ' "' Switcher.file '"', , "Hide", &asked)""",
                      lines)
        # A live session's window comes forward from the script itself.
        go = lines.index("Go(card) {")
        self.assertEqual(lines[go + 1:go + 6], [
            "    if card.live && card.window && WinExist(card.window) {",
            "        try WinActivate(card.window)",
            "        return",
            "    }",
            "    Start(card.command)",
        ])

    def test_it_is_a_hook_script_that_stays_first_and_reloads_itself(self):
        lines = self.lines()
        for needed in ("#Requires AutoHotkey v2.0", "#SingleInstance Force",
                       "#UseHook", "DetectHiddenWindows true",
                       "SetTimer(ReloadWhenRewritten, 2000)",
                       "    SetTimer(StayFirst, -150)",
                       "    SetTimer(StayFirstLate, -700)",
                       '    return DllCall("GetAsyncKeyState", "Int", key, "Short") < 0'):
            self.assertIn(needed, lines)
        # Put back in, but never with a window of the script itself in front:
        # measured, a hook installed then is not called (see ahk_script).
        again = lines.index("StayFirst() {")
        self.assertEqual([line for line in lines[again + 1:again + 10]
                          if not line.lstrip().startswith(";")],
                         ["    Mods.again := A_TickCount",
                          '    if !WinActive("ahk_pid " ProcessExist())',
                          "        InstallKeybdHook(true, true)",
                          "}"])
        # Statements run from the top: none may sit below the first hotkey.
        first_hotkey = next(i for i, line in enumerate(lines) if line.startswith("#HotIf"))
        calls = ("ListenToHook()", "ListenToKeyboard()", "TraceWanted()")
        self.assertLess(max(i for i, line in enumerate(lines)
                            if line in calls or line.startswith((
                                "SetTimer(", "DllCall(", "DetectHidden", "RCM_CARDS :=",
                                "FOOTER :=", "Switcher :=", "MODIFIER :=", "HOOK_KEYS :=",
                                "BOUND :=", "Mods :=", "Trace :=", "A_MaxHotkeys"))),
                        first_hotkey)
        for call in calls:
            self.assertIn(call, lines[:first_hotkey])

    def test_the_modifiers_are_followed_by_the_script_not_asked_of_windows(self):
        # Over a viewer that swallows Alt, Windows says Alt is up: see the
        # real AutoHotkey's test below for what the script makes of them.
        lines = self.lines()
        for needed in ("ListenToHook()", "ListenToKeyboard()",
                       '    watch := InputHook("V L0")      '
                       "; V: every key goes on its way; L0: nothing typed is collected",
                       '    watch.KeyOpt("{LShift}{RShift}{LCtrl}{RCtrl}{LAlt}{RAlt}{LWin}{RWin}", "N")',
                       "        OnMessage(0xFF, KeyboardSaid)",
                       "    return bits = modifiers",
                       "    return (HeldNow() & modifiers) != 0",
                       "BOUND := Map(0x52, 'R', 0x57, 'W', 0x74, 'F5', 0xc0, 'grave', 0x4e, 'N')"):
            self.assertIn(needed, lines)
        held = lines.index("Held(modifiers) {")
        self.assertEqual(lines[held + 1], "    bits := HeldNow()")
        self.assertIn("BOUND := Map()", rcm.ahk_script(keys=False)[0].splitlines())

    def test_what_it_saw_goes_to_a_file_only_while_that_file_exists(self):
        lines = self.lines()
        for needed in ("Trace := {file: A_ScriptDir '\\rcm-shortcuts.trace', on: false}",
                       "TraceWanted()", "SetTimer(TraceWanted, 2000)",
                       '    try wanted := FileExist(Trace.file) != "" '
                       "&& FileGetSize(Trace.file) < 1000000"):
            self.assertIn(needed, lines)
        # Of a key that is not a modifier nothing is looked at unless it is on,
        # and then only a bound one.
        guard = lines.index("    if !Trace.on || !BOUND.Has(vk)")
        self.assertEqual(lines[guard + 1], "        return")

    def test_strings_are_quoted_for_autohotkey(self):
        self.assertEqual(rcm.ahk_quote("plain"), "'plain'")
        self.assertEqual(rcm.ahk_quote("it's"), "'it`'s'")
        self.assertEqual(rcm.ahk_quote("a `b`"), "'a ``b``'")
        # After a space a semicolon starts a comment, even inside quotes.
        self.assertEqual(rcm.ahk_quote("Line 1 ; spare"), "'Line 1 `; spare'")

    def test_holding_no_keys(self):
        text, count, problems = rcm.ahk_script(keys=False)
        self.assertEqual((count, problems), (0, []))
        self.assertEqual(self.hotkeys_in(text), ["#HotIf"])
        self.assertIn("Rcm(modifiers, command) {", text)

    def test_the_command_writes_the_file_whole(self):
        elsewhere = Path(self.folder.name) / "mine.ahk"
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(rcm.main(["shortcuts", "ahk"]), 0)
            self.assertEqual(rcm.main(["shortcuts", "ahk", str(elsewhere)]), 0)
        self.assertIn("5 shortcut(s) written to", said.getvalue())
        self.assertIn("warning: Q (rcm: previous active session) cannot be",
                      said.getvalue())
        # Only the file in its usual place follows the keys afterwards, and
        # only it takes them over from the agent: rcm starts AutoHotkey on
        # that one, now and at logon.
        self.assertEqual(said.getvalue().count("is written again when the keys change"), 1)
        self.assertEqual(said.getvalue().count("the hotkey agent is not used"), 1)
        self.assertEqual(said.getvalue().count(
            "AutoHotkey is running it and reloads it by itself; it starts at "
            "every logon"), 1)
        started = [self.windows.ahk, str(self.script)]
        self.assertEqual(self.windows.calls, [
            ("stop",), ("autostart", started), ("spawn", started)])
        self.assertEqual(self.script.read_text(encoding="utf-8"), rcm.ahk_script()[0])
        self.assertEqual(elsewhere.read_text(encoding="utf-8"), rcm.ahk_script()[0])
        self.assertEqual(sorted(p.name for p in Path(self.folder.name).iterdir()),
                         ["mine.ahk", "rcm-shortcuts.ahk", "shortcuts.conf"])

    def test_where_the_desktop_runs_the_keys_there_is_no_script(self):
        self.windows.hotkey_agent = False
        self.windows.shortcut_host = "Cinnamon"
        with self.assertRaisesRegex(rcm.PlatformError, "AutoHotkey script is for Windows"):
            rcm.main(["shortcuts", "ahk"])
        self.assertFalse(self.script.exists())


class SwitcherCards(WithShortcutsConf):
    CONF = """\
[global]
next = <Alt>w

[sessions]
Plant/Line 1 = <Ctrl><Alt>1
Plant/Line 2 = <Ctrl><Alt>2
Plant/Gone = <Ctrl><Alt>9
workspace:Night = <Ctrl><Alt>n
"""

    def setUp(self):
        super().setUp()
        from types import SimpleNamespace as Of
        self.line2 = rcm.Session("RDP", "Plant/Line 2", "10.0.0.2", 4202, "66310")
        self.loose = rcm.Session("Radmin", "Loose", "10.0.0.9", 4209, "70000")
        windowless = rcm.Session("Radmin", "Plant/Line 3", "10.0.0.3", 4203, "")
        saved = {"Plant/Line 1": Of(default_protocol="radmin"),
                 "Plant/Line 2": Of(default_protocol="rdp"),
                 "Loose": Of(default_protocol="radmin")}
        protocols = {"rdp": Of(label="RDP", color="#2b6cb0"),
                     "radmin": Of(label="Radmin", color="teal")}
        for name, value in (("sessions", lambda: [self.line2, windowless, self.loose]),
                            ("find", saved.get), ("load_protocols", lambda: protocols)):
            patch = mock.patch.object(rcm, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def goto(self, sel):
        return subprocess.list2cmdline(rcm.quiet_argv() + ["goto", sel])

    def test_live_sessions_then_the_connections_with_a_key_not_running(self):
        # No window: nothing to switch to. No such connection: nothing to
        # connect. A workspace's key opens a set, not a card.
        self.assertEqual(rcm.switcher_entries(), [
            ("live", self.line2), ("live", self.loose),
            ("target", "Plant/Line 1", "<Ctrl><Alt>1")])

    def test_a_card_says_what_to_draw_and_where_to_go(self):
        self.assertEqual(rcm.switcher_cards(), [
            ("live", "Plant/Line 2", "RDP", "2B6CB0", "10.0.0.2", "Ctrl+Alt+2",
             "66310", self.goto("Plant/Line 2")),
            # A colour AutoHotkey could not take as RRGGBB, and no key.
            ("live", "Loose", "Radmin", "5A6470", "10.0.0.9", "", "70000",
             self.goto("Loose")),
            ("target", "Plant/Line 1", "Radmin", "5A6470", "", "Ctrl+Alt+1", "",
             self.goto("Plant/Line 1")),
        ])

    def test_a_line_per_card_with_tabs_between(self):
        self.assertEqual([line.split("\t") for line in rcm.cards_text().splitlines()],
                         [list(card) for card in rcm.switcher_cards()])
        # Nothing inside a field may read as the end of it, or of the card.
        self.loose.host = "10.0.0.9\tspare\r\nroom"
        self.assertEqual(rcm.cards_text().splitlines()[1].split("\t")[4],
                         "10.0.0.9 spare room")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(rcm.main(["cards"]), 0)
        self.assertEqual(said.getvalue(), rcm.cards_text())

    def test_to_a_file_it_is_written_whole(self):
        dest = Path(self.folder.name) / "cards.tsv"
        self.assertEqual(rcm.main(["cards", str(dest)]), 0)
        self.assertEqual(dest.read_bytes().decode("utf-8"), rcm.cards_text())
        self.assertFalse(dest.with_name("cards.tsv.tmp").exists())

    def test_a_script_reading_the_file_is_told_why_there_are_no_cards(self):
        dest = Path(self.folder.name) / "cards.tsv"
        with mock.patch.object(rcm, "switcher_cards",
                               side_effect=RuntimeError("protocols.conf:\n bad line 3")):
            self.assertEqual(rcm.main(["cards", str(dest)]), 1)
        self.assertEqual(dest.read_bytes(), b"error\tprotocols.conf: bad line 3\n")

    def test_where_rcm_shows_the_cards_itself_there_is_no_such_command(self):
        self.windows.hotkey_agent = False
        with self.assertRaisesRegex(rcm.PlatformError, "rcm next"):
            rcm.main(["cards"])


class AgentActsOnPresses(WithShortcutsConf):
    CONF = """\
[global]
focus = <Ctrl><Alt><Super>r

[sessions]
Plant/Line 1 = <Ctrl><Alt><Super>1
workspace:Night = <Ctrl><Alt><Super>n
"""

    def run_agent(self, presses, main):
        """Fire `presses` (indexes into the plan) at an agent whose commands
        are `main`; returns once the last one has been acted on."""
        self.windows.presses = presses
        remaining = [len(presses)]
        refreshed = []

        def counted(argv):
            try:
                return main(argv)
            finally:
                remaining[0] -= 1
                if not remaining[0]:
                    # After this command's own notify, if it has one.
                    threading.Timer(0.1, self.windows.acted.set).start()

        with mock.patch.object(rcm, "main", counted), \
                mock.patch.object(rcm, "conns_cached",
                                  lambda refresh=False: refreshed.append(refresh)):
            self.assertEqual(rcm.run_hotkey_agent(), 0)
        return refreshed

    def test_it_holds_every_combination_in_the_plan(self):
        self.run_agent([], lambda argv: 0)
        held = MOD_CONTROL | MOD_ALT | MOD_WIN
        self.assertEqual(self.names("run"),
                         [("run", [(held, 0x52), (held, 0x31), (held, 0x4E)])])

    def test_a_press_runs_its_command_on_fresh_connections(self):
        ran = []
        refreshed = self.run_agent([1, 0, 2, 1], lambda argv: ran.append(argv) or 0)
        self.assertEqual(ran, [["goto", "Plant/Line 1"], ["focus"],
                               ["workspace", "Night"], ["goto", "Plant/Line 1"]])
        self.assertEqual(refreshed, [True] * 4)
        self.assertEqual(self.names("notify"), [])

    def test_a_command_that_fails_says_why_in_a_notification(self):
        def main(argv):
            print("rcm: no workspace named Night", file=sys.stderr)
            return 1
        self.run_agent([2], main)
        self.assertEqual(self.names("notify"),
                         [("notify", "rcm: no workspace named Night")])

    def test_a_command_that_raises_does_not_end_the_agent(self):
        ran = []

        def main(argv):
            ran.append(argv)
            if argv == ["focus"]:
                raise RuntimeError("no display")
            return 0
        self.run_agent([0, 1], main)
        self.assertEqual(ran, [["focus"], ["goto", "Plant/Line 1"]])
        self.assertEqual(self.names("notify"), [("notify", "focus: no display")])

    def test_a_second_agent_steps_aside(self):
        self.windows.hotkey_agent_run = lambda combos, fired: False
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            self.assertEqual(rcm.run_hotkey_agent(), 1)
        self.assertIn("already running", said.getvalue())


class DefaultShortcuts(unittest.TestCase):
    def bindings(self):
        lines = rcm.DEFAULT_CONFIGS["shortcuts.conf"].splitlines()
        return [line.split("=", 1)[1].strip() for line in lines
                if "=" in line and not line.startswith("#")]

    def test_every_default_is_a_combination_windows_understands(self):
        self.assertEqual(len(self.bindings()), 3)
        for binding in self.bindings():
            binding_to_hotkey(binding)

    @unittest.skipUnless(sys.platform == "win32", "the Windows defaults")
    def test_on_windows_none_is_a_bare_win_letter(self):
        # Win+R, Win+W and Win+Q belong to the shell: RegisterHotKey says 1409.
        for binding in self.bindings():
            mods, _vk = binding_to_hotkey(binding)
            self.assertTrue(mods & (MOD_CONTROL | MOD_ALT | MOD_SHIFT), binding)
        self.assertIn("On Windows <Super> is the Windows key",
                      rcm.DEFAULT_CONFIGS["shortcuts.conf"])


@unittest.skipUnless(sys.platform == "win32", "RegisterHotKey is Windows'")
class RealWindowsHotkeys(unittest.TestCase):
    EVERYTHING = MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_WIN
    F22, F23 = (EVERYTHING, 0x85), (EVERYTHING, 0x86)

    def setUp(self):
        self.windows = rcm_platform.WindowsNative()
        self.windows._AGENT_CLASS = f"rcm-hotkey-agent-test-{os.getpid()}"
        self.windows._RUN_VALUE = f"rcm-hotkey-test-{os.getpid()}"
        self.fired = []
        self.agent = None
        self.addCleanup(self.stop_agent)

    def start_agent(self, combos):
        self.agent = threading.Thread(
            target=self.windows.hotkey_agent_run,
            args=(combos, self.fired.append), daemon=True)
        self.agent.start()
        deadline = time.time() + 5
        while not self.windows.hotkey_agent_running():
            self.assertLess(time.time(), deadline, "the agent never came up")
            time.sleep(0.01)
        # Its window exists before its keys are registered; a query waits
        # for the loop, which starts after them.
        self.windows.hotkey_agent_owns(0, 0)

    def stop_agent(self):
        if self.agent:
            self.assertTrue(self.windows.hotkey_agent_stop())
            self.agent.join(5)
            self.agent = None

    def test_a_held_combination_is_taken_and_free_again_after(self):
        self.assertTrue(self.windows.hotkey_free(*self.F22))
        self.start_agent([self.F22])
        self.assertFalse(self.windows.hotkey_free(*self.F22))
        self.assertIs(self.windows.hotkey_agent_owns(*self.F22), True)
        self.assertIs(self.windows.hotkey_agent_owns(*self.F23), False)
        self.stop_agent()
        self.assertFalse(self.windows.hotkey_agent_running())
        self.assertTrue(self.windows.hotkey_free(*self.F22))
        self.assertIsNone(self.windows.hotkey_agent_owns(*self.F22))

    def test_a_combination_someone_else_holds_is_refused_not_fatal(self):
        w32 = self.windows._win32()
        self.assertTrue(w32.user32.RegisterHotKey(None, 7, *self.F22))
        self.addCleanup(w32.user32.UnregisterHotKey, None, 7)
        self.start_agent([self.F22, self.F23])
        self.assertIs(self.windows.hotkey_agent_owns(*self.F22), False)
        self.assertIs(self.windows.hotkey_agent_owns(*self.F23), True)

    def test_a_hotkey_message_reaches_the_callback_with_its_index(self):
        self.start_agent([self.F22, self.F23])
        w32 = self.windows._win32()
        hwnd = w32.agent_window(self.windows._AGENT_CLASS)
        w32.user32.PostMessageW(hwnd, w32.WM_HOTKEY, 1, 0)
        w32.user32.PostMessageW(hwnd, w32.WM_HOTKEY, 0, 0)
        # Posted messages wait their turn; a query (sent) would overtake them.
        deadline = time.time() + 5
        while len(self.fired) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.fired, [1, 0])

    def test_a_command_line_is_spelled_for_windows(self):
        self.assertEqual(
            self.windows.command_line(["C:/hub/Network Hub.exe", "goto", "Plant/Line 1"]),
            r'"C:\hub\Network Hub.exe" goto "Plant/Line 1"')

    def test_only_one_agent_runs(self):
        self.start_agent([self.F22])
        self.assertFalse(self.windows.hotkey_agent_run([self.F23], print))

    def test_stopping_with_no_agent_is_already_done(self):
        self.assertTrue(self.windows.hotkey_agent_stop())

    def test_the_layout_names_a_key_for_a_letter_it_types(self):
        self.assertEqual(self.windows.hotkey_for("<Ctrl><Alt><Super>r"),
                         (MOD_CONTROL | MOD_ALT | MOD_WIN, 0x52))
        self.assertEqual(self.windows._win32().vk_for_char("a"), 0x41)
        self.assertEqual(self.windows._win32().vk_for_char("\U0001F600"), 0)

    def test_a_captured_key_is_named_by_the_key_not_what_it_types(self):
        self.assertEqual(self.windows.captured_key(0x52), "r")
        self.assertEqual(self.windows.captured_key(0x31), "1")
        self.assertEqual(self.windows.captured_key(0x78), "")       # F9
        self.assertEqual(self.windows.super_keycodes, (0x5B, 0x5C))
        self.assertEqual(rcm_platform.LinuxX11().captured_key(0x52), "")
        self.assertEqual(rcm_platform.LinuxX11.super_keycodes, ())

    def test_start_at_logon_is_written_read_back_and_removed(self):
        self.addCleanup(self.windows.hotkey_autostart, None)
        self.assertEqual(self.windows.hotkey_autostart_command(), "")
        self.windows.hotkey_autostart([r"C:\Program Files\x\pythonw.exe",
                                       r"C:\hub\bin\rcm", "agent"])
        self.assertEqual(self.windows.hotkey_autostart_command(),
                         r'"C:\Program Files\x\pythonw.exe" C:\hub\bin\rcm agent')
        # MSYS2's Python, started from its shell, spells paths with "/".
        self.windows.hotkey_autostart(["C:/msys64/bin/pythonw.exe",
                                       "C:/hub/bin/rcm", "agent"])
        self.assertEqual(self.windows.hotkey_autostart_command(),
                         r"C:\msys64\bin\pythonw.exe C:\hub\bin\rcm agent")
        self.windows.hotkey_autostart(None)
        self.assertEqual(self.windows.hotkey_autostart_command(), "")
        self.windows.hotkey_autostart(None)             # twice is not an error

    def test_autohotkey_is_looked_for_where_it_installs_itself(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        program = Path(folder.name) / "AutoHotkey64.exe"
        program.write_bytes(b"")
        with mock.patch.object(rcm_platform.shutil, "which", lambda name: None), \
                mock.patch.dict(os.environ, {"RCM_TEST_PROGRAMS": folder.name}):
            self.windows._AUTOHOTKEY = (r"%RCM_TEST_NOWHERE%\AutoHotkey64.exe",
                                        r"%RCM_TEST_PROGRAMS%\AutoHotkey32.exe",
                                        r"%RCM_TEST_PROGRAMS%\AutoHotkey64.exe")
            self.assertEqual(self.windows.autohotkey(), str(program))
            self.windows._AUTOHOTKEY = self.windows._AUTOHOTKEY[:2]
            self.assertEqual(self.windows.autohotkey(), "")
        # On the path, as the Store edition's alias is, it is found first.
        with mock.patch.object(rcm_platform.shutil, "which",
                               lambda name: str(program) if name == "AutoHotkeyV2.exe" else None):
            self.assertEqual(self.windows.autohotkey(), str(program))


# The AutoHotkey v2 program on this PC, as rcm finds it to start the script.
AUTOHOTKEY = (rcm_platform.WindowsNative().autohotkey()
              if sys.platform == "win32" else "")


@unittest.skipUnless(AUTOHOTKEY, "AutoHotkey v2 is not installed")
class RealAutoHotkey(WithShortcutsConf):
    """What only AutoHotkey can say. That it loads the script: comparing
    text passed one that a semicolon in a connection's name had cut in two.
    And what a running script looks like from outside."""
    CONF = """\
[global]
focus = <Ctrl><Alt><Super>r
next = <Ctrl><Alt>Tab
prev = <Ctrl><Alt><Shift>Tab

[sessions]
Plant/Line 1 = <Shift><Alt>F5
Plant/It's `odd` ; 100% = <Super>grave
Plant/Line 2 = <Ctrl><Alt>Page_Down
workspace:Night shift = <Ctrl><Alt>n
"""

    def load(self, text):
        """(exit code, what it said) of AutoHotkey reading text as a script,
        which runs none of it."""
        script = Path(self.folder.name) / "checked.ahk"
        script.write_text(text, encoding="utf-8")
        done = subprocess.run([AUTOHOTKEY, "/ErrorStdOut=UTF-8", "/Validate",
                               str(script)], capture_output=True, timeout=60)
        return done.returncode, done.stderr.decode("utf-8", "replace")

    def test_it_loads_the_script_with_keys_and_without(self):
        for keys in (True, False):
            self.assertEqual(self.load(rcm.ahk_script(keys)[0]), (0, ""))

    def test_and_refuses_one_that_is_broken(self):
        # Or the test above would pass whatever was written.
        code, said = self.load(rcm.ahk_script()[0] + "\nStep(1\n")
        self.assertNotEqual(code, 0)
        self.assertIn("checked.ahk", said)

    def test_it_counts_the_modifiers_it_was_told_of(self):
        """The script's own account of what is held, run by AutoHotkey with
        no hook and no key sent: the functions, told of keys going down and
        up as its hook and the keyboard would tell it."""
        folder = Path(self.folder.name)
        script, said = folder / "counts.ahk", folder / "said.txt"
        script.write_text(
            "#Requires AutoHotkey v2.0\n#NoTrayIcon\n" + rcm.AHK_STATE
            + "BOUND := Map()\nSwitcher := {up: false}\nRCM_CARDS := ''\nFOOTER := ''\n"
            + r"""
Out(name, value) {
    FileAppend(name "=" value "`n", A_ScriptDir "\said.txt", "UTF-8-RAW")
}
; Asked with Windows not believed about any modifier (as about one seen
; let go), so that whoever is typing while the test runs changes nothing.
Ask(what, modifiers := 0) {
    for bit in [1, 2, 4, 8]
        Mods.gone[bit] := true
    return what = "now" ? HeldNow() : what = "held" ? Held(modifiers) : StillHeld(modifiers)
}
ModDown("LAlt", "our hook")
Out("alt down", Ask("now"))
ModDown("RCtrl", "the keyboard")
Out("and ctrl", Ask("now"))
ModUp("LAlt", "the keyboard")              ; either may say it was let go
Out("alt up", Ask("now"))
Out("exactly ctrl", Ask("held", 2) " " Ask("held", 3) " " Ask("held", 0))
Out("still", Ask("still", 2) " " Ask("still", 5))
ModUp("RCtrl", "our hook")
Out("none", Ask("now"))
; Both Shifts: one let go leaves it held.
ModDown("LShift", "our hook"), ModDown("RShift", "our hook"), ModUp("LShift", "our hook")
Out("one shift left", Ask("now"))
ModUp("RShift", "our hook")
; Forgotten 30 s after the last word of it.
Mods.held["LWin"] := A_TickCount - 31000
Out("old", Ask("now") " " Mods.held.Has("LWin"))
; And, held since before another window came forward, 2 s after that.
Mods.held["LWin"] := A_TickCount - 5000, Mods.front := A_TickCount - 1000
Out("just switched", Ask("now"))
Mods.front := A_TickCount - 3000
Out("switched a while ago", Ask("now"))
; AltGr is Ctrl and Alt, where the layout has one.
ModDown("RAlt", "the keyboard")
Out("right alt", (Ask("now") = (LayoutHasAltGr() ? 3 : 1)) " " (Mods.held.Has("AltGr") = LayoutHasAltGr()))
ModUp("RAlt", "the keyboard")
Out("right alt up", Ask("now"))
; The Ctrl that Windows adds to AltGr is the left one to the hook and the
; right one to the keyboard: it was seen, and no hook is put back in.
ModDown("LCtrl", "our hook"), ModDown("RCtrl", "the keyboard")
again := Mods.again
HookSaw("RCtrl", A_TickCount)
Out("altgr's ctrl was seen", Mods.again = again)
ModUp("LCtrl", "our hook"), ModUp("RCtrl", "the keyboard")
; The trace: nothing without its file, a line with it.
Trace.file := A_ScriptDir "\trace.txt"
TraceWanted()
ModDown("LAlt", "our hook"), ModUp("LAlt", "our hook")
Out("untraced", Trace.on " " (FileExist(Trace.file) != ""))
FileAppend("", Trace.file)
TraceWanted()
ModDown("LAlt", "our hook"), ModDown("LAlt", "our hook"), ModUp("LAlt", "our hook")
Ask("held", 1)                              ; nothing held: nothing to say
ModDown("LShift", "the keyboard")
Ask("held", 1)
"""
            + "ExitApp\n" + rcm.AHK_FUNCTIONS, encoding="utf-8")
        done = subprocess.run([AUTOHOTKEY, "/ErrorStdOut=UTF-8", str(script)],
                              capture_output=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr.decode("utf-8", "replace")),
                         (0, ""))
        self.assertEqual(said.read_text(encoding="utf-8").splitlines(), [
            "alt down=1", "and ctrl=3", "alt up=2", "exactly ctrl=1 0 0",
            "still=1 0", "none=0", "one shift left=4", "old=0 0",
            "just switched=8", "switched a while ago=0", "right alt=1 1",
            "right alt up=0", "altgr's ctrl was seen=1", "untraced=0 0"])
        # Twice down is the key repeating, and nothing held is nothing to say.
        traced = [line.split("  ")[1] for line in
                  (folder / "trace.txt").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(traced, [
            "tracing: the keyboard's raw input is refused",     # never asked for here
            "LAlt down, by our hook", "LAlt up, by our hook",
            "LShift down, by the keyboard",
            "a bound key with Shift held: it wants Alt, so it is not taken"])

    def test_a_running_script_is_found_by_its_file(self):
        windows = rcm_platform.WindowsNative()
        folder = Path(self.folder.name)
        script, other, stop = folder / "idle.ahk", folder / "other.ahk", folder / "stop"
        # Holds no key and has no hook: it waits for the file, or 30 s.
        script.write_text(
            "#Requires AutoHotkey v2.0\n#NoTrayIcon\nPersistent\n"
            "Started := A_TickCount\n"
            "SetTimer(Leave, 50)\n"
            "Leave() {\n"
            '    if FileExist(A_ScriptDir "\\stop") || A_TickCount - Started > 30000\n'
            "        ExitApp\n"
            "}\n", encoding="utf-8")
        other.write_text("", encoding="utf-8")
        self.assertFalse(windows.script_running(script))
        running = subprocess.Popen([AUTOHOTKEY, str(script)])
        self.addCleanup(running.wait, 30)
        self.addCleanup(stop.write_text, "", encoding="utf-8")
        deadline = time.time() + 15
        while not windows.script_running(script):
            self.assertLess(time.time(), deadline, "AutoHotkey never came up")
            time.sleep(0.05)
        self.assertFalse(windows.script_running(other))
        # However the file is spelled.
        self.assertTrue(windows.script_running(str(script).upper()))
        stop.write_text("", encoding="utf-8")
        while windows.script_running(script):
            self.assertLess(time.time(), deadline + 15, "it never left")
            time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
