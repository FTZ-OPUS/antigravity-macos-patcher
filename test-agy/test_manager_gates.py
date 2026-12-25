#!/usr/bin/env python3
"""Unit tests for the desktop Manager gates (Antigravity 2.43.1 arm64 & x64).

Uses small byte fixtures cut from the Antigravity 2.43.1
`language_server` binaries; no network or installed app required.

Run from the repository root:
    python -m unittest discover -s test-agy -v
    python test-agy/test_manager_gates.py

Optional real-binary integration check:
    AG_MANAGER_BINARY=/path/to/language_server python test-agy/test_manager_gates.py
"""
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source"))

try:
    from patcher.manager import patcher as mgr
    from patcher.utils.atomic import apply_patches_to_data
    _IMPORT_ERROR = ""
except ModuleNotFoundError as exc:  # e.g. `packaging` not installed
    mgr = None
    apply_patches_to_data = None
    _IMPORT_ERROR = str(exc)

# 2.43.1 arm64: ldrb w4,[x3,#8] ; tbz w4,#0,+13 ; ldp x4,x5,[sp,#..] ; stp x4,x5,[x3,#0x60]
VALIDATOR_ARM64_ORIGINAL = bytes.fromhex("64204039a4010036e4974aa9641406a9")
# Same gate after patching: mov w4,#1 ; strb w4,[x3,#8] ; <token attach unchanged>
VALIDATOR_ARM64_PATCHED = bytes.fromhex("2400805264200039e4974aa9641406a9")

# 2.43.1 arm64 authclient.unifiedLoginEnabled prologue (32 bytes, unique in binary)
UNIFIED_ARM64_ORIGINAL = bytes.fromhex(
    "900b40f9ff6330eb89050054fe0f1ef8fd831ff8fd2300d1e0a30039601301b0"
)
# After overwriting the entry with `mov w0,#0 ; ret`
UNIFIED_ARM64_PATCHED = bytes.fromhex(
    "00008052c0035fd689050054fe0f1ef8fd831ff8fd2300d1e0a30039601301b0"
)

# 2.43.1 x64: cmp byte [rax+8],0 ; je short ; mov rdx,[rsp+disp32] ; mov [rax+0x60],rdx
# (followed in the real binary by a second rdx copy into [rax+0x68]).
VALIDATOR_X64_ORIGINAL = bytes.fromhex("807808007447488b94249800000048895060")
# Same gate after patching: mov byte [rax+8],1 ; nop*2 ; <token copy unchanged>
VALIDATOR_X64_PATCHED = bytes.fromhex("c64008019090488b94249800000048895060")

# 2.43.1 x64 authclient.unifiedLoginEnabled prologue (20 bytes, unique in binary)
UNIFIED_X64_ORIGINAL = bytes.fromhex("493b6610766b554889e54883ec1088442420")
# After overwriting the entry bytes with `xor eax,eax ; ret ; nop`
UNIFIED_X64_PATCHED = bytes.fromhex("31c0c390766b554889e54883ec1088442420")


def _placed(parts, size=512):
    """Build zero-filled data with (offset, bytes) parts placed inside it."""
    buf = bytearray(size)
    for offset, blob in parts:
        buf[offset:offset + len(blob)] = blob
    return bytes(buf)


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class Arm64ValidatorGateTests(unittest.TestCase):
    def test_detects_original_gate_and_fix(self):
        data = _placed([(64, VALIDATOR_ARM64_ORIGINAL)])
        state, offset, gate = mgr.MANAGER_GATE_ARM64.resolve(data)
        self.assertEqual(state, "unpatched")
        self.assertEqual(offset, 64)
        self.assertEqual(gate.fix, bytes.fromhex("2400805264200039"))

    def test_detects_patched_gate(self):
        data = _placed([(64, VALIDATOR_ARM64_PATCHED)])
        state, offset, gate = mgr.MANAGER_GATE_ARM64.resolve(data)
        self.assertEqual(state, "patched")
        self.assertEqual(offset, 64)

    def test_accepts_other_registers(self):
        # Older arm64 builds use w3/x0: ldrb w3,[x0,#8] ; tbz w3,#0,+13 ;
        # ldp x3,x4,[sp,#..] ; stp x3,x4,[x0,#0x60]
        original = bytes.fromhex("03204039a3010036e31340a9031006a9")
        data = _placed([(64, original)])
        state, offset, gate = mgr.MANAGER_GATE_ARM64.resolve(data)
        self.assertEqual(state, "unpatched")
        self.assertEqual(gate.fix, bytes.fromhex("2300805203200039"))

    def test_absent_signature(self):
        with self.assertRaises(mgr.GateNotFound):
            mgr.MANAGER_GATE_ARM64.resolve(bytes(512))

    def test_duplicate_signature_refused(self):
        data = _placed([(64, VALIDATOR_ARM64_ORIGINAL), (256, VALIDATOR_ARM64_ORIGINAL)])
        with self.assertRaises(mgr.GateAmbiguous):
            mgr.MANAGER_GATE_ARM64.resolve(data)

    def test_mixed_patched_and_original_refused(self):
        data = _placed([(64, VALIDATOR_ARM64_ORIGINAL), (256, VALIDATOR_ARM64_PATCHED)])
        with self.assertRaises(mgr.GateAmbiguous):
            mgr.MANAGER_GATE_ARM64.resolve(data)


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class UnifiedLoginGateTests(unittest.TestCase):
    def test_detects_original_gate(self):
        data = _placed([(100, UNIFIED_ARM64_ORIGINAL)])
        state, offset, gate = mgr.UNIFIED_LOGIN_GATE.resolve(data)
        self.assertEqual(state, "unpatched")
        self.assertEqual(offset, 100)
        self.assertEqual(gate.fix, bytes.fromhex("00008052c0035fd6"))

    def test_detects_patched_gate(self):
        data = _placed([(100, UNIFIED_ARM64_PATCHED)])
        state, offset, _ = mgr.UNIFIED_LOGIN_GATE.resolve(data)
        self.assertEqual(state, "patched")
        self.assertEqual(offset, 100)

    def test_absent_signature(self):
        with self.assertRaises(mgr.GateNotFound):
            mgr.UNIFIED_LOGIN_GATE.resolve(bytes(512))


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class ManagerGateSetTests(unittest.TestCase):
    def _data(self, with_unified=True):
        parts = [(64, VALIDATOR_ARM64_ORIGINAL)]
        if with_unified:
            parts.append((100, UNIFIED_ARM64_ORIGINAL))
        return _placed(parts)

    def test_two_gate_plan_round_trip(self):
        data = self._data()
        entries = mgr.MANAGER_GATES.resolve(data)
        self.assertEqual([spec.desc for _, _, spec in entries], [
            "hasValidAuth=true (arm64)",
            "unifiedLoginEnabled=false (arm64, 2.43.1)",
        ])
        self.assertEqual([offset for _, offset, _ in entries], [64, 100])
        self.assertEqual(mgr.ManagerGateSet.state(entries), "unpatched")
        self.assertEqual(len(mgr.ManagerGateSet.pending_edits(entries)), 2)

        patched = bytes(apply_patches_to_data(bytearray(data), mgr.ManagerGateSet.pending_edits(entries)))
        self.assertEqual(patched[64:64 + 16], VALIDATOR_ARM64_PATCHED)
        self.assertEqual(patched[100:100 + 32], UNIFIED_ARM64_PATCHED)

        entries = mgr.MANAGER_GATES.resolve(patched)
        self.assertEqual(mgr.ManagerGateSet.state(entries), "patched")
        self.assertEqual(mgr.ManagerGateSet.pending_edits(entries), [])

    def test_optional_unified_gate_absent_on_older_build(self):
        entries = mgr.MANAGER_GATES.resolve(self._data(with_unified=False))
        self.assertEqual(len(entries), 1)
        self.assertEqual(mgr.ManagerGateSet.state(entries), "unpatched")

    def test_partially_patched_binary_only_applies_missing_gate(self):
        partial = _placed([(64, VALIDATOR_ARM64_PATCHED), (100, UNIFIED_ARM64_ORIGINAL)])
        entries = mgr.MANAGER_GATES.resolve(partial)
        self.assertEqual(mgr.ManagerGateSet.state(entries), "unpatched")
        pending = mgr.ManagerGateSet.pending_edits(entries)
        self.assertEqual([offset for offset, _ in pending], [100])

    def test_describe_lists_all_gates(self):
        entries = mgr.MANAGER_GATES.resolve(self._data())
        desc = mgr.ManagerGateSet.describe(entries)
        self.assertIn("hasValidAuth=true (arm64) @ 0x40", desc)
        self.assertIn("unifiedLoginEnabled=false (arm64, 2.43.1) @ 0x64", desc)

    def test_original_byte_regions_unchanged_by_constant_names(self):
        # Guard against accidental fixture edits: fix bytes must be 8 bytes each
        self.assertEqual(len(VALIDATOR_ARM64_ORIGINAL), 16)
        self.assertEqual(len(UNIFIED_ARM64_ORIGINAL), 32)
        self.assertEqual(len(UNIFIED_ARM64_PATCHED), 32)


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class X64ValidatorGateTests(unittest.TestCase):
    def test_detects_original_gate_and_fix(self):
        data = _placed([(64, VALIDATOR_X64_ORIGINAL)])
        state, offset, gate = mgr.MANAGER_GATE_X64.resolve(data)
        self.assertEqual(state, "unpatched")
        self.assertEqual(offset, 64)
        self.assertEqual(gate.fix, bytes.fromhex("c64008019090"))

    def test_detects_patched_gate(self):
        data = _placed([(64, VALIDATOR_X64_PATCHED)])
        state, offset, _ = mgr.MANAGER_GATE_X64.resolve(data)
        self.assertEqual(state, "patched")
        self.assertEqual(offset, 64)

    def test_absent_signature(self):
        with self.assertRaises(mgr.GateNotFound):
            mgr.MANAGER_GATE_X64_2431.resolve(bytes(512))

    def test_legacy_x64_gate_still_supported(self):
        # Old builds keep the disp8 form: mov rax,[rsp+0x18] ; mov [rax+0x60],rbx
        legacy = bytes.fromhex("8078080074xx488b44241848895860".replace("xx", "12"))
        state, offset, gate = mgr.MANAGER_GATE_X64_LEGACY.resolve(_placed([(64, legacy)]))
        self.assertEqual(state, "unpatched")
        self.assertEqual(offset, 64)
        self.assertEqual(gate.fix, bytes.fromhex("c64008019090"))


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class UnifiedLoginX64GateTests(unittest.TestCase):
    def test_detects_original_gate(self):
        data = _placed([(100, UNIFIED_X64_ORIGINAL)])
        state, offset, gate = mgr.UNIFIED_LOGIN_GATE_X64.resolve(data)
        self.assertEqual(state, "unpatched")
        self.assertEqual(offset, 100)
        self.assertEqual(gate.fix, bytes.fromhex("31c0c390"))

    def test_detects_patched_gate(self):
        data = _placed([(100, UNIFIED_X64_PATCHED)])
        state, offset, _ = mgr.UNIFIED_LOGIN_GATE_X64.resolve(data)
        self.assertEqual(state, "patched")
        self.assertEqual(offset, 100)

    def test_absent_signature(self):
        with self.assertRaises(mgr.GateNotFound):
            mgr.UNIFIED_LOGIN_GATE_X64.resolve(bytes(512))


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class ManagerGateSetX64Tests(unittest.TestCase):
    def _data(self, with_unified=True):
        parts = [(64, VALIDATOR_X64_ORIGINAL)]
        if with_unified:
            parts.append((100, UNIFIED_X64_ORIGINAL))
        return _placed(parts)

    def test_two_gate_plan_round_trip(self):
        data = self._data()
        entries = mgr.MANAGER_GATES.resolve(data)
        self.assertEqual([spec.desc for _, _, spec in entries], [
            "hasValidAuth=true (x64, 2.43.1)",
            "unifiedLoginEnabled=false (x64, 2.43.1)",
        ])
        self.assertEqual([offset for _, offset, _ in entries], [64, 100])
        self.assertEqual(mgr.ManagerGateSet.state(entries), "unpatched")
        self.assertEqual(len(mgr.ManagerGateSet.pending_edits(entries)), 2)

        patched = bytes(apply_patches_to_data(bytearray(data), mgr.ManagerGateSet.pending_edits(entries)))
        self.assertEqual(patched[64:64 + len(VALIDATOR_X64_PATCHED)], VALIDATOR_X64_PATCHED)
        self.assertEqual(patched[100:100 + len(UNIFIED_X64_PATCHED)], UNIFIED_X64_PATCHED)

        entries = mgr.MANAGER_GATES.resolve(patched)
        self.assertEqual(mgr.ManagerGateSet.state(entries), "patched")
        self.assertEqual(mgr.ManagerGateSet.pending_edits(entries), [])

    def test_optional_unified_gate_absent_on_older_build(self):
        entries = mgr.MANAGER_GATES.resolve(self._data(with_unified=False))
        self.assertEqual(len(entries), 1)
        self.assertEqual(mgr.ManagerGateSet.state(entries), "unpatched")

    def test_partially_patched_binary_only_applies_missing_gate(self):
        partial = _placed([(64, VALIDATOR_X64_PATCHED), (100, UNIFIED_X64_ORIGINAL)])
        entries = mgr.MANAGER_GATES.resolve(partial)
        self.assertEqual(mgr.ManagerGateSet.state(entries), "unpatched")
        pending = mgr.ManagerGateSet.pending_edits(entries)
        self.assertEqual([offset for offset, _ in pending], [100])


@unittest.skipIf(mgr is None, "packaging is not installed: %s" % _IMPORT_ERROR)
class RealBinaryIntegrationTests(unittest.TestCase):
    """Optional check against a real Antigravity 2.43.1 language_server."""

    @classmethod
    def setUpClass(cls):
        cls.path = os.environ.get("AG_MANAGER_BINARY", "")
        if not cls.path:
            raise unittest.SkipTest("set AG_MANAGER_BINARY to a 2.43.1 language_server to run")

    def test_status_is_known(self):
        state, _ = mgr.get_status(self.path)
        self.assertIn(state, ("unpatched", "patched"))

    def test_scan_finds_both_gates(self):
        with open(self.path, "rb") as f:
            data = f.read()
        entries = mgr.MANAGER_GATES.resolve(data)
        self.assertEqual(len(entries), 2)
        self.assertIn(mgr.ManagerGateSet.state(entries), ("unpatched", "patched"))
        offsets = sorted(offset for _, offset, _ in entries)
        self.assertEqual(len(set(offsets)), 2)


if __name__ == "__main__":
    unittest.main()
