"""CFS slot mapping -> Happy Hare MMU_TTG_MAP commands. No printer, network or paho needed.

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


if __name__ == "__main__":
    unittest.main()
