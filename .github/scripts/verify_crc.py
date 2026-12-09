#!/usr/bin/env python3
"""Verify built vmlinux.symvers CRCs and UTS_RELEASE against stock ROM .ko requirements."""

import argparse
import json
import os
import re
import sys


def parse_utsrelease(uts_path: str) -> str:
    if not os.path.isfile(uts_path):
        return ""
    with open(uts_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    m = re.search(r'#define\s+UTS_RELEASE\s+"([^"]+)"', text)
    return m.group(1) if m else ""


def parse_symvers(symvers_path: str) -> dict[str, tuple[str, str]]:
    """Return {symbol: (crc_hex_lower, module_name)}."""
    syms: dict[str, tuple[str, str]] = {}
    with open(symvers_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                parts = line.split()
            if len(parts) < 3:
                continue
            crc_raw, sym_name, mod_name = parts[0], parts[1], parts[2]
            crc_val = int(crc_raw, 16) & 0xFFFFFFFF
            syms[sym_name] = (f"0x{crc_val:08x}", mod_name)
    return syms


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify vmlinux KMI CRCs against target ROM modules")
    parser.add_argument("--symvers", required=True, help="Path to built vmlinux.symvers or Module.symvers")
    parser.add_argument("--required", required=True, help="Path to target ROM required_crcs.json")
    parser.add_argument("--uts", required=True, help="Path to include/generated/utsrelease.h")
    parser.add_argument("--out-dir", required=True, help="Directory to write crc_report.txt & crc_report.json")
    parser.add_argument("--step-summary", default="", help="Optional path to GITHUB_STEP_SUMMARY")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)

    with open(args.required, "r", encoding="utf-8") as f:
        req_data = json.load(f)

    built_uts = parse_utsrelease(args.uts)
    expected_vermagics = req_data.get("vermagics", [])
    expected_uts = expected_vermagics[0].split()[0] if expected_vermagics else ""
    uts_ok = bool(built_uts and expected_uts and built_uts == expected_uts)

    built_syms = parse_symvers(args.symvers)
    required_syms: dict[str, str] = req_data["vmlinux_required_symbols"]
    consumers: dict[str, list[str]] = req_data.get("sample_consumers", {})

    matched = []
    mismatched = []
    missing = []

    for sym, exp_crc in sorted(required_syms.items()):
        exp_norm = f"0x{int(exp_crc, 16) & 0xFFFFFFFF:08x}"
        if sym not in built_syms:
            missing.append({
                "symbol": sym,
                "expected_crc": exp_norm,
                "consumers": consumers.get(sym, []),
            })
        else:
            got_crc, exporter = built_syms[sym]
            if got_crc == exp_norm:
                matched.append(sym)
            else:
                mismatched.append({
                    "symbol": sym,
                    "expected_crc": exp_norm,
                    "built_crc": got_crc,
                    "exporter": exporter,
                    "consumers": consumers.get(sym, []),
                })

    total = len(required_syms)
    match_pct = (len(matched) / total * 100.0) if total else 0.0
    overall_pass = uts_ok and len(mismatched) == 0 and len(missing) == 0

    affected_modules = sorted({
        mod
        for entry in (mismatched + missing)
        for mod in entry.get("consumers", [])
    })

    report = {
        "status": "PASS" if overall_pass else "FAIL",
        "source_rom": req_data.get("source_rom", ""),
        "expected_uts": expected_uts,
        "built_uts": built_uts,
        "uts_match": uts_ok,
        "built_symvers_total": len(built_syms),
        "required_vmlinux_symbols": total,
        "matched_count": len(matched),
        "match_percent": round(match_pct, 4),
        "mismatched_count": len(mismatched),
        "missing_count": len(missing),
        "affected_sample_modules_count": len(affected_modules),
        "mismatched": mismatched,
        "missing": missing,
    }

    json_out = os.path.join(args.out_dir, "crc_report.json")
    with open(json_out, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    lines = [
        "============================================================",
        f"KMI / MODVERSIONS CRC VERIFICATION: {report['status']}",
        "============================================================",
        f"Target ROM            : {report['source_rom']}",
        f"Expected UTS_RELEASE  : {expected_uts}",
        f"Built    UTS_RELEASE  : {built_uts} ({'MATCH' if uts_ok else 'MISMATCH'})",
        f"Built symvers entries : {len(built_syms)}",
        f"Required vmlinux syms : {total} (across {req_data.get('total_modules', '?')} stock .ko modules)",
        f"Matched CRCs          : {len(matched)} / {total} ({match_pct:.2f}%)",
        f"Mismatched CRCs       : {len(mismatched)}",
        f"Missing symbols       : {len(missing)}",
        f"Affected sample .ko   : {len(affected_modules)}",
        "",
    ]

    if mismatched:
        lines.append("--- MISMATCHED SYMBOLS ---")
        for m in mismatched:
            cons = ", ".join(m["consumers"][:4])
            lines.append(
                f"  {m['symbol']}: expected={m['expected_crc']} built={m['built_crc']} "
                f"(exporter={m['exporter']}) -> [{cons}]"
            )
        lines.append("")

    if missing:
        lines.append("--- MISSING SYMBOLS ---")
        for m in missing:
            cons = ", ".join(m["consumers"][:4])
            lines.append(f"  {m['symbol']}: expected={m['expected_crc']} -> [{cons}]")
        lines.append("")

    txt_out = os.path.join(args.out_dir, "crc_report.txt")
    with open(txt_out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print("\n".join(lines[:15]))
    if mismatched:
        print(f"First 20 mismatched symbols (out of {len(mismatched)}):")
        for m in mismatched[:20]:
            print(f"  {m['symbol']}: exp={m['expected_crc']} got={m['built_crc']} ({', '.join(m['consumers'][:3])})")
    if missing:
        print(f"First 20 missing symbols (out of {len(missing)}):")
        for m in missing[:20]:
            print(f"  {m['symbol']}: exp={m['expected_crc']} ({', '.join(m['consumers'][:3])})")

    if args.step_summary:
        md = [
            f"## KMI / CRC 驗證結果：`{report['status']}`",
            "",
            "| 項目 | 數值 |",
            "|---|---|",
            f"| Target ROM | `{report['source_rom']}` |",
            f"| Expected `UTS_RELEASE` | `{expected_uts}` |",
            f"| Built `UTS_RELEASE` | `{built_uts}` ({'MATCH' if uts_ok else 'MISMATCH'}) |",
            f"| 必需 `vmlinux` 符號總數 | **{total}**（涵蓋 {req_data.get('total_modules', '?')} 支 `.ko`） |",
            f"| CRC 完全相符 | **{len(matched)} / {total} ({match_pct:.2f}%)** |",
            f"| CRC 不符 | **{len(mismatched)}** |",
            f"| 缺少符號 | **{len(missing)}** |",
            "",
        ]
        if mismatched:
            md.append("### CRC 不符符號（前 30 筆）")
            md.append("| 符號 | 預期 CRC | 實測 CRC | 範例驅動 |")
            md.append("|---|---|---|---|")
            for m in mismatched[:30]:
                md.append(f"| `{m['symbol']}` | `{m['expected_crc']}` | `{m['built_crc']}` | `{', '.join(m['consumers'][:2])}` |")
            md.append("")
        if missing:
            md.append("### 缺少符號（前 30 筆）")
            md.append("| 符號 | 預期 CRC | 範例驅動 |")
            md.append("|---|---|---|")
            for m in missing[:30]:
                md.append(f"| `{m['symbol']}` | `{m['expected_crc']}` | `{', '.join(m['consumers'][:2])}` |")
            md.append("")
        with open(args.step_summary, "a", encoding="utf-8") as sf:
            sf.write("\n".join(md) + "\n")

    return 0 if overall_pass else 2


if __name__ == "__main__":
    sys.exit(main())
