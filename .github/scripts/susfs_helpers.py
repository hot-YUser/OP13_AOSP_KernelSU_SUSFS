#!/usr/bin/env python3
"""WildKernels-aligned SUSFS & multi-Root integration helpers for Linux 6.6+.

Subcommands (1:1 aligned with WildKernels/GKI_KernelSU_SUSFS):
  guard-priority-helpers <fs/susfs.c>
  restore-context        <patch_file> <kernel_tree>
  fix-selinux-hide       <root_dir>
  trim-sukisu-managers   <sukisu_dir>
  adapt-ksu-10-patch     <patch_file> <ksu_dir>
  self-test
"""

from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile


def die(msg: str) -> None:
    sys.exit(f"ERROR: {msg}")


# ---------------------------------------------------------------------------
# 1. guard-priority-helpers (mirrors WildKernels susfs_guard_priority_helpers.py)
# ---------------------------------------------------------------------------
_SWITCH_SIG = "static struct cred *susfs_switch_to_ksu_domain(void) {"
_SWITCH_NEW = "static struct cred * __maybe_unused susfs_switch_to_ksu_domain(void) {"
_RESTORE_SIG = "static void susfs_restore_creds(struct cred *orig_cred) {"
_RESTORE_NEW = "static void __maybe_unused susfs_restore_creds(struct cred *orig_cred) {"


def cmd_guard_priority_helpers(path: str) -> None:
    p = pathlib.Path(path)
    if not p.is_file():
        die(f"{path}: not found")
    src = p.read_text(encoding="utf-8", errors="replace")
    orig = src
    notes = []

    if _SWITCH_SIG in src:
        src = src.replace(_SWITCH_SIG, _SWITCH_NEW, 1)
        notes.append("susfs_switch_to_ksu_domain -> __maybe_unused")
    if _RESTORE_SIG in src:
        src = src.replace(_RESTORE_SIG, _RESTORE_NEW, 1)
        notes.append("susfs_restore_creds -> __maybe_unused")

    if src == orig:
        print("  susfs.c: credential helpers already guarded or absent (no-op)")
        return

    p.write_text(src, encoding="utf-8")
    check = p.read_text(encoding="utf-8", errors="replace")
    for sig, target in ((_SWITCH_SIG, _SWITCH_NEW), (_RESTORE_SIG, _RESTORE_NEW)):
        if sig in orig and target not in check:
            die(f"post-write check failed for {target}")
    print("  susfs.c: " + "; ".join(notes))


# ---------------------------------------------------------------------------
# 2. restore-context (mirrors WildKernels susfs_restore_context.py)
# ---------------------------------------------------------------------------
_ANY_INCLUDE = re.compile(r'^#include\s+(?P<inc><[^>]+>|"[^"]+")')
_TRACE_HOOK_INCLUDE = re.compile(r"^#include\s+<trace/hooks/[^>]+>")


def _first_hunk_context_includes(hunk_lines: list[str]) -> list[str]:
    out = []
    for line in hunk_lines:
        if line[:1] != " ":
            continue
        m = _ANY_INCLUDE.match(line[1:].strip())
        if m:
            out.append(m.group("inc"))
    return out


def _parse_patch_first_hunks(text: str) -> dict[str, list[str]]:
    files: dict[str, list[str]] = {}
    cur = None
    hunk: list[str] = []
    in_first = False

    def flush() -> None:
        nonlocal hunk, in_first
        if cur is not None and in_first:
            incs = _first_hunk_context_includes(hunk)
            if incs:
                files[cur] = incs
        hunk = []
        in_first = False

    for line in text.splitlines():
        if line.startswith("diff --git "):
            flush()
            m = re.match(r"diff --git a/(\S+) b/", line)
            cur = m.group(1) if m else None
            continue
        if line.startswith("@@"):
            if in_first:
                flush()
                cur = None
                continue
            in_first = True
            continue
        if in_first:
            hunk.append(line)
    flush()
    return files


def _ensure_stub(tree: pathlib.Path, inc: str) -> pathlib.Path | None:
    rel = inc.strip("<>")
    header = tree / "include" / rel
    if header.exists():
        return None
    header.parent.mkdir(parents=True, exist_ok=True)
    guard = "_SUSFS_CONTEXT_STUB_" + re.sub(r"\W", "_", rel).upper()
    header.write_text(
        f"/* Stub created for SUSFS hunk context only; no symbols used. */\n"
        f"#ifndef {guard}\n#define {guard}\n#endif\n",
        encoding="utf-8",
    )
    return header


def cmd_restore_context(patch_file: str, tree_dir: str) -> None:
    patch_path = pathlib.Path(patch_file)
    tree = pathlib.Path(tree_dir)
    if not patch_path.is_file():
        die(f"{patch_file}: not found")
    plan = _parse_patch_first_hunks(patch_path.read_text(encoding="utf-8", errors="replace"))

    added, stubbed = [], []
    for rel, includes in plan.items():
        if not any(_TRACE_HOOK_INCLUDE.match("#include " + i) for i in includes):
            continue
        target = tree / rel
        if not target.is_file():
            continue
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        present = [ln.strip() for ln in lines]

        changed = False
        cursor = 0
        for inc in includes:
            want = f"#include {inc}"
            try:
                idx = present.index(want, cursor)
            except ValueError:
                idx = None
            if idx is not None:
                cursor = idx + 1
                continue
            if not _TRACE_HOOK_INCLUDE.match("#include " + inc):
                continue
            lines.insert(cursor, want + "\n")
            present.insert(cursor, want)
            added.append(f"{rel}: {want}")
            stub = _ensure_stub(tree, inc)
            if stub:
                stubbed.append(str(stub.relative_to(tree)))
            cursor += 1
            changed = True
        if changed:
            target.write_text("".join(lines), encoding="utf-8")

    for a in added:
        print(f"  context restored : {a}")
    for s in stubbed:
        print(f"  stub header made : {s}")
    if not added and not stubbed:
        print("  context already complete (no-op)")


# ---------------------------------------------------------------------------
# 3. fix-selinux-hide (mirrors WildKernels susfs/action.yml 6.6+ selinux_hide fix)
# ---------------------------------------------------------------------------
def cmd_fix_selinux_hide(search_root: str) -> None:
    root = pathlib.Path(search_root)
    if not root.exists():
        die(f"{search_root}: not found")
    files = [p for p in root.rglob("selinux_hide.c") if ".git" not in p.parts]
    if not files:
        print(f"  no selinux_hide.c under {search_root} (no-op)")
        return

    for f in files:
        src = f.read_text(encoding="utf-8", errors="replace")
        orig = src
        notes = []

        if "extern void security_dump_masked_av_fn" in src:
            # Extern-function form (after 10_enable_susfs_for_ksu.patch on tiann/KernelSU)
            src = src.replace("if (security_dump_masked_av_fn)", "if (&security_dump_masked_av_fn)")
            src = src.replace("if (security_dump_masked_av_fn != NULL)", "if (&security_dump_masked_av_fn != NULL)")
            src = src.replace("if (context_struct_compute_av_fn)", "if (&context_struct_compute_av_fn)")
            src = src.replace("if (context_struct_compute_av_fn != NULL)", "if (&context_struct_compute_av_fn != NULL)")
            notes.append("extern-function &form")
        elif "if (security_dump_masked_av_fn)" in src or "if (context_struct_compute_av_fn)" in src:
            src = src.replace("if (security_dump_masked_av_fn)", "if (security_dump_masked_av_fn != NULL)")
            src = src.replace("if (context_struct_compute_av_fn)", "if (context_struct_compute_av_fn != NULL)")
            notes.append("pointer != NULL form")

        if re.search(r"^static int security_context_to_sid_with_policy", src, re.MULTILINE):
            src = re.sub(r"^static int security_context_to_sid_with_policy", "int security_context_to_sid_with_policy", src, flags=re.MULTILINE)
            src = re.sub(r"^static int security_sid_to_context_with_policy", "int security_sid_to_context_with_policy", src, flags=re.MULTILINE)
            src = re.sub(r"^static void security_compute_av_user_with_policy", "void security_compute_av_user_with_policy", src, flags=re.MULTILINE)
            src = re.sub(r"^static void __nocfi security_compute_av_user_with_policy", "void __nocfi security_compute_av_user_with_policy", src, flags=re.MULTILINE)
            notes.append("stripped static from policy helpers")

        if src != orig:
            f.write_text(src, encoding="utf-8")
            print(f"  patched {f}: {', '.join(notes)}")
        else:
            print(f"  {f}: already clean (no-op)")


# ---------------------------------------------------------------------------
# 4. trim-sukisu-managers (mirrors WildKernels trim_sukisu_managers.py)
# ---------------------------------------------------------------------------
_SUKISU_HASH = "947ae944f3de4ed4c21a7e4f7953ecf351bfa2b36239da37a34111ad29993eef"
_ROW_RE = re.compile(
    r'^(?P<indent>\s*)'
    r'(?P<braces>\{\s*(?:0x[0-9a-fA-F]+|\d+)\s*,\s*"[0-9a-fA-F]{64}"\s*\})'
    r'\s*,?\s*'
    r'(?P<comment>//\s*(?P<name>\S+))?\s*$'
)
_TABLE_START_RE = re.compile(r"apk_sign_keys\[\]\s*=\s*\{\s*$")


def _table_bounds(lines: list[str], what: str) -> tuple[int, int]:
    starts = [i for i, ln in enumerate(lines) if _TABLE_START_RE.search(ln)]
    if len(starts) != 1:
        die(f"{what}: expected 1 apk_sign_keys[] table, found {len(starts)}")
    start = starts[0]
    for i in range(start + 1, len(lines)):
        if lines[i].strip().startswith("}"):
            return start, i
    die(f"{what}: closing brace of apk_sign_keys[] not found")


def cmd_trim_sukisu_managers(sukisu_dir: str) -> None:
    path = pathlib.Path(sukisu_dir) / "kernel" / "manager" / "apk_sign.c"
    if not path.is_file():
        print(f"  {path}: not found (skipping trim)")
        return
    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    start, end = _table_bounds(lines, "pre-write")
    rows = [i for i in range(start + 1, end) if _ROW_RE.match(lines[i])]
    if len(rows) <= 1:
        print(f"  {path}: already single-manager ({len(rows)} row)")
        return
    keep = [i for i in rows if _SUKISU_HASH in lines[i]]
    if len(keep) != 1:
        die(f"expected exactly 1 SukiSU cert row ({_SUKISU_HASH[:8]}...), found {len(keep)}")
    m = _ROW_RE.match(lines[keep[0]])
    assert m is not None
    kept_row = f"{m.group('indent')}{m.group('braces')}," + (f" {m.group('comment')}" if m.group("comment") else "")

    out = []
    dropped = 0
    for i, ln in enumerate(lines):
        if i == keep[0]:
            out.append(kept_row)
        elif i in rows:
            dropped += 1
        else:
            out.append(ln)
    text = "\n".join(out)
    path.write_text(text, encoding="utf-8")

    check = path.read_text(encoding="utf-8", errors="replace").split("\n")
    cs, ce = _table_bounds(check, "post-write")
    rem = [i for i in range(cs + 1, ce) if _ROW_RE.match(check[i])]
    if len(rem) != 1 or _SUKISU_HASH not in check[rem[0]]:
        die("post-write check failed on SukiSU apk_sign_keys[]")
    print(f"  SukiSU manager table trimmed: {len(rows)} -> 1 (dropped {dropped})")


# ---------------------------------------------------------------------------
# 5. adapt-ksu-10-patch (tiann/KernelSU #4067 allowlist.c layout adapter)
# ---------------------------------------------------------------------------
_NEW_ALLOWLIST_SIG = (
    "bool ksu_uid_should_umount(uid_t uid)\n"
    "{\n"
    "    if (likely(ksu_is_manager_appid_valid()) && unlikely(ksu_get_manager_appid() == uid % PER_USER_RANGE)) {\n"
)
_OLD_ALLOWLIST_HUNK_RE = re.compile(
    r"@@ -\d+,10 \+\d+,7 @@ bool ksu_uid_should_umount\(uid_t uid\)\n"
    r" \{\n"
    r"     struct app_profile \*profile;\n"
    r"     bool res;\n"
    r"(-    if \(likely\(ksu_is_manager_appid_valid\(\)\) && unlikely\(ksu_get_manager_appid\(\) == uid % PER_USER_RANGE\)\) \{\n"
    r"-        // we should not umount on manager!\n"
    r"-        return false;\n"
    r"-    \}\n"
    r"\+\n"
    r" #ifdef CONFIG_KSU_DISABLE_POLICY\n"
    r"     return !__ksu_is_allow_uid\(uid\);\n"
    r" #else\n)"
)


def cmd_adapt_ksu_10_patch(patch_file: str, ksu_dir: str) -> None:
    patch_path = pathlib.Path(patch_file)
    if not patch_path.is_file():
        die(f"{patch_file}: not found")
    allow_path = pathlib.Path(ksu_dir) / "kernel" / "policy" / "allowlist.c"
    if not allow_path.is_file():
        print(f"  {allow_path}: not found (no-op)")
        return

    allow_src = allow_path.read_text(encoding="utf-8", errors="replace")
    sig_pos = allow_src.find(_NEW_ALLOWLIST_SIG)
    if sig_pos == -1:
        print("  allowlist.c uses pre-#4067 layout (no-op)")
        return

    patch_src = patch_path.read_text(encoding="utf-8", errors="replace")
    m = _OLD_ALLOWLIST_HUNK_RE.search(patch_src)
    if not m:
        print("  10_enable_susfs_for_ksu.patch already synced with allowlist.c (no-op)")
        return

    # 1-indexed line number of the opening '{' right below bool ksu_uid_should_umount(...)
    brace_line = allow_src[:sig_pos].count("\n") + 2
    replacement = (
        f"@@ -{brace_line},8 +{brace_line},5 @@ bool ksu_uid_should_umount(uid_t uid)\n"
        f" {{\n"
        f"{m.group(1)}"
    )
    new_patch = patch_src[: m.start()] + replacement + patch_src[m.end() :]
    patch_path.write_text(new_patch, encoding="utf-8")
    print(f"  adapted 10_enable_susfs_for_ksu.patch allowlist.c hunk for KernelSU #4067 (line {brace_line})")


# ---------------------------------------------------------------------------
# Minimal runnable self-test (no external test framework)
# ---------------------------------------------------------------------------
def cmd_self_test() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td)

        # 1. guard-priority-helpers
        sf = p / "susfs.c"
        sf.write_text(f"{_SWITCH_SIG}\n  return NULL;\n}}\n{_RESTORE_SIG}\n}}\n", encoding="utf-8")
        cmd_guard_priority_helpers(str(sf))
        out1 = sf.read_text(encoding="utf-8")
        assert _SWITCH_NEW in out1 and _RESTORE_NEW in out1
        cmd_guard_priority_helpers(str(sf))  # idempotent

        # 2. restore-context
        kt = p / "kernel"
        (kt / "fs").mkdir(parents=True)
        (kt / "fs" / "namespace.c").write_text("#include <linux/fs.h>\nint x;\n", encoding="utf-8")
        pf = p / "50.patch"
        pf.write_text(
            "diff --git a/fs/namespace.c b/fs/namespace.c\n"
            "@@ -1,3 +1,4 @@\n"
            " #include <linux/fs.h>\n"
            " #include <trace/hooks/foo.h>\n"
            "+#include <linux/susfs.h>\n",
            encoding="utf-8",
        )
        cmd_restore_context(str(pf), str(kt))
        assert "#include <trace/hooks/foo.h>" in (kt / "fs" / "namespace.c").read_text(encoding="utf-8")
        assert (kt / "include" / "trace" / "hooks" / "foo.h").is_file()

        # 3. fix-selinux-hide (both forms + static __nocfi)
        rd1 = p / "ksu_ext"
        rd1.mkdir()
        (rd1 / "selinux_hide.c").write_text(
            "extern void security_dump_masked_av_fn(void);\n"
            "static int security_context_to_sid_with_policy(void);\n"
            "static void __nocfi security_compute_av_user_with_policy(void) {}\n"
            "void f(void) { if (security_dump_masked_av_fn) {} }\n",
            encoding="utf-8",
        )
        cmd_fix_selinux_hide(str(rd1))
        out3 = (rd1 / "selinux_hide.c").read_text(encoding="utf-8")
        assert "if (&security_dump_masked_av_fn)" in out3
        assert "\nint security_context_to_sid_with_policy(" in out3
        assert "\nvoid __nocfi security_compute_av_user_with_policy(" in out3

        # 4. trim-sukisu-managers
        sk = p / "sukisu" / "kernel" / "manager"
        sk.mkdir(parents=True)
        (sk / "apk_sign.c").write_text(
            "static struct k apk_sign_keys[] = {\n"
            f'    {{ 0x35c, "{_SUKISU_HASH}" }}, // SukiSU\n'
            '    { 0x033b, "c371061b19d8c7d7d6133c6a9bafe198fa944e50c1b31c9d8daa8d7f1fc2d2d6" }, // KSU\n'
            "};\n",
            encoding="utf-8",
        )
        cmd_trim_sukisu_managers(str(p / "sukisu"))
        out4 = (sk / "apk_sign.c").read_text(encoding="utf-8")
        assert _SUKISU_HASH in out4 and "c371061b" not in out4

        # 5. adapt-ksu-10-patch (KernelSU #4067 allowlist.c hunk)
        kp = p / "ksu" / "kernel" / "policy"
        kp.mkdir(parents=True)
        (kp / "allowlist.c").write_text(
            "// header\n\n"
            + _NEW_ALLOWLIST_SIG
            + "        // we should not umount on manager!\n"
            + "        return false;\n"
            + "    }\n"
            + "#ifdef CONFIG_KSU_DISABLE_POLICY\n"
            + "    return !__ksu_is_allow_uid(uid);\n"
            + "#else\n"
            + "    struct app_profile *profile;\n"
            + "    bool res;\n"
            + "#endif\n}\n",
            encoding="utf-8",
        )
        p10 = p / "10.patch"
        p10.write_text(
            "diff --git a/kernel/policy/allowlist.c b/kernel/policy/allowlist.c\n"
            "--- a/kernel/policy/allowlist.c\n"
            "+++ b/kernel/policy/allowlist.c\n"
            "@@ -291,10 +291,7 @@ bool ksu_uid_should_umount(uid_t uid)\n"
            " {\n"
            "     struct app_profile *profile;\n"
            "     bool res;\n"
            "-    if (likely(ksu_is_manager_appid_valid()) && unlikely(ksu_get_manager_appid() == uid % PER_USER_RANGE)) {\n"
            "-        // we should not umount on manager!\n"
            "-        return false;\n"
            "-    }\n"
            "+\n"
            " #ifdef CONFIG_KSU_DISABLE_POLICY\n"
            "     return !__ksu_is_allow_uid(uid);\n"
            " #else\n",
            encoding="utf-8",
        )
        cmd_adapt_ksu_10_patch(str(p10), str(p / "ksu"))
        out5 = p10.read_text(encoding="utf-8")
        assert "@@ -4,8 +4,5 @@ bool ksu_uid_should_umount(uid_t uid)\n {\n-    if (likely(" in out5
        assert "struct app_profile *profile;" not in out5
        cmd_adapt_ksu_10_patch(str(p10), str(p / "ksu"))  # idempotent no-op
        assert p10.read_text(encoding="utf-8") == out5

    print("ALL SELF-TESTS PASSED!")


def main() -> None:
    if len(sys.argv) < 2:
        die(__doc__ or "missing subcommand")
    cmd = sys.argv[1]
    if cmd == "guard-priority-helpers" and len(sys.argv) == 3:
        cmd_guard_priority_helpers(sys.argv[2])
    elif cmd == "restore-context" and len(sys.argv) == 4:
        cmd_restore_context(sys.argv[2], sys.argv[3])
    elif cmd == "fix-selinux-hide" and len(sys.argv) == 3:
        cmd_fix_selinux_hide(sys.argv[2])
    elif cmd == "trim-sukisu-managers" and len(sys.argv) == 3:
        cmd_trim_sukisu_managers(sys.argv[2])
    elif cmd == "adapt-ksu-10-patch" and len(sys.argv) == 4:
        cmd_adapt_ksu_10_patch(sys.argv[2], sys.argv[3])
    elif cmd == "self-test":
        cmd_self_test()
    else:
        die(f"invalid arguments for '{cmd}'")


if __name__ == "__main__":
    main()
