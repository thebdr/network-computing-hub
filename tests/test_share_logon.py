"""Share protocols: `share = c$` logs on to \\\\host\\c$ before the launcher runs.

Everything Windows would do is faked -- the logon, the port check, the
keyring, the spawn -- so these assert exactly what launch() asks for and in
which order. Run from the repository root:  python -m unittest discover -s tests
"""
import importlib.machinery
import importlib.util
import sys
import tempfile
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

PROTOCOLS = r"""
[protocol:cshare]
label = C$
port = 445
default = Explorer
launcher.Explorer = explorer '\\{host}\c$'
share = c$

[protocol:plain]
label = Plain
port = 445
default = Explorer
launcher.Explorer = explorer '\\{host}\c$'
"""


class ShareLogon(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        conf = Path(self.folder.name) / "protocols.conf"
        conf.write_text(PROTOCOLS, encoding="utf-8")
        self.calls = []
        self.answers = {"port": True, "creds": ("Production", "s3cret"),
                        "logon": ("\\\\10.0.0.9\\c$", True)}

        def logon(host, share, user, password):
            self.calls.append(("logon", host, share, user, password))
            if isinstance(self.answers["logon"], Exception):
                raise self.answers["logon"]
            return self.answers["logon"]

        def creds(sel, fallback_user="", proto=""):
            self.calls.append(("creds", sel, proto))
            return self.answers["creds"]

        def port(host, port, timeout=1.0):
            self.calls.append(("port", host, port))
            return self.answers["port"]

        patches = [
            mock.patch.object(rcm, "PROTOCOLS_FILE", conf),
            mock.patch.object(rcm.PLATFORM, "smb_connect", side_effect=logon),
            mock.patch.object(rcm, "creds_lookup", side_effect=creds),
            mock.patch.object(rcm, "probe_host", side_effect=port),
            mock.patch.object(rcm, "spawn_detached", side_effect=lambda argv, env=None:
                              self.calls.append(("spawn", list(argv)))),
            mock.patch.object(rcm, "log_event"),
            mock.patch.object(rcm, "learn_mac", return_value=""),
            mock.patch.object(rcm.shutil, "which", side_effect=lambda name: name),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.folder.cleanup)

    def conn(self, **extra):
        return rcm.Conn("FVT/TRIB", "bSorter", Path("/x/bSorter.rdp"),
                        host="10.0.0.9", extra=extra)

    def kinds(self):
        return [call[0] for call in self.calls]

    def test_logs_on_with_the_protocols_credentials_then_opens_explorer(self):
        result = rcm.launch(self.conn(), "cshare")
        self.assertEqual(self.kinds(), ["creds", "port", "logon", "spawn"])
        self.assertEqual(self.calls[0], ("creds", "FVT/TRIB/bSorter", "cshare"))
        self.assertEqual(self.calls[1], ("port", "10.0.0.9", 445))
        self.assertEqual(self.calls[2],
                         ("logon", "10.0.0.9", "c$", "Production", "s3cret"))
        self.assertEqual(self.calls[3], ("spawn", ["explorer", "\\\\10.0.0.9\\c$"]))
        self.assertTrue(result.endswith("(logged on to \\\\10.0.0.9\\c$ as Production)"),
                        result)

    def test_a_session_already_open_is_used_as_it_is(self):
        self.answers["logon"] = ("\\\\10.0.0.9\\c$", False)
        result = rcm.launch(self.conn(), "cshare")
        self.assertEqual(self.kinds(), ["creds", "port", "logon", "spawn"])
        self.assertTrue(result.endswith("(\\\\10.0.0.9\\c$ already open)"), result)

    def test_no_password_still_opens_explorer_and_says_so(self):
        self.answers["creds"] = ("Production", "")
        result = rcm.launch(self.conn(), "cshare")
        self.assertEqual(self.kinds(), ["creds", "port", "spawn"])
        self.assertIn("no password on its chain", result)

    def test_a_failed_logon_stops_the_launch(self):
        self.answers["logon"] = RuntimeError(
            "\\\\10.0.0.9\\c$: The user name or password is incorrect. (error 1326)")
        with self.assertRaises(RuntimeError) as caught:
            rcm.launch(self.conn(), "cshare")
        self.assertIn("error 1326", str(caught.exception))
        self.assertNotIn("spawn", self.kinds())

    def test_a_pc_that_does_not_answer_fails_fast_without_a_logon(self):
        self.answers["port"] = False
        with self.assertRaises(RuntimeError) as caught:
            rcm.launch(self.conn(), "cshare")
        self.assertIn("nothing answers on port 445", str(caught.exception))
        self.assertEqual(self.kinds(), ["creds", "port"])

    def test_a_via_gateway_cannot_carry_it(self):
        with self.assertRaises(RuntimeError) as caught:
            rcm.launch(self.conn(**{"rcm-via": "plant-gw"}), "cshare")
        self.assertIn("through via plant-gw", str(caught.exception))
        self.assertEqual(self.kinds(), [])

    def test_a_protocol_without_share_never_logs_on(self):
        rcm.launch(self.conn(), "plain")
        self.assertEqual(self.kinds(), ["spawn"])


class ShareKeyRoundTrip(unittest.TestCase):
    def test_share_survives_load_and_save(self):
        with tempfile.TemporaryDirectory() as folder:
            conf = Path(folder) / "protocols.conf"
            conf.write_text(PROTOCOLS, encoding="utf-8")
            with mock.patch.object(rcm, "PROTOCOLS_FILE", conf):
                protos = rcm.load_protocols()
                self.assertEqual(protos["cshare"].extras.get("share"), "c$")
                self.assertNotIn("share", protos["plain"].extras)
                rcm.save_protocols(protos)
                self.assertIn("\nshare = c$\n", conf.read_text(encoding="utf-8"))
                self.assertEqual(rcm.load_protocols()["cshare"].extras["share"], "c$")


if __name__ == "__main__":
    unittest.main()
