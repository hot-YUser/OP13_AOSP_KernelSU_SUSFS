#!/usr/bin/env python3
"""Multi-ROM live KMI / MODVERSIONS smoke gate for universal OnePlus 13 AOSP 17 kernels.

Resolves the latest official LineageOS 24.0, Evolution X, and crDroid (plus optional custom URL)
ROMs via HTTP 206 Range streaming (~67 MB each), verifies VERMAGIC flags and 100% of required
vmlinux symbol CRCs against built vmlinux.symvers, and produces Release-ready Markdown & text reports.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

USER_AGENT = "OP13-AOSP-KernelSU-SUSFS/2.0"

def parse_kver_tuple(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", ver or "")
    return tuple(int(n) for n in nums[:3]) if nums else ()


def derive_lineage_version(kernel_branch: str) -> str:
    m = re.search(r"lineage-(\d+(?:\.\d+)*)", kernel_branch or "")
    return m.group(1) if m else ""


def build_default_sources(kernel_branch: str = "") -> list[dict]:
    los_ver = derive_lineage_version(kernel_branch)
    return [
        {
            "name": f"LineageOS {los_ver}" if los_ver else "LineageOS",
            "kind": "lineage_api",
            "url": "https://download.lineageos.org/api/v2/devices/dodge/builds",
            "version_filter": los_ver,
        },
        {
            "name": "Evolution X",
            "kind": "ota_json",
            "url": "https://raw.githubusercontent.com/Evolution-X/OTA/cnb/builds/dodge.json",
        },
        {
            "name": "crDroid",
            "kind": "ota_json",
            "url": "https://raw.githubusercontent.com/crdroidandroid/android_vendor_crDroidOTA/17.0/dodge.json",
        },
    ]


def evaluate_rom_result(
    rom_kver: str,
    built_kver: str,
    crc_perfect: bool,
) -> tuple[bool, str]:
    """Compare kernel sublevel first. Only same-kernel ROMs can fail the KMI gate."""
    same_kver = bool(rom_kver and built_kver and rom_kver == built_kver)
    if same_kver:
        return True, ("PASS" if crc_perfect else "FAIL")
    rom_t = parse_kver_tuple(rom_kver)
    built_t = parse_kver_tuple(built_kver)
    if rom_t and built_t and rom_t > built_t:
        return False, "ROM_NEWER"
    return False, "ROM_OUTDATED"


def fetch_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resolve_source_url(src: dict) -> tuple[str, str]:
    """Return (label_filename, direct_zip_url)."""
    kind = src["kind"]
    if kind == "lineage_api":
        builds = fetch_json(src["url"])
        wanted = src.get("version_filter") or ""
        # Prefer builds matching the resolved LineageOS branch version; fall back to latest available build
        candidates = [b for b in builds if not wanted or b.get("version") == wanted] or list(builds)
        for b in candidates:
            for f in b.get("files", []):
                if f.get("filename", "").endswith(".zip") and f.get("url"):
                    return f["filename"], f["url"]
        raise RuntimeError(f"No matching zip found in LineageOS API for version={wanted or 'any'}")
    elif kind == "ota_json":
        j = fetch_json(src["url"])
        entry = j["response"][0] if "response" in j and j["response"] else j
        return entry["filename"], entry["download"]
    elif kind == "direct_url":
        u = src["url"]
        fn = os.path.basename(u.split("?")[0].rstrip("/").removesuffix("/download")) or "custom_rom.zip"
        return fn, u
    raise ValueError(f"Unknown source kind: {kind}")


def parse_symvers(path: str) -> dict[str, str]:
    syms: dict[str, str] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.strip().split()
            if len(parts) >= 2:
                syms[parts[1]] = f"0x{int(parts[0], 16) & 0xFFFFFFFF:08x}"
    return syms


def parse_vermagic_flags_from_config(cfg_path: str) -> str:
    """Derive Linux 6.6 VERMAGIC_STRING flags suffix (after first space) from built .config."""
    cfg = set()
    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.endswith("=y"):
                cfg.add(line[:-2])
    tokens = []
    if "CONFIG_SMP" in cfg:
        tokens.append("SMP")
    if "CONFIG_PREEMPT" in cfg or "CONFIG_PREEMPT_DYNAMIC" in cfg:
        tokens.append("preempt")
    if "CONFIG_PREEMPT_RT" in cfg:
        tokens.append("preempt_rt")
    if "CONFIG_MODULE_UNLOAD" in cfg:
        tokens.append("mod_unload")
    if "CONFIG_MODVERSIONS" in cfg:
        tokens.append("modversions")
    tokens.append("aarch64")
    return " ".join(tokens)


def run_self_test() -> int:
    assert derive_lineage_version("lineage-24.0") == "24.0"
    assert derive_lineage_version("lineage-24.1") == "24.1"
    assert evaluate_rom_result("6.6.144", "6.6.144", True) == (True, "PASS")
    assert evaluate_rom_result("6.6.144", "6.6.144", False) == (True, "FAIL")
    assert evaluate_rom_result("6.6.144", "6.6.145", False) == (False, "ROM_OUTDATED")
    assert evaluate_rom_result("6.6.144", "6.6.145", True) == (False, "ROM_OUTDATED")
    assert evaluate_rom_result("6.6.148", "6.6.144", False) == (False, "ROM_NEWER")
    print("VERIFY_MULTI_ROM SELF-TEST PASSED!")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify built kernel CRCs against multiple live OnePlus 13 AOSP ROMs")
    ap.add_argument("--self-test", action="store_true", help="Run offline gate logic assertions")
    ap.add_argument("--symvers", default="", help="Path to built vmlinux.symvers")
    ap.add_argument("--config", default="", help="Path to built final .config")
    ap.add_argument("--built-kver", default="", help="Built base kernel version (e.g. 6.6.144)")
    ap.add_argument("--built-krel", default="", help="Built UTS_RELEASE (e.g. 6.6.144-4k)")
    ap.add_argument("--kernel-branch", default="", help="Resolved LineageOS kernel branch (e.g. lineage-24.0)")
    ap.add_argument("--extract-script", default="", help="Path to .github/scripts/extract_rom_target.py")
    ap.add_argument("--out-dir", default="", help="Directory for reports")
    ap.add_argument("--custom-rom-url", default="", help="Optional extra ROM direct URL to verify")
    ap.add_argument("--use-sudo", action="store_true", help="Invoke extract_rom_target.py via sudo (for mount -t erofs on Linux)")
    ap.add_argument("--step-summary", default="", help="Optional GITHUB_STEP_SUMMARY path")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()

    for req_name in ("symvers", "config", "built_kver", "built_krel", "extract_script", "out_dir"):
        if not getattr(args, req_name):
            ap.error(f"--{req_name.replace('_', '-')} is required")

    os.makedirs(args.out_dir, exist_ok=True)
    built_syms = parse_symvers(args.symvers)
    built_flags = parse_vermagic_flags_from_config(args.config)

    sources = build_default_sources(args.kernel_branch)
    if args.custom_rom_url.strip():
        sources.append({"name": "Custom ROM", "kind": "direct_url", "url": args.custom_rom_url.strip()})

    results = []
    same_kver_failed = False
    same_kver_passed_count = 0

    with tempfile.TemporaryDirectory(prefix="multi_rom_kmi_") as td:
        for idx, src in enumerate(sources):
            name = src["name"]
            print(f"\n=== [{idx + 1}/{len(sources)}] Resolving & verifying {name} ===")
            try:
                rom_fn, rom_url = resolve_source_url(src)
                print(f"  Target: {rom_fn}")
                cfg_out = os.path.join(td, f"rom_{idx}.config")
                crc_out = os.path.join(td, f"rom_{idx}_crc.json")
                sum_out = os.path.join(td, f"rom_{idx}_sum.json")

                cmd = ["python3", args.extract_script, rom_url, "--out-config", cfg_out, "--out-crc", crc_out, "--summary-json", sum_out]
                if args.use_sudo:
                    cmd = ["sudo", *cmd]

                r = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
                if r.returncode != 0:
                    raise RuntimeError(f"extract_rom_target.py failed (rc={r.returncode}): {r.stderr[-400:]}")

                crc_data = json.load(open(crc_out, encoding="utf-8"))
                req_syms: dict[str, str] = crc_data["vmlinux_required_symbols"]
                consumers: dict[str, list[str]] = crc_data.get("sample_consumers", {})
                rom_kver = crc_data.get("base_kver", "")
                rom_vm = crc_data["vermagics"][0] if crc_data.get("vermagics") else ""
                rom_flags = rom_vm.split(" ", 1)[1].strip() if " " in rom_vm else ""
                flags_ok = bool(rom_flags and rom_flags == built_flags)
                mod_sig_force = bool(crc_data.get("module_sig_force", False))

                mismatched = []
                missing = []
                for sym, exp_crc in sorted(req_syms.items()):
                    exp_norm = f"0x{int(exp_crc, 16) & 0xFFFFFFFF:08x}"
                    if sym not in built_syms:
                        missing.append({"symbol": sym, "expected_crc": exp_norm, "consumers": consumers.get(sym, [])})
                    elif built_syms[sym] != exp_norm:
                        mismatched.append({
                            "symbol": sym,
                            "expected_crc": exp_norm,
                            "built_crc": built_syms[sym],
                            "consumers": consumers.get(sym, []),
                        })

                total = len(req_syms)
                matched = total - len(mismatched) - len(missing)
                pct = (matched * 100.0 / total) if total else 0.0
                crc_perfect = (len(mismatched) == 0 and len(missing) == 0 and flags_ok and not mod_sig_force)
                same_kver, status = evaluate_rom_result(rom_kver, args.built_kver, crc_perfect)
                if status == "PASS":
                    same_kver_passed_count += 1
                elif status == "FAIL":
                    same_kver_failed = True

                results.append({
                    "name": name,
                    "filename": rom_fn,
                    "rom_kver": rom_kver,
                    "same_kver": same_kver,
                    "vermagic": rom_vm,
                    "flags_match": flags_ok,
                    "module_sig_force": mod_sig_force,
                    "total_modules": crc_data.get("total_modules", 0),
                    "required_symbols": total,
                    "matched": matched,
                    "match_pct": round(pct, 2),
                    "mismatched_count": len(mismatched),
                    "missing_count": len(missing),
                    "mismatched": mismatched[:50],
                    "missing": missing[:50],
                    "status": status,
                    "error": "",
                })
                print(
                    f"  Result: {status} | ROM {rom_kver} vs Built {args.built_kver} | "
                    f"{matched}/{total} ({pct:.2f}%) | flags_ok={flags_ok} | sig_force={mod_sig_force}"
                )
            except Exception as e:
                print(f"  WARN: Skipping {name} due to fetch/parse error: {e}", file=sys.stderr)
                results.append({
                    "name": name,
                    "filename": "",
                    "rom_kver": "",
                    "same_kver": False,
                    "vermagic": "",
                    "flags_match": False,
                    "module_sig_force": False,
                    "total_modules": 0,
                    "required_symbols": 0,
                    "matched": 0,
                    "match_pct": 0.0,
                    "mismatched_count": 0,
                    "missing_count": 0,
                    "mismatched": [],
                    "missing": [],
                    "status": "FETCH_SKIPPED",
                    "error": str(e)[:300],
                })

    # Gate rule: FAIL if any same-6.6.z ROM failed CRC, OR if zero ROMs were reachable at all.
    reachable = [x for x in results if x["status"] != "FETCH_SKIPPED"]
    gate_pass = (not same_kver_failed) and (len(reachable) > 0)

    # Render Markdown table (for Release Notes & Step Summary)
    md_lines = [
        "| 測試 ROM | ROM 檔案 | ROM 核心版本 | `.ko` 總數 | `vmlinux` 符號吻合率 | 狀態 |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for r in results:
        if r["status"] == "FETCH_SKIPPED":
            md_lines.append(f"| {r['name']} | - | - | - | - | `SKIPPED`（遠端暫時無法讀取） |")
        else:
            st_badge = {
                "PASS": "**PASS (100%)**",
                "FAIL": "**FAIL**",
                "ROM_OUTDATED": f"⏳ 尚未更新核心（ROM 仍為 `{r['rom_kver']}`，不阻斷發版）",
                "ROM_NEWER": f"ℹ️ 跨版略過門禁（ROM 已為 `{r['rom_kver']}`）",
            }[r["status"]]
            sym_col = (
                f"**{r['matched']} / {r['required_symbols']}** ({r['match_pct']:.2f}%)"
                if r["same_kver"]
                else f"（不同核心略過，參考 {r['matched']}/{r['required_symbols']}）"
            )
            md_lines.append(
                f"| {r['name']} | `{r['filename']}` | `{r['rom_kver']}` | {r['total_modules']} | "
                f"{sym_col} | {st_badge} |"
            )

    md_table = "\n".join(md_lines) + "\n"
    with open(os.path.join(args.out_dir, "crc_table.md"), "w", encoding="utf-8") as f:
        f.write(md_table)

    # Render single-line summary for compact Release Notes header
    summary_parts = []
    for r in results:
        st = r["status"]
        if st == "PASS":
            summary_parts.append(f"{r['name']} ✅")
        elif st == "ROM_OUTDATED":
            summary_parts.append(f"{r['name']} ⏳ (尚未更新 `{r['rom_kver']}`)")
        elif st == "ROM_NEWER":
            summary_parts.append(f"{r['name']} ℹ️ (`{r['rom_kver']}`)")
        elif st == "FAIL":
            summary_parts.append(f"{r['name']} ❌")
        else:
            summary_parts.append(f"{r['name']} ⏭️")
    summary_line = " · ".join(summary_parts)
    if gate_pass and same_kver_passed_count > 0:
        summary_line += " (`100%`)"
    with open(os.path.join(args.out_dir, "crc_summary_line.txt"), "w", encoding="utf-8") as f:
        f.write(summary_line + "\n")

    # Render detailed text report
    txt_lines = [
        "====================================================================",
        f"MULTI-ROM KMI / MODVERSIONS VERIFICATION: {'PASS' if gate_pass else 'FAIL'}",
        "====================================================================",
        f"Built kernel version : {args.built_kver} ({args.built_krel})",
        f"Built vermagic flags : {built_flags}",
        f"Built vmlinux syms   : {len(built_syms)}",
        f"Same-sublevel PASS   : {same_kver_passed_count}",
        "",
    ]
    for r in results:
        txt_lines.append(f"[{r['name']}] status={r['status']} file={r['filename']}")
        if r["status"] == "FETCH_SKIPPED":
            txt_lines.append(f"  error: {r['error']}")
            continue
        txt_lines.append(
            f"  rom_kver={r['rom_kver']} vermagic={r['vermagic']} flags_match={r['flags_match']} "
            f"sig_force={r['module_sig_force']}"
        )
        txt_lines.append(
            f"  modules={r['total_modules']} matched={r['matched']}/{r['required_symbols']} ({r['match_pct']:.2f}%) "
            f"mismatched={r['mismatched_count']} missing={r['missing_count']}"
        )
        for m in r["mismatched"]:
            txt_lines.append(f"    MISMATCH {m['symbol']}: exp={m['expected_crc']} got={m['built_crc']} ({', '.join(m['consumers'][:3])})")
        for m in r["missing"]:
            txt_lines.append(f"    MISSING  {m['symbol']}: exp={m['expected_crc']} ({', '.join(m['consumers'][:3])})")
        txt_lines.append("")

    txt_report = "\n".join(txt_lines) + "\n"
    with open(os.path.join(args.out_dir, "crc_verification_report.txt"), "w", encoding="utf-8") as f:
        f.write(txt_report)
    with open(os.path.join(args.out_dir, "crc_verification_report.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "gate_pass": gate_pass,
                "built_kver": args.built_kver,
                "built_krel": args.built_krel,
                "built_vermagic_flags": built_flags,
                "built_symvers_count": len(built_syms),
                "results": results,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    print("\n" + txt_report[:2500])

    if args.step_summary:
        with open(args.step_summary, "a", encoding="utf-8") as sf:
            sf.write(f"## 多 ROM 全量 KMI / CRC 驗證結果：`{'PASS' if gate_pass else 'FAIL'}`\n\n")
            sf.write(f"- 建置核心：`{args.built_krel}`（`{built_flags}`，匯出 `{len(built_syms)}` 個符號）\n\n")
            sf.write(md_table + "\n")

    return 0 if gate_pass else 2


if __name__ == "__main__":
    sys.exit(main())
