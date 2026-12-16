# OP13_AOSP_KernelSU_SUSFS

[繁體中文](README.md) | **English**

Universal automated build and release pipeline for **OnePlus 13 (`dodge`, `sm8750`) LineageOS 24 / Android 17 AOSP** kernels with **built-in multi-Root (BakaSU / KernelSU / KernelSU-Next / SukiSU-Nova) + SUSFS**.

Images are compiled strictly from the upstream `LineageOS/android_kernel_oneplus_sm8750` default branch (automatically following `lineage-24.0` → future `lineage-24.1`, etc.) three-fragment defconfig (`gki_defconfig` + `vendor/sun_perf.config` + `vendor/oplus/sun_perf.config`) with `ThinLTO` and `CFI_CLANG`, without pinning to any single custom ROM's `.config` or `LOCALVERSION`. Root hardening and SUSFS integration follow [`WildKernels/GKI_KernelSU_SUSFS`](https://github.com/WildKernels/GKI_KernelSU_SUSFS) 1:1. Every build runs a live HTTP 206 Range KMI/MODVERSIONS CRC smoke gate across **LineageOS**, **Evolution X**, and **crDroid** kernel modules before publishing a GitHub Release.

> **Compatibility**: Any OnePlus 13 Android 17 AOSP ROM built on `LineageOS/android_kernel_oneplus_sm8750` (`lineage-24.0` / `6.6.z`) with `CONFIG_MODVERSIONS=y`, `CONFIG_MODULE_SIG_FORCE` disabled, and unmodified public kernel structs. For stock OxygenOS / ColorOS (`6.6.118`), use [huangdihd/OnePlus_BakaSU_SUSFS](https://github.com/huangdihd/OnePlus_BakaSU_SUSFS) instead.

---

## Why a Single Image Works Across ROMs

1. **`vermagic` prefix bypass under `MODVERSIONS`**: In Linux 6.6 `kernel/module/version.c` (`same_magic()`), when `CONFIG_MODVERSIONS=y` (`has_crcs == true`), the loader skips everything before the first space in `vermagic` (whether the ROM ships `-4k-g...` or `-AmberKernelV3.3-g...`) and only checks the trailing feature flags (`SMP preempt mod_unload modversions aarch64`) plus per-symbol CRCs.
2. **Unified KMI surface**: A single `Image` built from pure LineageOS 24 defconfig fragments achieves **100.00% CRC parity (0 mismatched, 0 missing)** across **LineageOS 24.0** (3,552 symbols), **Evolution X 12.5** (3,597 symbols), and **crDroid v13.1** (3,552 symbols), with 98.72% of required symbols frozen inside Google's `android15-6.6` ABI graph (`abi_gki_aarch64.stg`).
3. **Automated multi-ROM KMI gate**: After compilation, `.github/scripts/verify_multi_rom.py` streams `vendor_boot`, `vendor_dlkm`, and `system_dlkm` (~67 MB per ROM via HTTP Range requests) from the latest official builds of all three ROMs and checks kernel sublevel parity first. Any same-sublevel ROM must achieve 100% `vermagic` and symbol CRC parity (a mismatch blocks release); ROMs that have not yet updated to the newly built kernel sublevel are marked as outdated without blocking release for other users.

---

## Supported Root Flavors (Built-in + SUSFS)

| Variant | Upstream Repository & Branch | Integration Notes (WildKernels-Aligned) | Recommended Manager |
| --- | --- | --- | --- |
| **BakaSU** | `Baka-SU/BakaSU` (`main`) | Single-manager mode + `KSU_TOOLKIT_SUPPORT=y` | BakaSU Manager |
| **KernelSU** | `tiann/KernelSU` (`main`) | Applies `10_enable_susfs_for_ksu.patch` (auto-defers single run or steps back to newest clean commit on 4-in-1 when ahead of SUSFS) | Official KernelSU Manager |
| **KernelSU-Next** | `pershoot/KernelSU-Next` (`dev-susfs`) | Version code aligned to upstream `KernelSU-Next/dev` + pershoot `fs/susfs.c` picks | Official KernelSU-Next Manager |
| **SukiSU-Nova** | `SukiSU-Nova/SukiSU-Nova` (`builtin`) | Single-manager certificate trimming + deterministic `main` version count | SukiSU-Nova Manager |

---

## Usage

### 1. Prebuilt Releases (No Rebuild Required for Most ROMs)

1. Check your ROM's kernel sublevel via `adb shell uname -r` (e.g., `6.6.144`).
2. Download the matching `6.6.z` `AK3-*.zip` for your preferred root flavor from [Releases](https://github.com/hot-YUser/OP13_AOSP_KernelSU_SUSFS/releases) (SHA-256 digests are provided natively on GitHub Releases).
3. Flash `boot` only (leave stock `init_boot` untouched):
   - **Recovery**: `adb sideload AK3-OP13-<BRANCH>-<KVER>-<ROOT>_<CODE>-SUSFS_<VER>.zip`
   - **Fastboot (instant rollback friendly)**: Keep the target ROM's stock `boot.img` as `stock_boot.img`, unpack the raw `Image` from the root of `AK3-*.zip`, repack with `magiskboot`, and flash to the active slot:
     ```bash
     unzip -o AK3-OP13-*.zip Image
     magiskboot unpack boot.img
     cp Image kernel
     magiskboot repack boot.img boot_root_susfs.img
     fastboot getvar current-slot
     fastboot flash boot boot_root_susfs.img
     ```
4. Pair userspace with the corresponding root manager and [susfs4ksu-module](https://github.com/sidex15/susfs4ksu-module) (on BakaSU, ensure `/data/adb/ksu/bin/ksu_susfs` does not share a hardlink with `/data/adb/ksud` before running the module Action). If you run external `TEESimulator v4` / `PlayIntegrityFork`, disable any ROM built-in `TrickyStore` or `Play Integrity Fix` spoofing.

### 2. Manual Workflow Dispatch (Specific `6.6.z`, Single Flavor, or Custom ROM Check)

```bash
# Auto-follow the LineageOS default branch with ThinLTO and publish a 4-in-1 Release
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS

# Build and publish a single root flavor (bakasu / kernelsu / next / sukisu-nova)
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS \
  -f root_flavors="bakasu"

# Target a historical 6.6.z kernel commit (40-char SHA)
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS \
  -f kernel_ref="<40-CHAR-SHA>" -f lto_mode="thin"

# Include a fourth custom AOSP 17 ROM direct ZIP URL in the live CRC gate
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS \
  -f custom_rom_url="https://example.com/MyRom-dodge.zip"
```

### 3. Upstream Watching & Dual-Mode Auto Release

`build_universal.yml` accepts `repository_dispatch` (`upstream-updated`) from an external multi-project commit watcher that polls all 9 upstreams every 5 minutes with a **3-hour trailing silence debounce**, automatically switching between aggregated 4-in-1 Releases and single-flavor Releases:

- **Aggregated 4-in-1 Release (1 Release, 4 ZIPs)**
  - **Triggers**: Any update to shared base upstreams (`LineageOS/android_kernel_oneplus_sm8750`, `-modules`, `-devicetrees` auto-following their default branch, `gitlab.com/simonpunk/susfs4ksu` under `kernel_patches/`, `osm0sis/AnyKernel3`), **or** when all 4 root flavors happen to enter their 3-hour debounce window simultaneously.
  - **Debounce & Absorption**: Once in the 4-in-1 countdown, any new commit across **all 9 upstreams** (any directory) resets the 3-hour timer, and any pending single-flavor timers are cancelled and merged into the combined changelog. Fires `root_flavors=all` after 3 continuous hours of silence.
  - **Naming**: Annotated tag `<KVER>-<YYYYMMDD>-<HHMM>`, title `OnePlus13 LineageOS Kernels <KVER> · BakaSU <Code> / KernelSU <Code> / KernelSU-Next <Code> / SukiSU-Nova <Code> & SUSFS <Ver> · <YYYY-MM-DD>`.
- **Single-Root Release (1 Release, 1 ZIP)**
  - **Triggers**: Commits under `kernel/` or `uapi/` in a single root repository (`BakaSU`, `KernelSU`, `KernelSU-Next`, or `SukiSU-Nova`) while idle, provided no 4-in-1 condition fires within its 3-hour window.
  - **Debounce**: Any subsequent commit in that repository resets its 3-hour timer; dispatches only that flavor to avoid burning runner time and storage on unchanged variants.
  - **Naming**: Annotated tag `<KVER>-<YYYYMMDD>-<HHMM>-<slug>` (`bakasu` / `kernelsu` / `ksun` / `sukisu-nova`), title `OnePlus13 LineageOS Kernels <KVER> · <Variant> <Code> & SUSFS <Ver> · <YYYY-MM-DD>`.

---

## Workflow Inputs (`build_universal.yml`)

| Input | Default | Description |
| --- | --- | --- |
| `kernel_ref` | `default` | `default` (auto-follow `LineageOS/android_kernel_oneplus_sm8750` default branch), branch name, or 40-char commit SHA |
| `modules_branch` | `default` | `default` (auto-follow `sm8750-modules` / `devicetrees` default branch) or branch name |
| `root_flavors` | `all` | `all` (4-in-1 release) or single flavor: `bakasu` / `kernelsu` / `next` / `sukisu-nova` |
| `lto_mode` | `thin` | `thin` (`ThinLTO`, release default) or `none` (`LTO_NONE`, faster debug) |
| `clang_url` | AOSP `main-kernel-2026/clang-r596125.tar.gz` | Prebuilt Google AOSP Clang tarball URL |
| `enable_susfs` | `true` | Integrate `simonpunk/susfs4ksu` (`gki-android15-6.6`) + 11 Kconfig options |
| `build_clean_baseline` | `false` | Skip Root/SUSFS to bisect `CRC FAIL` against a clean kernel (no Release) |
| `publish_release` | `true` | Publish GitHub Release automatically when the KMI gate passes |
| `custom_rom_url` | `""` | Optional extra AOSP 17 ROM direct ZIP URL to verify |
| `trigger_note` | `""` | Optional verbatim note written into `Upstream Changes` on manual dispatch |

---

## Diagnostics & Offline Verification

- **`CRC FAIL` (release automatically blocked)**: Re-run with `-f build_clean_baseline=true -f publish_release=false` to bisect:
  - Clean baseline `PASS`, SUSFS `FAIL`: an upstream `susfs4ksu` change broke KABI; pin to the prior stable commit or move fields into `ANDROID_KABI_RESERVE`.
  - Clean baseline `FAIL`: check whether the target ROM altered public kernel structs, bumped the Clang major version, or enabled `CONFIG_MODULE_SIG_FORCE=y` (which requires rebuilding `sm8750-modules` together).
- **SUSFS patch rejects**: `Integrate SUSFS` fails fast and uploads `rejects/*.rej` as a workflow artifact.
- **Offline single-ROM check**:
  ```bash
  python .github/scripts/extract_rom_target.py /path/to/rom.zip --out-config rom.config --out-crc rom_crc.json
  python .github/scripts/verify_crc.py --symvers vmlinux.symvers --required rom_crc.json --uts utsrelease.h --out-dir out_verify
  ```

---

## Repository Layout

```text
.github/
├── workflows/build_universal.yml      # 4-flavor matrix build, 3-ROM KMI gate, dual-mode Release publisher
└── scripts/
    ├── susfs_helpers.py               # WildKernels-aligned SUSFS / selinux_hide / single-manager helpers
    ├── extract_rom_target.py          # payload.bin / IKCFG / EROFS .ko extractor (local & HTTP Range)
    ├── verify_multi_rom.py            # Live multi-ROM KMI smoke gate & report generator
    └── verify_crc.py                  # Offline single-ROM vmlinux.symvers CRC verifier
README.md                              # Traditional Chinese documentation
README.en.md                           # English documentation
AGENTS.md                              # Zero-context agent maintenance & troubleshooting contract
```
