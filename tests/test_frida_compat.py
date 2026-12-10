"""Pure Frida compatibility checks; no real Android or checkout."""
import importlib.util
import io
import lzma
import os
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

script = Path(__file__).resolve().parents[1] / "ultra0.py"
spec = importlib.util.spec_from_file_location("google_ai_original", script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FridaCompatibilityTests(unittest.TestCase):
    def test_pinned_host_is_not_reinstalled(self):
        with patch("importlib.metadata.version", return_value="16.5.9"), patch.object(mod.subprocess, "run") as run:
            mod.ensure_frida_client()
            run.assert_not_called()

    def test_frida_17_downgrades_and_restarts(self):
        with patch("importlib.metadata.version", return_value="17.27.0"), \
             patch.dict(os.environ, {"ULTRA0_FRIDA_REPAIR_ATTEMPTED": "0"}), \
             patch.object(mod.subprocess, "run", return_value=MagicMock(returncode=0)), \
             patch.object(mod.os, "execv", side_effect=RuntimeError("mock process restart")) as restart:
            with self.assertRaisesRegex(RuntimeError, "mock process restart"):
                mod.ensure_frida_client()
            restart.assert_called_once()

    def test_failed_install_explains_error(self):
        with patch("importlib.metadata.version", return_value="17.27.0"), \
             patch.dict(os.environ, {"ULTRA0_FRIDA_REPAIR_ATTEMPTED": "0"}), \
             patch.object(mod.subprocess, "run", return_value=MagicMock(returncode=1, stderr="network error")), \
             patch.object(mod.os, "execv") as restart:
            with self.assertRaisesRegex(RuntimeError, "network error"):
                mod.ensure_frida_client()
            restart.assert_not_called()

    def test_matching_server_is_kept(self):
        def shell(*args, **kwargs):
            command = args[-1]
            if "frida-agent" in command: return ""
            if "pidof frida-server" in command: return "4123"
            if "/proc/4123/cmdline" in command: return "frida-server -P -D "
            if "--version" in command: return "16.5.9"
            raise AssertionError(args)
        with patch.object(mod, "ensure_frida_client"), patch.object(mod, "sh", side_effect=shell) as adb:
            mod.ensure_frida_server()
            self.assertEqual(adb.call_count, 4)

    def test_server_running_with_preload_is_restarted(self):
        state = {"pid": "4123", "cmdline": "frida-server -D "}
        calls = []
        def shell(*args, **kwargs):
            command = args[-1]
            calls.append(command)
            if "frida-agent" in command: return ""
            if "pidof frida-server" in command: return state["pid"]
            if "/proc/4123/cmdline" in command: return state["cmdline"]
            if "/proc/[0-9]*" in command: return ""
            if "27042" in command: return ""
            if "--version" in command: return "16.5.9"
            if "[ -L" in command: return ""
            if command == "kill 4123": state["pid"] = ""; return ""
            if command == "id": return "uid=0(root)"
            if "nohup " in command:
                self.assertIn("-P", command)
                state["pid"] = "8200"
                return ""
            raise AssertionError(args)
        with patch.object(mod, "ensure_frida_client"), \
             patch.object(mod, "sh", side_effect=shell), \
             patch.object(mod.time, "sleep"):
            mod.ensure_frida_server()
        self.assertEqual(state["pid"], "8200")
        self.assertTrue(any(c == "kill 4123" for c in calls))

    def test_mismatched_running_server_is_replaced(self):
        state = {"pid": "4123", "version": "17.27.0", "pushed": False}
        calls = []
        def shell(*args, **kwargs):
            command = args[-1]
            calls.append(command)
            if "frida-agent" in command: return ""
            if "/proc/[0-9]*" in command: return ""
            if "pidof frida-server" in command: return state["pid"]
            if "27042" in command: return ""
            if "--version" in command: return state["version"]
            if "getprop ro.product.cpu.abi" in command: return "x86_64"
            if "[ -L" in command: return ""
            if "kill 4123" in command: state["pid"] = ""; return ""
            if args[0] == "push":
                state["pushed"] = True
                state["version"] = "16.5.9"
                return ""
            if command == "id": return "uid=0(root)"
            if "nohup " in command: state["pid"] = "8200"; return ""
            if "chmod 755" in command: return ""
            raise AssertionError(args)
        compressed = lzma.compress(b"test binary; do not execute")
        with patch.object(mod, "ensure_frida_client"), patch.object(mod, "sh", side_effect=shell), \
             patch.object(mod.time, "sleep"), patch("urllib.request.urlopen", return_value=io.BytesIO(compressed)):
            mod.ensure_frida_server()
        self.assertTrue(state["pushed"])
        self.assertEqual(state["pid"], "8200")
        self.assertTrue(any("kill 4123" in c for c in calls))

    def test_renamed_server_holding_port_is_replaced(self):
        state = {"pidof": "", "stray": "23388|/data/local/tmp/frida-server-16.7.19",
                 "port": "", "version": "16.5.9"}
        calls = []
        def shell(*args, **kwargs):
            command = args[-1]
            calls.append(command)
            if "frida-agent" in command: return ""
            if "/proc/[0-9]*" in command: return state["stray"]
            if "pidof frida-server" in command: return state["pidof"]
            if "27042" in command: return state["port"]
            if "--version" in command: return state["version"]
            if "[ -L" in command: return ""
            if command == "kill 23388":
                state["stray"] = ""
                state["port"] = ""
                return ""
            if command == "id": return "uid=0(root)"
            if "nohup " in command: state["pidof"] = "8200"; return ""
            raise AssertionError(args)
        with patch.object(mod, "ensure_frida_client"), \
             patch.object(mod, "sh", side_effect=shell), \
             patch.object(mod.time, "sleep"):
            mod.ensure_frida_server()
        self.assertTrue(any(c == "kill 23388" for c in calls))
        self.assertEqual(state["pidof"], "8200")

    def test_cmdline_scan_ignores_its_own_shell(self):
        own_shell = "3898|/system/bin/sh -c for p in /proc/[0-9]*; do ... frida-server ..."
        with patch.object(mod, "sh", return_value=own_shell):
            self.assertEqual(mod._processes_matching("frida-server"), [])

    def test_leaked_zygote_agent_requires_device_restart(self):
        def shell(*args, **kwargs):
            if "frida-agent" in args[-1]:
                return "zygote64:1132"
            raise AssertionError(args)
        with patch.object(mod, "ensure_frida_client"), patch.object(mod, "sh", side_effect=shell):
            with self.assertRaisesRegex(RuntimeError, "Restart the Android device"):
                mod.ensure_frida_server()

    def test_leak_scan_only_looks_at_zygote(self):
        with patch.object(mod, "sh", return_value="") as adb:
            mod.frida_leaks()
        self.assertNotIn("system_server", adb.call_args.args[1])

    def test_system_server_agent_from_enumeration_is_not_a_leak(self):
        # enumerate_processes() injects a temporary agent into system_server;
        # it does not fork apps and stopping the server unloads it.
        def shell(*args, **kwargs):
            command = args[-1]
            if command.startswith("for n in zygote64 zygote;"): return ""
            raise AssertionError(args)
        with patch.object(mod, "sh", side_effect=shell):
            self.assertEqual(mod.frida_leaks(), [])

    def test_preload_flag_is_recognised(self):
        with patch.object(mod, "sh", return_value="frida-server --disable-preload -D "):
            self.assertTrue(mod._frida_preload_disabled([4123]))
        with patch.object(mod, "sh", return_value="frida-server -D "):
            self.assertFalse(mod._frida_preload_disabled([4123]))

    def test_plan_a_server_start_disables_preload(self):
        source = (Path(__file__).resolve().parents[1] / "plan_a_device.py").read_text(encoding="utf-8")
        self.assertIn("-P -l 0.0.0.0", source)

    def test_port_owner_retries_with_su_when_pid_hidden(self):
        plain = 'LISTEN 0 4096 0.0.0.0:27042 0.0.0.0:* users:(("frida-server",fd=3))'
        rooted = 'LISTEN 0 4096 0.0.0.0:27042 0.0.0.0:* users:(("frida-server",pid=77,fd=3))'
        def shell(*args, **kwargs):
            command = args[-1]
            if command.startswith("su -c"): return rooted
            if "27042" in command: return plain
            raise AssertionError(args)
        with patch.object(mod, "sh", side_effect=shell):
            self.assertEqual(rooted, mod._frida_port_owner())

    def test_reclaim_refuses_non_frida_executable(self):
        owner = 'LISTEN 0 0.0.0.0:27042 users:(("other",pid=55,fd=3))'
        def shell(*args, **kwargs):
            command = args[-1]
            if "/proc/55/cmdline" in command: return "frida-server -P -D "
            if "readlink /proc/55/exe" in command: return "/system/bin/some-other-server"
            raise AssertionError(args)
        with patch.object(mod, "sh", side_effect=shell) as adb:
            self.assertEqual(owner, mod._reclaim_frida_port(owner))
            self.assertFalse(any("kill" in c.args[-1] for c in adb.call_args_list))

    def test_unidentified_port_conflict_is_reported(self):
        def shell(*args, **kwargs):
            command = args[-1]
            if "frida-agent" in command: return ""
            if "/proc/[0-9]*" in command: return ""
            if "pidof frida-server" in command: return ""
            if "27042" in command:
                return 'LISTEN 0 4096 0.0.0.0:27042 0.0.0.0:* users:(("other",pid=77,fd=3))'
            if "cmdline" in command: return "some-other-server"
            if "--version" in command: return "16.5.9"
            raise AssertionError(args)
        with patch.object(mod, "ensure_frida_client"), patch.object(mod, "sh", side_effect=shell):
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                mod.ensure_frida_server()


if __name__ == "__main__":
    unittest.main()
