"""CFS slot mapping and the app's CFS buttons -> Happy Hare commands. No printer, network or paho needed.

Run:  python tests/test_cfs_mapping.py
      python tests/test_cfs_mapping.py path/to/older_creality_master_bridge.py
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "..", "bridge", "creality_master_bridge.py")
if len(sys.argv) > 1 and sys.argv[1].endswith(".py"):
    SOURCE = sys.argv.pop(1)


def load_bridge():
    """Import a copy next to an empty config.json, so a real install's config is never read."""
    paho = {n: types.ModuleType(n) for n in ("paho", "paho.mqtt", "paho.mqtt.client")}
    paho["paho"].mqtt = paho["paho.mqtt"]
    paho["paho.mqtt"].client = paho["paho.mqtt.client"]
    sys.dont_write_bytecode = True
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(sys.modules, paho):
        path = os.path.join(d, "bridge_under_test.py")
        shutil.copy(SOURCE, path)
        with open(os.path.join(d, "config.json"), "w") as f:
            json.dump({}, f)
        spec = importlib.util.spec_from_file_location("bridge_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


bridge = load_bridge()


def entry(slot, tool):
    e = {"filamentType": "PLA", "filamentsColor": "#FFFFFF"}
    if slot is not None:
        e["cId"] = slot
    if tool is not None:
        e["filamentId"] = tool
    return e


class CfsMapping(unittest.TestCase):
    def mapping(self, entries, grams):
        """[(tool, gate), ...] sent for a G-code file using these grams per slicer filament.
        grams=None: the file can't be read."""
        sent = []
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "part.gcode")
            if grams is not None:
                with open(path, "w") as f:
                    f.write("G1 X1\n; filament used [g] = %s\n; filament_type = %s\n" % (
                        ", ".join(map(str, grams)), ";".join(["PLA"] * len(grams))))
            with mock.patch.object(bridge, "send_gcode", sent.append), mock.patch.object(bridge, "log"):
                bridge.apply_cfs_mapping(entries, path)
        pairs = []
        for line in sent:
            words = line.split()
            self.assertEqual((words[0], words[3]), ("MMU_TTG_MAP", "QUIET=1"))
            pairs.append((int(words[1].replace("TOOL=", "")), int(words[2].replace("GATE=", ""))))
        return pairs

    # --- filamentId = tool, cId = slot (Creality Print 7.2, Uploader 1.8.5+, Workbench 1.3.4+)
    def test_pink_t0_to_a_red_t1_to_c(self):
        entries = [entry("T1A", "T1A"), entry("T1C", "T1B")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 0), (1, 2)])

    def test_exact_command_text(self):
        sent = []
        with mock.patch.object(bridge, "send_gcode", sent.append), mock.patch.object(bridge, "log"):
            bridge.apply_cfs_mapping([entry("T1A", "T1A"), entry("T1C", "T1B")], "missing.gcode")
        self.assertEqual(sent, ["MMU_TTG_MAP TOOL=0 GATE=0 QUIET=1", "MMU_TTG_MAP TOOL=1 GATE=2 QUIET=1"])

    def test_swapped_slots(self):
        entries = [entry("T1B", "T1A"), entry("T1A", "T1B")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 1), (1, 0)])

    def test_two_tools_on_one_slot(self):
        entries = [entry("T1C", "T1A"), entry("T1C", "T1B")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 2), (1, 2)])

    def test_second_cfs_unit(self):
        entries = [entry("T2B", "T1A"), entry("T1A", "T2A")]
        self.assertEqual(self.mapping(entries, [5, 0, 0, 0, 5]), [(0, 5), (4, 0)])

    def test_unused_middle_filament(self):
        entries = [entry("T1B", "T1A"), entry("T1D", "T1C")]
        self.assertEqual(self.mapping(entries, [5, 0, 5]), [(0, 1), (2, 3)])

    def test_unused_middle_filament_file_unreadable(self):
        entries = [entry("T1B", "T1A"), entry("T1D", "T1C")]
        self.assertEqual(self.mapping(entries, None), [(0, 1), (2, 3)])

    # --- every tool matches its slot: looks the same as the old payload, the file decides the tools
    def test_every_tool_matches_its_slot(self):
        entries = [entry("T1A", "T1A"), entry("T1B", "T1B"), entry("T1C", "T1C")]
        self.assertEqual(self.mapping(entries, [5, 5, 5]), [(0, 0), (1, 1), (2, 2)])

    def test_every_tool_matches_with_unused_middle(self):
        entries = [entry("T1A", "T1A"), entry("T1C", "T1C")]
        self.assertEqual(self.mapping(entries, [5, 0, 5]), [(0, 0), (2, 2)])

    # --- slot in both fields (older Uploader and Workbench)
    def test_old_payload(self):
        entries = [entry("T1A", "T1A"), entry("T1C", "T1C")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 0), (1, 2)])

    def test_old_payload_swapped(self):
        entries = [entry("T1B", "T1B"), entry("T1A", "T1A")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 1), (1, 0)])

    def test_old_payload_unused_middle(self):
        entries = [entry("T1D", "T1D"), entry("T1B", "T1B")]
        self.assertEqual(self.mapping(entries, [5, 0, 5]), [(0, 3), (2, 1)])

    # --- incomplete entries
    def test_missing_cid_falls_back_to_filament_id(self):
        entries = [entry(None, "T1B"), entry(None, "T1A")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 1), (1, 0)])

    def test_filament_id_not_a_tool(self):
        entries = [entry("T1C", "1"), entry("T1A", "3")]
        self.assertEqual(self.mapping(entries, [5, 0, 5]), [(0, 2), (2, 0)])

    def test_same_tool_twice_uses_position(self):
        entries = [entry("T1A", "T1A"), entry("T1C", "T1A")]
        self.assertEqual(self.mapping(entries, [5, 5]), [(0, 0), (1, 2)])

    def test_no_slot_sends_nothing(self):
        self.assertEqual(self.mapping([entry(None, None)], [5]), [])
        self.assertEqual(self.mapping([], [5]), [])



# ---------------------------------------------------------------------------
# CFS buttons in the app -> Happy Hare (slot edit, load/unload, auto refill)
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {"result": "ok"}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(f"HTTP {self.status_code}")


class RunNow:
    """Stands in for threading.Thread so background work finishes inside the test."""
    def __init__(self, target=None, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def hh_gates(n=4, loaded=(1, 2), groups=None, endless=False):
    return [{"gate": g, "loaded": g in loaded, "material": "PLA" if g in loaded else "",
             "color": "FF0000" if g in loaded else "", "name": "", "vendor": "", "temp": 0,
             "selected": False, "group": groups[g] if groups else g, "endless": endless} for g in range(n)]


def mmu(gate=1, filament="Loaded", num_gates=12):
    return {"num_gates": num_gates, "gate": gate, "filament": filament, "action": "Idle"}


class SlotEdit(unittest.TestCase):
    def test_full_edit(self):
        params = {"cId": "T1B", "cBrandName": "Example", "name": "Blue PLA", "filamentType": "pla",
                  "filamentsColor": "#3366FF", "nozzleTempMin": "190", "nozzleTempMax": "220",
                  "cPressureAdvance": "0.04"}
        self.assertEqual(bridge.gate_map_command(params, 12),
                         'MMU_GATE_MAP GATE=1 MATERIAL=PLA COLOR=3366ff NAME="Blue PLA" VENDOR="Example" TEMP=205')

    def test_colour_with_alpha_first(self):
        self.assertEqual(bridge.app_color("#FF3366FF"), "3366ff")
        self.assertEqual(bridge.app_color("#03366ff"), "3366ff")
        self.assertEqual(bridge.app_color("red"), "")
        self.assertEqual(bridge.app_color(""), "")

    def test_second_unit_slot(self):
        self.assertTrue(bridge.gate_map_command({"cId": "T2A", "filamentType": "PETG"}, 12)
                        .startswith("MMU_GATE_MAP GATE=4 "))

    def test_slot_past_the_last_gate(self):
        self.assertIsNone(bridge.gate_map_command({"cId": "T4A", "filamentType": "PLA"}, 12))

    def test_spool_holder_and_junk_slots(self):
        for slot in ("T0A", "R1A", "", None, "T1", "../x"):
            self.assertIsNone(bridge.gate_map_command({"cId": slot, "filamentType": "PLA"}, 12), slot)

    def test_nothing_usable(self):
        self.assertIsNone(bridge.gate_map_command({"cId": "T1A", "nozzleTempMin": "abc"}, 12))

    def test_no_gcode_injection(self):
        cmd = bridge.gate_map_command({"cId": "T1A", "name": 'x"\nFIRMWARE_RESTART ; #', "filamentType": "PLA\nM112",
                                       "cBrandName": "a=b"}, 12)
        self.assertNotIn("\n", cmd)
        self.assertNotIn(";", cmd)
        self.assertNotIn("#", cmd)
        self.assertEqual(cmd.count('"'), 4)
        self.assertIn("MATERIAL=PLAM112", cmd)   # one harmless word, not a second command

    def test_handle_edit_sends_gate_map(self):
        sent = []
        with mock.patch.object(bridge, "get_mmu_gates", return_value=hh_gates(12)), \
                mock.patch.object(bridge, "send_gcode", lambda c: sent.append(c) or FakeResponse()), \
                mock.patch.object(bridge, "log"):
            bridge.handle_cfs_set({"cId": "T1C", "filamentType": "ABS", "filamentsColor": "#00FF00"})
        self.assertEqual(sent, ["MMU_GATE_MAP GATE=2 MATERIAL=ABS COLOR=00ff00"])

    def test_handle_edit_spool_holder_sends_nothing(self):
        sent = []
        with mock.patch.object(bridge, "get_mmu_gates", return_value=hh_gates(12)), \
                mock.patch.object(bridge, "send_gcode", sent.append), mock.patch.object(bridge, "log"):
            bridge.handle_cfs_set({"cId": "R1A", "filamentType": "ABS"})
            bridge.handle_cfs_set({"cId": "T0A", "filamentType": "ABS"})
        self.assertEqual(sent, [])

    def test_rfid_refresh_moves_nothing(self):
        sent = []
        with mock.patch.object(bridge, "send_gcode", sent.append), \
                mock.patch.object(bridge, "moonraker_post", lambda *a, **k: sent.append(a)), \
                mock.patch.object(bridge, "log"):
            reply = bridge.handle_cfs_set({"cId": "T1B", "cRFIDRefresh": 1})
        self.assertEqual(sent, [])
        self.assertEqual(reply, {"cId": "T1B", "cRFIDRefresh": 1})

    def test_cfs_mode_off(self):
        sent = []
        with mock.patch.object(bridge, "CFS_MODE", "off"), mock.patch.object(bridge, "send_gcode", sent.append), \
                mock.patch.object(bridge, "moonraker_post", lambda *a, **k: sent.append(a)), \
                mock.patch.object(bridge, "log"):
            bridge.handle_cfs_set({"cId": "T1B", "filamentType": "PLA"})
            bridge.handle_cfs_set({"cId": "T1B", "feed": 1})
        self.assertEqual(sent, [])


class FeedScript(unittest.TestCase):
    def test_load_when_empty(self):
        self.assertEqual(bridge.feed_script(True, 2, 210, mmu(-1, "Unloaded"), False),
                         (["M109 S210", "MMU_SELECT GATE=2", "MMU_LOAD", "M104 S0"], None))

    def test_load_unloads_the_other_gate_first(self):
        self.assertEqual(bridge.feed_script(True, 2, None, mmu(1, "Loaded"), False),
                         (["MMU_UNLOAD", "MMU_SELECT GATE=2", "MMU_LOAD"], None))

    def test_load_already_loaded(self):
        lines, why = bridge.feed_script(True, 1, 210, mmu(1, "Loaded"), False)
        self.assertIsNone(lines)
        self.assertIn("already loaded", why)

    def test_unload(self):
        self.assertEqual(bridge.feed_script(False, 1, 230, mmu(1, "Loaded"), False),
                         (["M109 S230", "MMU_UNLOAD", "M104 S0"], None))

    def test_unload_wrong_gate(self):
        lines, why = bridge.feed_script(False, 3, None, mmu(1, "Loaded"), False)
        self.assertIsNone(lines)
        self.assertIn("gate 1 is", why)

    def test_unload_nothing_loaded(self):
        self.assertIsNone(bridge.feed_script(False, 1, None, mmu(-1, "Unloaded"), False)[0])

    def test_jks_macros_when_installed(self):
        self.assertEqual(bridge.feed_script(True, 2, 210, mmu(1, "Loaded"), True),
                         (["JKS_UNLOAD TEMP=210", "JKS_LOAD GATE=2 TEMP=210"], None))
        self.assertEqual(bridge.feed_script(False, 1, None, mmu(1, "Loaded"), True), (["JKS_UNLOAD"], None))

    def test_gate_out_of_range(self):
        self.assertIsNone(bridge.feed_script(True, 12, None, mmu(num_gates=12), False)[0])

    def test_no_mmu(self):
        self.assertIsNone(bridge.feed_script(True, 0, None, {}, True)[0])

    def test_spool_holder(self):
        self.assertIsNone(bridge.feed_script(True, None, None, mmu(), True)[0])          # MMU printer: by hand
        self.assertEqual(bridge.feed_script(True, None, 200, {}, True), (["JKS_LOAD TEMP=200"], None))
        self.assertIsNone(bridge.feed_script(True, None, 200, {}, False)[0])            # nothing to do it with


class StartFeed(unittest.TestCase):
    def run_feed(self, slot, feed, temp, check):
        posted = []
        with mock.patch.object(bridge, "feed_check", return_value=check), \
                mock.patch.object(bridge, "klipper_has", return_value=False), \
                mock.patch.object(bridge, "moonraker_post", lambda ep, p=None, timeout=5: posted.append(p["script"]) or FakeResponse()), \
                mock.patch.object(bridge.threading, "Thread", RunNow), mock.patch.object(bridge, "log"):
            started = bridge.start_feed(slot, feed, temp)
        self.assertFalse(bridge.FEED_LOCK.locked())
        return started, posted

    def test_load_runs(self):
        started, posted = self.run_feed("T1C", 1, 210, (None, mmu(-1, "Unloaded")))
        self.assertTrue(started)
        self.assertEqual(posted, ["M109 S210\nMMU_SELECT GATE=2\nMMU_LOAD\nM104 S0"])

    def test_refused_while_printing(self):
        for state in ("printing", "paused"):
            started, posted = self.run_feed("T1C", 1, 210, (f"a print is {state}", mmu()))
            self.assertFalse(started)
            self.assertEqual(posted, [])

    def test_refused_when_state_unknown(self):
        self.assertEqual(self.run_feed("T1A", 0, 0, ("I couldn't check whether the printer is printing", {})), (False, []))

    def test_bad_values(self):
        self.assertEqual(self.run_feed("T1A", 2, 210, (None, mmu())), (False, []))
        self.assertEqual(self.run_feed("ZZ", 1, 210, (None, mmu())), (False, []))

    def test_silly_temperature_is_ignored(self):
        started, posted = self.run_feed("T1A", 1, 999, (None, mmu(-1, "Unloaded")))
        self.assertEqual(posted, ["MMU_SELECT GATE=0\nMMU_LOAD"])

    def test_one_at_a_time(self):
        bridge.FEED_LOCK.acquire()
        try:
            with mock.patch.object(bridge, "feed_check") as check, mock.patch.object(bridge, "log"):
                self.assertFalse(bridge.start_feed("T1A", 1, 210))
                check.assert_not_called()
        finally:
            bridge.FEED_LOCK.release()

    def test_feed_check_reads_print_state(self):
        body = {"result": {"status": {"print_stats": {"state": "printing"}, "mmu": mmu()}}}
        with mock.patch.object(bridge.requests, "get", return_value=FakeResponse(body=body)):
            self.assertEqual(bridge.feed_check()[0], "a print is printing")
        body["result"]["status"] = {"print_stats": {"state": "standby"}, "mmu": dict(mmu(), action="Loading")}
        with mock.patch.object(bridge.requests, "get", return_value=FakeResponse(body=body)):
            self.assertIn("MMU is busy", bridge.feed_check()[0])
        body["result"]["status"] = {"print_stats": {"state": "complete"}, "mmu": mmu()}
        with mock.patch.object(bridge.requests, "get", return_value=FakeResponse(body=body)):
            self.assertIsNone(bridge.feed_check()[0])
        with mock.patch.object(bridge.requests, "get", side_effect=OSError("down")):
            self.assertIsNotNone(bridge.feed_check()[0])


class AutoRefill(unittest.TestCase):
    def test_groups_to_happy_hare(self):
        self.assertEqual(bridge.endless_groups_from_app([["PLA", "#FFFF0000", ["T1A", "T1D"], "PLA"]], 6),
                         [0, 1, 2, 0, 4, 5])
        self.assertEqual(bridge.endless_groups_from_app([["PLA", "", ["T1C", "T2B", "T9A"], "PLA"]], 6),
                         [0, 1, 2, 3, 4, 2])
        self.assertEqual(bridge.endless_groups_from_app([], 3), [0, 1, 2])
        self.assertEqual(bridge.endless_groups_from_app("junk", 3), [0, 1, 2])

    def test_groups_to_app(self):
        gates = hh_gates(4, loaded=(0, 3), groups=[0, 1, 2, 0])
        self.assertEqual(bridge.endless_groups_for_app(gates), [["PLA", "#FFFF0000", ["T1A", "T1D"], "PLA"]])
        self.assertEqual(bridge.endless_groups_for_app(hh_gates(4)), [])

    def test_cfs_list_reports_endless_spool(self):
        cfs = bridge.build_cfs_list(hh_gates(4, groups=[0, 1, 1, 3], endless=True))
        self.assertEqual(cfs["autoRefill"], 1)
        self.assertEqual(cfs["same_material"], [["PLA", "#FFFF0000", ["T1B", "T1C"], "PLA"]])
        cfs = bridge.build_cfs_list(hh_gates(4))
        self.assertEqual(cfs["autoRefill"], 0)
        self.assertNotIn("same_material", cfs)   # left out, not empty, when there are no groups

    def test_switch_sends_endless_spool(self):
        sent = []
        with mock.patch.object(bridge, "get_mmu_gates", return_value=hh_gates(4)), \
                mock.patch.object(bridge, "send_gcode", lambda c: sent.append(c) or FakeResponse()), \
                mock.patch.object(bridge, "log"):
            bridge.set_auto_refill(on=True)
            bridge.set_auto_refill(on=False, groups=[["PLA", "", ["T1B", "T1C"], "PLA"]])
        self.assertEqual(sent, ["MMU_ENDLESS_SPOOL QUIET=1 ENABLE=1",
                                "MMU_ENDLESS_SPOOL QUIET=1 ENABLE=0 GROUPS=0,1,1,3"])

    def test_no_mmu_sends_nothing(self):
        sent = []
        with mock.patch.object(bridge, "get_mmu_gates", return_value=[]), \
                mock.patch.object(bridge, "send_gcode", sent.append), mock.patch.object(bridge, "log"):
            self.assertFalse(bridge.set_auto_refill(on=True))
        self.assertEqual(sent, [])


class PrinterFiles(unittest.TestCase):
    """Rename and delete stay inside the gcodes folder."""
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.root = os.path.join(self.dir, "gcodes")
        os.makedirs(os.path.join(self.root, "sub"))
        for name in ("a.gcode", "b.gcode", os.path.join("sub", "c.gcode")):
            open(os.path.join(self.root, name), "w").close()
        open(os.path.join(self.dir, "secret.gcode"), "w").close()
        self.posts = []
        self.patches = [mock.patch.object(bridge, "gcodes_root", return_value=self.root),
                        mock.patch.object(bridge, "file_in_use", return_value=None),
                        mock.patch.object(bridge.requests, "post",
                                          lambda url, json=None, timeout=None: self.posts.append(json) or FakeResponse()),
                        mock.patch.object(bridge, "log")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.dir)

    def test_rename(self):
        self.assertTrue(bridge.rename_printer_file({"filePath": "/local/a.gcode", "type": 1, "reName": "new.gcode"}))
        self.assertEqual(self.posts, [{"source": "gcodes/a.gcode", "dest": "gcodes/new.gcode"}])

    def test_rename_stays_in_its_folder(self):
        full = os.path.join(self.root, "sub", "c.gcode")
        self.assertTrue(bridge.rename_printer_file({"filePath": full, "reName": "d"}))
        self.assertEqual(self.posts, [{"source": "gcodes/sub/c.gcode", "dest": "gcodes/sub/d.gcode"}])

    def test_rename_refusals(self):
        bad = [{"filePath": "/local/../secret.gcode", "reName": "x.gcode"},
               {"filePath": os.path.join(self.dir, "secret.gcode"), "reName": "x.gcode"},
               {"filePath": "/local/missing.gcode", "reName": "x.gcode"},
               {"filePath": "/local/a.gcode", "reName": "../x.gcode"},
               {"filePath": "/local/a.gcode", "reName": "sub/x.gcode"},
               {"filePath": "/local/a.gcode", "reName": "..\\x.gcode"},
               {"filePath": "/local/a.gcode", "reName": ".hidden.gcode"},
               {"filePath": "/local/a.gcode", "reName": "x.cfg"},
               {"filePath": "/local/a.gcode", "reName": "b.gcode"},     # would replace another file
               {"filePath": "/local/a.gcode", "reName": ""},
               "not a dict"]
        for req in bad:
            self.assertFalse(bridge.rename_printer_file(req), req)
        self.assertEqual(self.posts, [])

    def test_rename_refused_while_printing_that_file(self):
        with mock.patch.object(bridge, "file_in_use", return_value="it is printing right now"):
            self.assertFalse(bridge.rename_printer_file({"filePath": "/local/a.gcode", "reName": "x.gcode"}))
        self.assertEqual(self.posts, [])

    def test_file_paths(self):
        self.assertEqual(bridge.printer_file_path("printbox:/local/sub/c.gcode"),
                         os.path.realpath(os.path.join(self.root, "sub", "c.gcode")))
        for t in ("/local/../secret.gcode", os.path.join(self.dir, "secret.gcode"), "/local/sub", "", None):
            self.assertIsNone(bridge.printer_file_path(t), t)

    def test_stock_k2_path(self):
        self.assertEqual(bridge.printer_file_path("/mnt/UDISK/printer_data/gcodes/sub/c.gcode"),
                         os.path.realpath(os.path.join(self.root, "sub", "c.gcode")))
        self.assertIsNone(bridge.printer_file_path("/mnt/UDISK/printer_data/gcodes/../secret.gcode"))

    def test_delete_batch_through_the_app(self):
        deleted = []
        with mock.patch.object(bridge.requests, "delete",
                               lambda url, timeout=None: deleted.append(url) or FakeResponse()):
            reply = run_rpc({"method": "set", "params": {"deleteLocalFiles": [
                "/local/a.gcode", "/local/a.gcode", "/local/../secret.gcode", "/local/sub/c.gcode"]}})
        self.assertEqual(reply["deleteLocalFiles"], ["/local/a.gcode", "/local/sub/c.gcode"])
        self.assertEqual([u.rsplit("/gcodes/", 1)[1] for u in deleted], ["a.gcode", "sub/c.gcode"])


class EmptyGatesShown(unittest.TestCase):
    """A gate with no filament but a material set (in Happy Hare or the app) shows that material, marked empty."""
    STATUS = {"num_gates": 4, "gate": 1, "filament": "Loaded", "gate_status": [0, 1, 0, -1],
              "gate_material": ["", "ABS", "PETG", ""], "gate_color": ["", "ff00aa", "00aa00", ""],
              "gate_filament_name": ["", "Pink", "Green PETG", ""], "gate_vendor": ["", "", "TestBrand", ""],
              "gate_temperature": [200, 250, 235, 200], "endless_spool_enabled": 1,
              "endless_spool_groups": [0, 1, 2, 3]}

    def gates(self):
        body = {"result": {"status": {"mmu": self.STATUS}}}
        with mock.patch.object(bridge.requests, "get", return_value=FakeResponse(body=body)):
            return bridge.get_mmu_gates()

    def test_known_flag(self):
        gates = self.gates()
        self.assertEqual([(g["loaded"], g["known"]) for g in gates],
                         [(False, False), (True, True), (False, True), (False, False)])

    def test_cfs_list(self):
        ports = bridge.build_cfs_list(self.gates())["cfsList"][0]["portList"]
        empty_set = ports[2]
        self.assertEqual((empty_set["filamentType"], empty_set["filamentsColor"]), ("PETG", "#FF00AA00"))
        self.assertEqual((empty_set["state"], empty_set["attach"], empty_set["filamentProgress"], empty_set["percent"]),
                         (0, False, 0, 0))
        self.assertEqual((ports[0]["filamentType"], ports[0]["filamentsColor"]), ("", ""))
        self.assertEqual((ports[1]["filamentType"], ports[1]["state"], ports[1]["attach"]), ("ABS", 1, True))

    def test_slot_details(self):
        info = bridge.build_slot_info(self.gates(), "T1C")
        self.assertEqual((info["filamentType"], info["filamentsColor"], info["cBrandName"], info["name"]),
                         ("PETG", "#FF00AA00", "TestBrand", "Green PETG"))
        self.assertEqual((info["nozzleTempMin"], info["nozzleTempMax"]), (215, 255))
        self.assertEqual(bridge.build_slot_info(self.gates(), "T1A")["filamentType"], "")

    def test_boxs_info(self):
        mats = bridge.build_boxs_info(self.gates())["materialBoxs"][0]["materials"]
        self.assertEqual((mats[2]["type"], mats[2]["color"], mats[2]["state"], mats[2]["percent"]),
                         ("PETG", "#000aa00", 0, 0))
        self.assertEqual(mats[0]["type"], "")

    def test_slot_get_through_the_app(self):
        with mock.patch.object(bridge, "get_mmu_gates", return_value=self.gates()):
            reply = run_rpc({"method": "get", "params": {"cId": "T1C"}})
        self.assertEqual(reply["filamentType"], "PETG")


class OpGcodeFile(unittest.TestCase):
    """opGcodeFile is also the app's single-file delete and rename: those must never start a print."""
    def test_deletebox_deletes_and_never_prints(self):
        with mock.patch.object(bridge, "delete_printer_file", return_value=True) as delete, \
                mock.patch.object(bridge, "begin_start") as start:
            reply = run_rpc({"method": "set", "params": {"opGcodeFile": "deletebox:/local/bracket.gcode"}})
        delete.assert_called_once_with("deletebox:/local/bracket.gcode")
        start.assert_not_called()
        self.assertEqual(reply["opGcodeFile"], "deletebox:/local/bracket.gcode")
        self.assertNotIn("error", reply)

    def test_renamebox(self):
        with mock.patch.object(bridge, "rename_printer_file", return_value=True) as ren, \
                mock.patch.object(bridge, "begin_start") as start:
            run_rpc({"method": "set", "params": {"opGcodeFile": "renamebox:/local:sub/old.gcode:new.gcode"}})
        ren.assert_called_once_with({"filePath": "/local/sub/old.gcode", "reName": "new.gcode"})
        start.assert_not_called()

    def test_unknown_scheme_never_prints(self):
        with mock.patch.object(bridge, "begin_start") as start, mock.patch.object(bridge, "delete_printer_file") as delete:
            reply = run_rpc({"method": "set", "params": {"opGcodeFile": "copybox:/local/bracket.gcode"}})
        start.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(reply["error"], "unknown request")

    def test_printbox_still_prints(self):
        with mock.patch.object(bridge, "begin_start", return_value=None) as start, \
                mock.patch.object(bridge, "refuse_start"):
            run_rpc({"method": "set", "params": {"opGcodeFile": "printbox:/local/bracket.gcode"}})
        start.assert_called_once()

    def test_delete_batch_needs_set(self):
        with mock.patch.object(bridge, "delete_printer_file") as delete:
            run_rpc({"method": "get", "params": {"deleteLocalFiles": ["/local/a.gcode"]}})
        delete.assert_not_called()


class FileNames(unittest.TestCase):
    def test_sanitize_only_cuts_a_leading_gcodes_folder(self):
        self.assertEqual(bridge.sanitize_filename("/gcodes/a.gcode"), "a.gcode")
        self.assertEqual(bridge.sanitize_filename("oldgcodes/a.gcode"), "oldgcodes/a.gcode")
        self.assertEqual(bridge.sanitize_filename("sub/gcodes/a.gcode"), "sub/gcodes/a.gcode")

    def test_picture_path_is_quoted(self):
        meta = {"thumbnails": [{"relative_path": ".thumbs/part #2-300x300.png", "width": 300, "height": 300}]}
        urls = []

        def get(url, params=None, timeout=None):
            urls.append(url)
            return FakeResponse(body={"result": meta}) if "metadata" in url else \
                types.SimpleNamespace(status_code=200, content=bridge.PNG_SIGNATURE + b"x")
        with mock.patch.object(bridge.requests, "get", get):
            bridge.read_picture("sub/part #2.gcode")
        self.assertTrue(urls[1].endswith("/server/files/gcodes/sub/.thumbs/part%20%232-300x300.png"), urls[1])


class FakeClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload):
        self.published.append((topic, json.loads(payload)))


def run_rpc(payload):
    """Send one RPC through on_message; returns the bridge's reply."""
    client = FakeClient()
    msg = types.SimpleNamespace(topic="v1/devices/me/rpc/request/7", payload=json.dumps(payload).encode())
    with mock.patch.object(bridge, "log"):
        bridge.on_message(client, None, msg)
    return [p for t, p in client.published if t == "v1/devices/me/rpc/response/7"][0]


class MessageHandler(unittest.TestCase):
    def test_self_test_minus_one_leaves_it_alone(self):
        bridge.SELF_TEST.update(on=True, t=123)
        reply = run_rpc({"method": "set", "params": {"enableSelfTest": -1}})
        self.assertEqual(bridge.SELF_TEST, {"on": True, "t": 123})
        self.assertEqual(reply["enableSelfTest"], -1)
        run_rpc({"method": "set", "params": {"enableSelfTest": 0}})
        self.assertFalse(bridge.SELF_TEST["on"])

    def test_feed_message_reaches_start_feed(self):
        with mock.patch.object(bridge, "start_feed", return_value=True) as feed:
            reply = run_rpc({"method": "set", "params": {"feed": 1, "feedStateTemp2": 210, "cId": "T1B"}})
        feed.assert_called_once_with("T1B", 1, 210)
        self.assertEqual(reply, {"cId": "T1B", "feed": 1})

    def test_slot_edit_message(self):
        with mock.patch.object(bridge, "handle_cfs_set", return_value={"cId": "T1B"}) as edit:
            run_rpc({"method": "set", "params": {"cId": "T1B", "filamentType": "PLA"}})
        edit.assert_called_once()

    def test_slot_get_is_not_an_edit(self):
        with mock.patch.object(bridge, "handle_cfs_set") as edit, mock.patch.object(bridge, "get_mmu_gates", return_value=[]):
            run_rpc({"method": "get", "params": {"cId": "T1B"}})
        edit.assert_not_called()

    def test_auto_refill_message(self):
        with mock.patch.object(bridge, "set_auto_refill") as refill:
            run_rpc({"method": "set", "params": {"autoRefill": 1}})
            refill.assert_called_once_with(on=True, groups=None)
            refill.reset_mock()
            groups = [["PLA", "#FFFF0000", ["T1A", "T1D"], "PLA"]]
            run_rpc({"method": "set", "params": {"autoRefill": 0, "same_material": groups}})
            refill.assert_called_once_with(on=False, groups=groups)

    def test_rename_message(self):
        with mock.patch.object(bridge, "rename_printer_file", return_value=True) as ren:
            reply = run_rpc({"method": "set", "params": {"reNameGcode": {"filePath": "/local/a.gcode", "reName": "b"}}})
        ren.assert_called_once_with({"filePath": "/local/a.gcode", "reName": "b"})
        self.assertEqual(reply["reNameGcode"], 1)

if __name__ == "__main__":
    unittest.main()
