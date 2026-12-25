import os
import re
import sys
import errno
import mmap
import shutil
import struct
import platform
import contextlib
import filecmp
from packaging.version import Version
from enum import Enum

from patcher.constants import COLOR_CYAN, MIN_ANTIGRAVITY_VERSION
from patcher.utils.console import (
    color,
    info,
    hint,
    ok,
    warn,
    err,
    step,
    print_panel,
)
from patcher.utils.file import (
    file_hash,
    file_size,
    format_bytes,
    fix_posix_permissions,
    resign_macos_bundle,
    resign_macos_binary,
    ensure_macos_writable,
)
from patcher.utils.update import handle_patch_failure
from patcher.utils.admin import terminate_processes
from patcher.utils.atomic import atomic_replace_posix, apply_patches_to_data

BAK_EXT = ".agybak"


class VersionStatus(Enum):
    OK = "ok"
    TOO_OLD = "too_old"
    NOT_FOUND = "not_found"
    PARSE_ERROR = "parse_error"


class GateNotFound(LookupError):
    """The gate signature is absent from this binary (older/newer build)."""


class GateAmbiguous(LookupError):
    """The gate signature matched more than once — refuse to guess."""


class Gate:
    def __init__(self, sig, patched, fix, offset=0, desc=""):
        self.sig = re.compile(sig, re.S)
        self.patched = re.compile(patched, re.S)
        self.fix = fix
        self.offset = offset
        self.desc = desc

    def find(self, data):
        m = self.patched.search(data)
        if m:
            return ("patched", m.start() + self.offset)
        m = self.sig.search(data)
        if not m:
            raise GateNotFound("gate signature not found (unsupported version?)")
        if self.sig.search(data, m.end()):
            raise GateAmbiguous("gate signature is not unique — refusing to guess")
        return ("unpatched", m.start() + self.offset)

    def resolve(self, data):
        """(kind, write-offset, concrete-gate). The concrete gate carries the fix bytes
        and label to apply — so a MultiGate can hand back the arch-matching sub-gate."""
        kind, off = self.find(data)
        return kind, off, self


class MultiGate:
    """One logical gate whose machine code differs per CPU arch (the Manager's auth check
    compiles to distinct amd64 vs arm64 instructions), so it declares one Gate signature
    per arch. A given binary matches exactly one — different archs share no byte pattern —
    so there's no ambiguity; the first that finds a match wins."""

    def __init__(self, *gates, desc=""):
        self.gates = gates
        self.desc = desc

    def resolve(self, data):
        err = None
        for g in self.gates:
            try:
                return g.resolve(data)
            except LookupError as e:
                err = e
        raise err or LookupError("no gate signature matched")


# language_server.exe / language_server (Go binary) auth validator gate:
# hasValidAuth=true. Concrete per-arch gates are defined below alongside the
# arm64 instruction scanner and the 2.43.1 x64 signatures.

# arm64: force hasValidAuth and remove the token-attachment branch.
#   ldrb wF,[xB,#8] ; tbz wF,#0,skip ; ldp/ldr [sp,#imm] ; stp/str [xB,#0x60]
#   -> mov wF,#1 ; strb wF,[xB,#8] ; <token attach unchanged>
# Register allocation changed across builds (2.43.x uses w4/x3 instead of
# w3/x0), so decode the instructions instead of hard-coding registers.
# Arm64 instruction masks adapted from QNIX-Dev/eligibility-antigravity-patcher
# (MIT) — see manager.py `_scan_validator_arm64_code`.


class FixedEdit:
    """Concrete fix produced by a scanner (bytes to write at the match offset)."""

    def __init__(self, fix, desc, offset=0):
        self.fix = fix
        self.desc = desc
        self.offset = offset


class Arm64ValidatorGate:
    """Register-agnostic arm64 matcher for PersonalAuthValidator.Validate."""

    # Patched form: mov wF,#1 ; strb wF,[xB,#8].  Original: ldrb wF,[xB,#8].
    _PREFILTER = re.compile(
        rb"(?=([\x20-\x3f]\x00\x80\x52.[\x20-\x23]\x00\x39|.[\x20-\x23]\x40\x39))"
    )

    def __init__(self, desc="hasValidAuth=true (arm64)"):
        self.desc = desc
        self.offset = 0
        self.fix = b""

    @staticmethod
    def _sign_extend(value, bits):
        return value - (1 << bits) if value & (1 << (bits - 1)) else value

    @staticmethod
    def _token_attach(ins2, ins3, base_reg):
        """Match the auth-token copy into [xB,#0x60] after the flag check."""
        if (ins2 & 0xFFC003E0) == 0xA94003E0:  # ldp xT1,xT2,[sp,#imm]
            t1 = ins2 & 31
            t2 = (ins2 >> 10) & 31
            return (
                t1 != 31 and t2 != 31
                and ins3 == (0xA9060000 | (t2 << 10) | (base_reg << 5) | t1)
            )
        if (ins2 & 0xFFC003E0) == 0xF94003E0:  # ldr xT1,[sp,#imm]
            t1 = ins2 & 31
            return t1 != 31 and ins3 == (0xF9003000 | (base_reg << 5) | t1)
        return False

    def resolve(self, data):
        unpatched = []
        patched = []
        limit = len(data)
        for m in self._PREFILTER.finditer(data):
            pos = m.start()
            if pos + 16 > limit:
                continue
            ins0, ins1, ins2, ins3 = struct.unpack_from("<IIII", data, pos)

            # already patched: mov wF,#1 ; strb wF,[xB,#8] ; <token attach>
            if (ins0 & 0xFFFFFFE0) == 0x52800020 and (ins1 & 0xFFFFFC00) == 0x39002000:
                flag_reg = ins0 & 31
                base_reg = (ins1 >> 5) & 31
                if (
                    base_reg == 31 or flag_reg == 31
                    or (ins1 & 31) != flag_reg
                    or not self._token_attach(ins2, ins3, base_reg)
                ):
                    continue
                patched.append(pos)
                continue

            # original: ldrb wF,[xB,#8] ; tbz wF,#0,skip ; <token attach>
            if (ins0 & 0xFFFFFC00) != 0x39402000:
                continue
            flag_reg = ins0 & 31
            base_reg = (ins0 >> 5) & 31
            if base_reg == 31 or flag_reg == 31:
                continue
            if (ins1 & 0xFFF8001F) != (0x36000000 | flag_reg):
                continue
            skip = pos + 4 + self._sign_extend((ins1 >> 5) & 0x3FFF, 14) * 4
            if not (pos + 16 <= skip < limit):
                continue
            if not self._token_attach(ins2, ins3, base_reg):
                continue
            fix = struct.pack(
                "<II",
                0x52800020 | flag_reg,               # mov wF, #1
                0x39002000 | (base_reg << 5) | flag_reg,  # strb wF, [xB, #8]
            )
            unpatched.append((pos, fix))

        if patched and unpatched:
            raise GateAmbiguous("both patched and unpatched arm64 hasValidAuth gates found")
        if patched:
            if len(patched) > 1:
                raise GateAmbiguous("arm64 hasValidAuth gate is not unique — refusing to guess")
            return ("patched", patched[0], FixedEdit(b"", self.desc))
        if unpatched:
            if len(unpatched) > 1:
                raise GateAmbiguous("arm64 hasValidAuth gate is not unique — refusing to guess")
            off, fix = unpatched[0]
            return ("unpatched", off, FixedEdit(fix, self.desc))
        raise GateNotFound("arm64 hasValidAuth gate signature not found (unsupported version?)")


# x64 legacy builds: cmp byte[rax+8],0 ; je short ;
#   mov r64,[rsp+disp8] ; mov [rax+0x60],r64
MANAGER_GATE_X64_LEGACY = Gate(
    rb"\x80\x78\x08\x00\x74.\x48\x8b.\x24.\x48\x89.\x60",
    rb"\xc6\x40\x08\x01\x90\x90\x48\x8b.\x24.\x48\x89.\x60",
    b"\xc6\x40\x08\x01\x90\x90",
    offset=0,
    desc="hasValidAuth=true (x64)",
)

# x64 Antigravity 2.43.1: the cmp/je prefix is unchanged, but the token copy
# now uses rdx with 32-bit stack displacements:
#   mov rdx,[rsp+disp32] ; mov [rax+0x60],rdx ;
#   mov rdx,[rsp+disp32] ; mov [rax+0x68],rdx
MANAGER_GATE_X64_2431 = Gate(
    rb"\x80\x78\x08\x00\x74.\x48\x8b\x94\x24....\x48\x89\x50\x60",
    rb"\xc6\x40\x08\x01\x90\x90\x48\x8b\x94\x24....\x48\x89\x50\x60",
    b"\xc6\x40\x08\x01\x90\x90",
    offset=0,
    desc="hasValidAuth=true (x64, 2.43.1)",
)

MANAGER_GATE_X64 = MultiGate(
    MANAGER_GATE_X64_LEGACY,
    MANAGER_GATE_X64_2431,
    desc="hasValidAuth=true (x64)",
)

MANAGER_GATE_ARM64 = Arm64ValidatorGate()

# Antigravity 2.40+ runs a "unified login" flow that rejects unsupported
# regions before PersonalAuthValidator.Validate is reached, so the
# hasValidAuth gate alone is not enough: authclient.unifiedLoginEnabled must
# return false. The gate is optional so builds without this signature (older
# versions) still patch as before. Antigravity 2.43.1 arm64: original entry is
# Go stack-check prologue; patched: mov w0,#0 ; ret.
UNIFIED_LOGIN_GATE_ARM64 = Gate(
    rb"\x90\x0b\x40\xf9\xff\x63\x30\xeb\x89\x05\x00\x54\xfe\x0f\x1e\xf8"
    rb"\xfd\x83\x1f\xf8\xfd\x23\x00\xd1\xe0\xa3\x00\x39\x60\x13\x01\xb0",
    rb"\x00\x00\x80\x52\xc0\x03\x5f\xd6\x89\x05\x00\x54\xfe\x0f\x1e\xf8"
    rb"\xfd\x83\x1f\xf8\xfd\x23\x00\xd1\xe0\xa3\x00\x39\x60\x13\x01\xb0",
    b"\x00\x00\x80\x52\xc0\x03\x5f\xd6",
    offset=0,
    desc="unifiedLoginEnabled=false (arm64, 2.43.1)",
)
# Antigravity 2.43.1 x64: same function, Go amd64 stack-check prologue
# (cmp rsp,[r14+0x10]; jbe ...; push rbp; ...; bool arg is saved from al).
# Patched entry: xor eax,eax ; ret (unifiedLoginEnabled -> false).
UNIFIED_LOGIN_GATE_X64 = Gate(
    rb"\x49\x3b\x66\x10\x76\x6b\x55\x48\x89\xe5\x48\x83\xec\x10\x88\x44\x24\x20",
    rb"\x31\xc0\xc3\x90\x76\x6b\x55\x48\x89\xe5\x48\x83\xec\x10\x88\x44\x24\x20",
    b"\x31\xc0\xc3\x90",
    offset=0,
    desc="unifiedLoginEnabled=false (x64, 2.43.1)",
)
# Try the gate for the host CPU architecture first. The arm64 scanner walks
# every candidate in the whole binary, so on x64 it must never be reached
# before the x64 patterns have had a chance to match.
_IS_ARM64 = platform.machine().lower() in ("arm64", "aarch64")

UNIFIED_LOGIN_GATE = MultiGate(
    *((UNIFIED_LOGIN_GATE_ARM64, UNIFIED_LOGIN_GATE_X64) if _IS_ARM64
      else (UNIFIED_LOGIN_GATE_X64, UNIFIED_LOGIN_GATE_ARM64)),
    desc="unifiedLoginEnabled=false",
)

MANAGER_GATE = MultiGate(
    *((MANAGER_GATE_ARM64, MANAGER_GATE_X64) if _IS_ARM64
      else (MANAGER_GATE_X64, MANAGER_GATE_ARM64)),
    desc="hasValidAuth=true",
)


class ManagerGateSet:
    """All gates that together make up the desktop Manager patch.

    `hasValidAuth` is required; `unifiedLoginEnabled` is optional and only
    present on Antigravity 2.40+ builds.
    """

    def __init__(self, required, optional=()):
        self.required = required
        self.optional = tuple(optional)

    def resolve(self, data):
        """Return [(state, offset, gate)] for every applicable gate."""
        entries = [self.required.resolve(data)]
        for gate in self.optional:
            try:
                entries.append(gate.resolve(data))
            except GateNotFound:
                continue
        return entries

    @staticmethod
    def state(entries):
        return "patched" if all(s == "patched" for s, _, _ in entries) else "unpatched"

    @staticmethod
    def pending_edits(entries):
        return [(off, g) for s, off, g in entries if s == "unpatched"]

    @staticmethod
    def describe(entries):
        return "; ".join(f"{g.desc} @ 0x{off:x}" for _, off, g in entries)


MANAGER_GATES = ManagerGateSet(MANAGER_GATE, optional=(UNIFIED_LOGIN_GATE,))


from patcher.manager.discovery import find_asar_relative_to_manager, read_package_json_from_asar

def check_antigravity_version(asar_path):
    ver_str = read_package_json_from_asar(asar_path)
    if ver_str is None:
        return VersionStatus.NOT_FOUND, None

    try:
        detected = Version(ver_str)
        minimum = Version(MIN_ANTIGRAVITY_VERSION)
        status = VersionStatus.OK if detected >= minimum else VersionStatus.TOO_OLD
        return status, ver_str
    except Exception:
        return VersionStatus.PARSE_ERROR, ver_str


@contextlib.contextmanager
def _scan_data(f):
    # Reading a modified signed Mach-O through mmap can cause an uncatchable
    # CODESIGNING SIGKILL on macOS, including during post-write verification.
    if sys.platform == "darwin":
        f.seek(0)
        yield f.read()
        return
    if os.fstat(f.fileno()).st_size == 0:
        yield b""
        return
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        yield mm
    finally:
        mm.close()


@contextlib.contextmanager
def _mapped(path):
    """Read-only bytes-view для сканирования сигнатур.

    На macOS не маппит страницы подписанного файла (SIGKILL-риск),
    а читает через _scan_data; на остальных ОС — zero-copy mmap."""
    with open(path, "rb") as f:
        with _scan_data(f) as data:
            yield data


def is_locked(path):
    """
    True, если файл занят (приложение запущено).

    На POSIX замена файла через os.replace возможна даже при работающем процессе,
    поэтому блокирующим считаем только Windows.

    Примечание: на POSIX это не гарантирует, что файл не используется.
    Если нужна проверка на занятость, требуется более сложная логика
    (например, проверка процессов или файловые блокировки).
    """
    if os.name != "nt":
        return False

    try:
        with open(path, "r+b"):
            return False
    except OSError:
        return True


def get_status(path):
    if not path or not os.path.isfile(path):
        return ("unknown", None)
    try:
        with _mapped(path) as d:
            try:
                entries = MANAGER_GATES.resolve(d)
            except LookupError:
                return ("unknown", None)
            return (ManagerGateSet.state(entries), entries[0][2])
    except OSError:
        return ("unknown", None)


def is_already_patched(path):
    return get_status(path)[0] == "patched"


def _make_backup(path):
    bak = path + BAK_EXT
    if os.path.exists(bak):
        if filecmp.cmp(path, bak, shallow=False):
            return
        info(f"Backup is stale (app updated) — refreshing {os.path.basename(path)}{BAK_EXT}")
    else:
        info(f"Creating backup -> {os.path.basename(path)}{BAK_EXT}")
    if sys.platform == "darwin":
        # Файлы внутри .app часто несут uchg-флаг: даже root получает
        # Errno 1 Operation not permitted при copy2 без предварительного chflags.
        ensure_macos_writable(path)
    try:
        shutil.copy2(path, bak)
    except (PermissionError, OSError) as e:
        # EPERM (errno 1) на macOS — почти всегда immutable-флаг/владелец.
        # Одна повторная попытка после снятия флагов, затем проброс наружу,
        # где do_patch_manager покажет понятную подсказку вместо traceback.
        need_retry = (
            sys.platform == "darwin"
            and isinstance(e, OSError)
            and e.errno in (errno.EPERM, errno.EACCES)
        )
        if need_retry:
            warn("Backup blocked by macOS flags, retrying after removing flags...")
            ensure_macos_writable(path)
            shutil.copy2(path, bak)
        else:
            raise
    fix_posix_permissions(bak)
    ok(f"Backup: {os.path.basename(bak)} ({format_bytes(file_size(bak))})")


def do_patch_manager(path):
    from patcher.cli import confirmed
    from patcher.utils.captcha import confirm_with_captcha

    if not path or not os.path.isfile(path):
        from patcher.cli import offer_download_and_block
        offer_download_and_block("Antigravity 2.0")
        return

    hash_before = file_hash(path)
    info(f"Target: {color(path, COLOR_CYAN)}")
    hint(f"Size: {color(format_bytes(file_size(path)), COLOR_CYAN)}")

    # Проверка версии Antigravity (считывается из package.json в app.asar)
    asar_path = find_asar_relative_to_manager(path)
    if asar_path:
        ver_status, ver_str = check_antigravity_version(asar_path)
        if ver_status == VersionStatus.TOO_OLD:
            err(f"Unsupported version: {ver_str}")
            err(f"Minimum required: {MIN_ANTIGRAVITY_VERSION}")
            hint("Please update Antigravity and try again.")
            if not confirmed("Proceed anyway?"):
                return
        elif ver_status == VersionStatus.NOT_FOUND:
            warn("Could not detect Antigravity version (package.json not found in ASAR).")
            if not confirmed("Proceed without version check?"):
                return
        elif ver_status == VersionStatus.PARSE_ERROR:
            warn(f"Could not parse version string: {ver_str}")
            if not confirmed("Proceed anyway?"):
                return
    print()

    write_success = False
    off = 0
    for attempt in range(2):
        if is_locked(path):
            if attempt == 0:
                warn("Binary is locked (Antigravity Manager is running).")
                if confirmed("Would you like to automatically close running Antigravity processes and retry?"):
                    terminate_processes(["Antigravity", "Antigravity IDE", "antigravity", "antigravity-ide", "language_server"])
                    import time
                    time.sleep(1.5)
                    continue
            err("File is locked — close the app first.")
            return

        entries = None
        try:
            with _mapped(path) as d:
                try:
                    entries = MANAGER_GATES.resolve(d)
                except LookupError as e:
                    err(f"{e}")
                    handle_patch_failure()
                    return
                if ManagerGateSet.state(entries) == "patched":
                    hint("Antigravity Manager already patched.")
                    if not confirm_with_captcha("Apply patch anyway?"):
                        return
        except OSError as e:
            err(f"Read error: {e}")
            return

        pending = ManagerGateSet.pending_edits(entries)

        try:
            _make_backup(path)
        except (PermissionError, OSError) as e:
            err(f"Backup error: {e}")
            if sys.platform == "darwin":
                hint("macOS blocked writing inside Antigravity.app (Errno 1 Operation not permitted).")
                hint("Close Antigravity, then re-run the patcher with sudo:")
                hint("  sudo python main.py   (or sudo ./Open_AG_Patcher)")
                hint("If it still fails: ls -lO shows 'uchg' flag -> patcher already tried 'chflags nouchg'.")
            else:
                hint("No write access — re-run as admin/root and close Antigravity first.")
            handle_patch_failure()
            return

        try:
            if os.name == "nt":
                # Windows: прямая запись с проверкой блокировки
                with open(path, "r+b") as f:
                    bdata = bytearray(f.read())

                    # Валидация (offset, границы, размер) и применение патча
                    bdata = apply_patches_to_data(bdata, pending)

                    f.seek(0)
                    f.write(bdata)
                    f.flush()
                    os.fsync(f.fileno())
            else:
                # POSIX: атомарная замена через временный файл
                with open(path, "rb") as f:
                    bdata = bytearray(f.read())

                # Валидация (offset, границы, размер) и применение патча
                bdata = apply_patches_to_data(bdata, pending)

                # Атомарная замена с безопасным временным файлом
                # (на macOS каталог .app может нести uchg — снимаем перед mkstemp)
                if sys.platform == "darwin":
                    ensure_macos_writable(path)
                atomic_replace_posix(path, bytes(bdata))

            write_success = True
            break
        except PermissionError as e:
            if attempt == 0:
                if sys.platform == "darwin":
                    warn(f"Write blocked by macOS (flags/owner): {e}")
                    ensure_macos_writable(path)
                    import time
                    time.sleep(0.5)
                    continue
                warn(f"Permission denied (file locked): {e}")
                if confirmed("Would you like to automatically close running processes and retry?"):
                    terminate_processes(["Antigravity", "Antigravity IDE", "antigravity", "antigravity-ide", "language_server"])
                    import time
                    time.sleep(1.5)
                    continue
            err(f"Write error (Permission denied): {e}")
            if sys.platform == "darwin":
                hint("Close Antigravity and re-run with sudo: sudo python main.py")
            handle_patch_failure()
            return
        except OSError as e:
            # EPERM вне PermissionError (на всякий случай) — та же подсказка про sudo/флаги
            if e.errno in (errno.EPERM, errno.EACCES) and attempt == 0 and sys.platform == "darwin":
                warn(f"Write blocked by macOS (flags/owner): {e}")
                ensure_macos_writable(path)
                import time
                time.sleep(0.5)
                continue
            err(f"Write error: {e}")
            handle_patch_failure()
            return
        except Exception as e:
            err(f"Write error: {e}")
            handle_patch_failure()
            return

    if not write_success:
        handle_patch_failure()
        return

    hash_after = file_hash(path)
    resign_macos_binary(path)
    resign_macos_bundle(path)

    print()
    gate_desc = ManagerGateSet.describe(entries)
    step("Patch manager binary", True, gate_desc)
    print()
    panel_rows = [
        ("Target", os.path.basename(path)),
        ("Gate", gate_desc),
    ]
    if hash_before and hash_after:
        panel_rows.append(("Before", f"{hash_before[:8]}...{hash_before[56:]}"))
        panel_rows.append(("After", f"{hash_after[:8]}...{hash_after[56:]}"))
    print_panel("PATCH COMPLETE", panel_rows)
    hint("Restart Antigravity/Antigravity IDE for the changes to take effect.")


def do_restore_manager(path):
    from patcher.cli import confirmed

    if not os.path.isfile(path):
        err(f"Target is not a file: {path}")
        return

    bak = path + BAK_EXT
    if not os.path.exists(bak):
        warn(f"No backup for {os.path.basename(path)} (nothing to restore).")
        return

    status, _ = get_status(path)
    if status != "patched":
        warn("Manager is not patched — skipping restore (backup may be a different build).")
        if not confirmed("Restore from backup anyway?"):
            hint("Restore cancelled.")
            return

    if is_locked(path):
        err("Binary is locked — close the app first.")
        return

    if not confirmed("Restore Manager from backup?"):
        hint("Restore cancelled.")
        return

    hash_before = file_hash(path)
    try:
        if os.name == "nt":
            shutil.copy2(bak, path)
        else:
            # Читаем бэкап в память
            with open(bak, "rb") as f:
                bak_data = f.read()

            # Атомарная замена с метаданными из бэкапа
            atomic_replace_posix(path, bak_data, meta_source=bak)

        fix_posix_permissions(path)
    except Exception as e:
        err(f"Restore error: {e}")
        return

    hash_after = file_hash(path)
    resign_macos_binary(path)
    resign_macos_bundle(path)

    print()
    panel_rows = [("Target", os.path.basename(path))]
    if hash_before and hash_after and hash_before != hash_after:
        panel_rows.append(("Before", f"{hash_before[:8]}...{hash_before[56:]}"))
        panel_rows.append(("After", f"{hash_after[:8]}...{hash_after[56:]}"))
    print_panel("RESTORE COMPLETE", panel_rows)
