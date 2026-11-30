"""Windows hotkeys: shortcuts.conf bindings as RegisterHotKey combinations,
the agent that holds them, and the AutoHotkey script written from them.

The parsing and the install/agent logic are tested everywhere, against a
fake platform. The last class runs only on Windows and uses the real
RegisterHotKey, a real (never shown) window and the real Run key -- under a
window class and a registry value of its own, so an installed agent is left
alone, and with combinations nothing uses (Ctrl+Alt+Shift+Win+F22/F23).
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

    def spawn_detached(self, argv, env=None):
        self.calls.append(("spawn", argv))
        self.running = self.starts

    def hotkey_agent_run(self, combos, fired):
        self.calls.append(("run", combos))
        for index in self.presses:
            fired(index)
        if self.presses:
            self.acted.wait(5)
        return True

    def notify(self, message):
        self.calls.append(("notify", message))

    def hotkey_press_address(self):
        return "rcm-hotkey-agent", 0x8002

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
        self.assertIn("*vk52::Press(0xb0052, ", written)
        self.assertIn("*vk57::Press(0x80057, ", written)
        self.assertNotIn("an older set", written)

    def test_with_the_script_the_agent_runs_holding_nothing(self):
        # Win+W is the shell's; AutoHotkey's hook still gets it, and hands it over.
        self.script.write_text("", encoding="utf-8")
        self.windows.taken = {self.FOCUS, self.NEXT, self.PREV}
        count, warnings = rcm.shortcuts_install()
        self.assertEqual((count, len(warnings)), (0, 3))
        self.assertEqual(self.names("autostart"), [("autostart", rcm.agent_argv())])
        self.assertEqual(len(self.names("spawn")), 1)

    def test_remove_leaves_the_script_holding_no_keys(self):
        rcm.write_ahk_script()
        self.windows.running = True
        rcm.shortcuts_remove()
        written = self.script.read_text(encoding="utf-8")
        self.assertNotIn("::Press(", written)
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
        return subprocess.list2cmdline(rcm.agent_argv()[:-1] + list(arguments))

    def test_one_hotkey_per_key_by_virtual_key_under_its_modifiers(self):
        hotkeys = [line for line in self.lines()
                   if line.startswith(("#HotIf", "*vk"))]
        self.assertEqual(hotkeys, [
            "#HotIf Held(0xb)",
            f"*vk52::Press(0xb0052, '{self.command('focus')}')"
            "    ; Ctrl+Alt+Win+R  rcm: raise the manager",
            "#HotIf Held(0x1)",
            f"*vk57::Press(0x10057, '{self.command('next')}')"
            "    ; Alt+W  rcm: next active session",
            "#HotIf Held(0x5)",
            f"*vk74::Press(0x50074, '{self.command('goto', 'Plant/Line 1')}')"
            "    ; Shift+Alt+F5  rcm: Plant/Line 1",
            "#HotIf Held(0x8)",
            "*vkC0::Press(0x800c0, '"
            + self.command("goto", "Plant/It's `odd` ; 100%")
            .replace("`", "``").replace("'", "`'").replace(";", "`;")
            + "')    ; Win+grave  rcm: Plant/It's `odd` ; 100%",
            "#HotIf Held(0x3)",
            f"*vk4E::Press(0x3004e, '{self.command('workspace', 'Night shift')}')"
            "    ; Ctrl+Alt+N  rcm: workspace Night shift",
            "#HotIf",
        ])

    def test_what_cannot_be_a_key_is_named_not_dropped(self):
        text, count, problems = rcm.ahk_script()
        self.assertEqual(count, 5)
        self.assertEqual(len(problems), 1)
        self.assertIn("; left out: Q (rcm: previous active session) cannot be a "
                      "shortcut: it needs Ctrl, Alt or Win", text)

    def test_a_press_goes_to_the_agent_and_only_then_to_a_command(self):
        lines = self.lines()
        start = lines.index("Press(combination, command) {")
        self.assertEqual(lines[start:start + 12], [
            "Press(combination, command) {",
            "    ; Alt or Win let go with nothing typed opens the window's menu or the",
            "    ; Start menu, and the key itself never reaches Windows: type a blank.",
            "    if (combination >> 16) & 9",
            '        Send("{Blind}{vkE8}")',
            "    try {",
            "        if SendMessage(0x8002, combination, 0, , 'ahk_class rcm-hotkey-agent')",
            "            return",
            "    }",
            "    Run(command)",
            "}",
            "",
        ])

    def test_it_is_a_hook_script_that_stays_first_and_reloads_itself(self):
        lines = self.lines()
        for needed in ("#Requires AutoHotkey v2.0", "#SingleInstance Force",
                       "#UseHook", "DetectHiddenWindows true",
                       "SetTimer(ReloadWhenRewritten, 2000)",
                       "    SetTimer(StayFirst, -150)",
                       "    SetTimer(StayFirstLate, -700)",
                       "    InstallKeybdHook(true, true)",
                       '    return DllCall("GetAsyncKeyState", "Int", key, "Short") < 0'):
            self.assertIn(needed, lines)
        # Statements run from the top: none may sit below the first hotkey.
        first_hotkey = next(i for i, line in enumerate(lines) if line.startswith("#HotIf"))
        self.assertLess(max(i for i, line in enumerate(lines)
                            if line.startswith(("SetTimer(", "DllCall(", "DetectHidden"))),
                        first_hotkey)

    def test_strings_are_quoted_for_autohotkey(self):
        self.assertEqual(rcm.ahk_quote("plain"), "'plain'")
        self.assertEqual(rcm.ahk_quote("it's"), "'it`'s'")
        self.assertEqual(rcm.ahk_quote("a `b`"), "'a ``b``'")
        # After a space a semicolon starts a comment, even inside quotes.
        self.assertEqual(rcm.ahk_quote("Line 1 ; spare"), "'Line 1 `; spare'")

    def test_holding_no_keys(self):
        text, count, problems = rcm.ahk_script(keys=False)
        self.assertEqual((count, problems), (0, []))
        self.assertNotIn("::Press(", text)
        self.assertIn("Press(combination, command) {", text)

    def test_the_command_writes_the_file_whole(self):
        elsewhere = Path(self.folder.name) / "mine.ahk"
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(rcm.main(["shortcuts", "ahk"]), 0)
            self.assertEqual(rcm.main(["shortcuts", "ahk", str(elsewhere)]), 0)
        self.assertIn("5 shortcut(s) written to", said.getvalue())
        self.assertIn("warning: Q (rcm: previous active session) cannot be",
                      said.getvalue())
        # Only the file in its usual place follows the keys afterwards.
        self.assertEqual(said.getvalue().count("is written again when the keys change"), 1)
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

    def test_a_press_another_program_saw_first_counts_as_a_press(self):
        # AutoHotkey's hook, ahead of a viewer that would swallow the key.
        w32 = self.windows._win32()
        self.assertTrue(w32.user32.RegisterHotKey(None, 7, *self.F22))
        self.addCleanup(w32.user32.UnregisterHotKey, None, 7)
        self.start_agent([self.F22, self.F23])
        hwnd = w32.agent_window(self.windows._AGENT_CLASS)
        self.assertEqual(self.windows.hotkey_press_address(),
                         (self.windows._AGENT_CLASS, w32.WM_AGENT_PRESS))
        self.assertIs(w32.agent_ask(hwnd, w32.WM_AGENT_PRESS, *self.F23), True)
        # Windows refused the agent F22 (held above): it is still its key.
        self.assertIs(w32.agent_ask(hwnd, w32.WM_AGENT_PRESS, *self.F22), True)
        self.assertIs(w32.agent_ask(hwnd, w32.WM_AGENT_PRESS, MOD_ALT, 0x41), False)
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


if __name__ == "__main__":
    unittest.main()
