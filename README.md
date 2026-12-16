# OP13_AOSP_KernelSU_SUSFS

**繁體中文** | [English](README.en.md)

針對 **OnePlus 13 (`dodge`, `sm8750`) LineageOS 24 / Android 17 AOSP 生態** 的通用 **Built-in 多 Root（BakaSU / KernelSU / KernelSU-Next / SukiSU-Nova）+ SUSFS** 核心自動建置與發布倉庫。

核心基於 `LineageOS/android_kernel_oneplus_sm8750` 預設分支（自動跟隨 `lineage-24.0` → 未來 `lineage-24.1` 等）原生三段 defconfig（`gki_defconfig` + `vendor/sun_perf.config` + `vendor/oplus/sun_perf.config`）搭配 `ThinLTO` 與 `CFI_CLANG` 編譯，不綁定任何單一第三方 ROM 的 `.config` 或 `LOCALVERSION`。四套 Root 與 SUSFS 整合流程 **1:1 參照 [`WildKernels/GKI_KernelSU_SUSFS`](https://github.com/WildKernels/GKI_KernelSU_SUSFS)**；每次建置自動透過 HTTP 206 Range 串流抽驗 **LineageOS**、**Evolution X** 與 **crDroid** 全量 `.ko` 驅動符號 CRC，通過門禁才發布 GitHub Release。

> **適用範圍**：所有以 `LineageOS/android_kernel_oneplus_sm8750`（`lineage-24.0` / `6.6.z`）為基底、開啟 `CONFIG_MODVERSIONS=y`、未開啟 `CONFIG_MODULE_SIG_FORCE=y` 且未更動核心公開結構體佈局的 OnePlus 13 Android 17 AOSP ROM。原廠 OxygenOS / ColorOS（`6.6.118`）請改用 [huangdihd/OnePlus_BakaSU_SUSFS](https://github.com/huangdihd/OnePlus_BakaSU_SUSFS)。

---

## 為何能跨 ROM 通刷

1. **`vermagic` 版本前綴忽略機制**：Linux 6.6 `kernel/module/version.c` 的 `same_magic()` 在 `CONFIG_MODVERSIONS=y`（`has_crcs == true`）時，直接跳過第一個空白前的版本字串（無論原 ROM 為 `-4k-g...` 或 `-AmberKernelV3.3-g...`），僅比對空白後的旗標尾巴 `SMP preempt mod_unload modversions aarch64` 與各匯入符號 CRC。
2. **高度一致的 KMI 符號面**：純 LineageOS 24 原生三段 defconfig 編譯出的單一 `Image`，在 **LineageOS 24.0**（3,552 符號）、**Evolution X 12.5**（3,597 符號）、**crDroid v13.1**（3,552 符號）全數達成 **100.00% CRC 吻合（0 不符、0 缺失）**，其中 98.72% 必需符號位於 Google `android15-6.6` 凍結圖譜（`abi_gki_aarch64.stg`）。
3. **三 ROM 動態 KMI 門禁**：編譯完成後，`.github/scripts/verify_multi_rom.py` 串流抓取三套 ROM 最新官方包的 `.ko`（每套僅取 ~67 MB），先核對 ROM 核心版本是否與本次編譯核心一致：同版本 ROM 必須 100% 通過 `vermagic` 與符號 CRC（任一不符即阻斷發版）；若某套 ROM 尚未跟進最新核心小版號，則清楚標記為 `尚未更新核心` 而不阻斷發版，避免影響已更新 ROM 的使用者。

---

## 支援的 Root 方案（Built-in + SUSFS）

| 方案 | 上游倉庫與分支 | 整合重點（WildKernels 對齊） | 搭配管理器 |
| --- | --- | --- | --- |
| **BakaSU** | `Baka-SU/BakaSU` (`main`) | 單管理器模式 + `KSU_TOOLKIT_SUPPORT=y` | BakaSU Manager |
| **KernelSU** | `tiann/KernelSU` (`main`) | 套用 `10_enable_susfs_for_ksu.patch`（上游超前時單套自動略過等待、四版齊發自動回退最新相容提交） | Official KernelSU Manager |
| **KernelSU-Next** | `pershoot/KernelSU-Next` (`dev-susfs`) | 版本碼對齊官方 `KernelSU-Next/dev` + pershoot `fs/susfs.c` 補丁 | Official KernelSU-Next Manager |
| **SukiSU-Nova** | `SukiSU-Nova/SukiSU-Nova` (`builtin`) | 單管理器憑證收斂 + 本地 `main` 鎖定版本碼 | SukiSU-Nova Manager |

---

## 使用方式

### 1. 直接取用預編譯 Release（多數情境無須重跑 Actions）

1. 透過 `adb shell uname -r` 確認目前 ROM 核心小版號（例：`6.6.144`）。
2. 前往 [Releases](https://github.com/hot-YUser/OP13_AOSP_KernelSU_SUSFS/releases) 挑選對應 `6.6.z` 與慣用 Root 方案的單一 `AK3-*.zip`（SHA-256 由 GitHub Release 頁面原生提供）。
3. 擇一刷入（僅替換 `boot` 分區，維持原廠 `init_boot` 不動）：
   - **Recovery**：`adb sideload AK3-OP13-<BRANCH>-<KVER>-<ROOT>_<CODE>-SUSFS_<VER>.zip`
   - **Fastboot（便於秒回退）**：先保留目標 ROM 原廠 `boot.img` 作為 `stock_boot.img`，自 `AK3-*.zip` 根目錄解出裸 `Image` 以 `magiskboot` 重打包並依作用槽位刷寫：
     ```bash
     unzip -o AK3-OP13-*.zip Image
     magiskboot unpack boot.img
     cp Image kernel
     magiskboot repack boot.img boot_root_susfs.img
     fastboot getvar current-slot
     fastboot flash boot boot_root_susfs.img
     ```
4. 使用者態搭配對應 Root 管理器與 [susfs4ksu-module](https://github.com/sidex15/susfs4ksu-module)（BakaSU 執行模組 Action 前確認 `/data/adb/ksu/bin/ksu_susfs` 與 `/data/adb/ksud` 未共用硬連結）。若外掛 `TEESimulator v4`／`PlayIntegrityFork`，請關閉 ROM 內建的 `TrickyStore` 與 `Play Integrity Fix`。

### 2. 手動觸發建置（歷史 `6.6.z`、單套建置或驗證冷門 ROM）

```bash
# 自動跟隨 LineageOS 預設分支 + ThinLTO 並行建置四套並發布 4 合 1 Release
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS

# 僅建置並發布單套 Root（bakasu / kernelsu / next / sukisu-nova）
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS \
  -f root_flavors="bakasu"

# 針對歷史 6.6.z 提交建置（傳入對應的 40 碼 Commit SHA）
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS \
  -f kernel_ref="<40-CHAR-SHA>" -f lto_mode="thin"

# 額外納入第四套自訂 AOSP 17 ROM 直鏈一併驗 CRC
gh workflow run build_universal.yml --repo hot-YUser/OP13_AOSP_KernelSU_SUSFS \
  -f custom_rom_url="https://example.com/MyRom-dodge.zip"
```

### 3. 上游監聽與雙模式自動發版機制

`build_universal.yml` 支援 `repository_dispatch`（事件 `upstream-updated`），由外部通用的多專案監聽服務每 5 分鐘輪詢全部 9 個上游，搭配 **3 小時滑動靜默防抖**，自動在「四版齊發聚合 Release」與「單套省算力 Release」間切換：

- **四版齊發聚合 Release（1 則 Release 含 4 個 ZIP）**
  - **觸發條件**：共編底座任一上游變動（`LineageOS/android_kernel_oneplus_sm8750`、`-modules`、`-devicetrees` 皆自動追蹤預設分支、`gitlab.com/simonpunk/susfs4ksu` 限 `kernel_patches/`、`osm0sis/AnyKernel3`），或 **4 套 Root 剛好同時進入 3 小時等待期**。
  - **防抖與吸收**：一旦進入四版齊發倒數，**全部 9 個上游**任一新 Commit（不限目錄）皆重置 3 小時計時，並自動取消且吸收等待中的單套 Root 倒數；滿 3 小時全部靜默後觸發 `root_flavors=all`。
  - **命名規則**：Annotated Tag `<KVER>-<YYYYMMDD>-<HHMM>`，標題 `OnePlus13 LineageOS Kernels <KVER> · BakaSU <Code> / KernelSU <Code> / KernelSU-Next <Code> / SukiSU-Nova <Code> & SUSFS <Ver> · <YYYY-MM-DD>`。
- **單套 Root Release（1 則 Release 含 1 個 ZIP）**
  - **觸發條件**：單一 Root 倉庫（`BakaSU` / `KernelSU` / `KernelSU-Next` / `SukiSU-Nova`）在閒置時出現 `kernel/` 或 `uapi/` 變動，且 3 小時等待期內未觸發上述四版齊發條件。
  - **防抖規則**：倒數期間該倉任何新 Commit 皆重置 3 小時；期滿後僅重建並發布該套。
  - **命名規則**：Annotated Tag `<KVER>-<YYYYMMDD>-<HHMM>-<slug>`（`bakasu` / `kernelsu` / `ksun` / `sukisu-nova`），標題 `OnePlus13 LineageOS Kernels <KVER> · <Variant> <Code> & SUSFS <Ver> · <YYYY-MM-DD>`。

---

## Workflow 參數一覽（`build_universal.yml`）

| 參數 | 預設值 | 說明 |
| --- | --- | --- |
| `kernel_ref` | `default` | `default`（自動跟隨 `LineageOS/android_kernel_oneplus_sm8750` 預設分支）、指定分支名或 40 碼 Commit SHA |
| `modules_branch` | `default` | `default`（自動跟隨 `sm8750-modules`／`devicetrees` 預設分支）或指定分支名 |
| `root_flavors` | `all` | `all`（四版齊發聚合）或單選 `bakasu` / `kernelsu` / `next` / `sukisu-nova` |
| `lto_mode` | `thin` | `thin`（`ThinLTO`，預設發版）或 `none`（`LTO_NONE`，快速除錯） |
| `clang_url` | AOSP `main-kernel-2026/clang-r596125.tar.gz` | Google AOSP 預編譯 Clang tarball 網址 |
| `enable_susfs` | `true` | 依 `WildKernels` 流程套用 `simonpunk/susfs4ksu`（`gki-android15-6.6`）與 11 項 Kconfig |
| `build_clean_baseline` | `false` | 略過 Root／SUSFS 編純基準核心，供 `CRC FAIL` 二分診斷（不發 Release） |
| `publish_release` | `true` | KMI 門禁通過後自動建立 GitHub Release |
| `custom_rom_url` | `""` | 選填，額外納入 KMI 驗證的 ROM ZIP 直鏈 |
| `trigger_note` | `""` | 選填，手動觸發時原文寫入 `Upstream Changes` 的說明 |

---

## 獨立診斷工具與排錯

- **`CRC FAIL`（門禁自動阻斷發版）**：加傳 `-f build_clean_baseline=true -f publish_release=false` 重跑二分原因：
  - 基準 `PASS`、開 SUSFS `FAIL`：上游 `susfs4ksu` 改動破壞 KABI，需回退或改用 `ANDROID_KABI_RESERVE`。
  - 基準即 `FAIL`：檢查目標 ROM 是否改動公開結構體、更換 Clang 主版號或開啟 `CONFIG_MODULE_SIG_FORCE=y`（遇後者須連同 `sm8750-modules` 整組重編）。
- **SUSFS 補丁衝突**：`Integrate SUSFS` 步驟採 fail-fast，遇 `.rej` 立刻中止並上傳 `rejects/*.rej` Artifact。
- **本機離線單驗冷門 ROM**：
  ```bash
  python .github/scripts/extract_rom_target.py /path/to/rom.zip --out-config rom.config --out-crc rom_crc.json
  python .github/scripts/verify_crc.py --symvers vmlinux.symvers --required rom_crc.json --uts utsrelease.h --out-dir out_verify
  ```

---

## 目錄結構

```text
.github/
├── workflows/build_universal.yml      # 四套 Root 並行核心建置、三 ROM KMI 驗證與雙模式自動發版
└── scripts/
    ├── susfs_helpers.py               # WildKernels 對齊之 SUSFS / selinux_hide / 單管理器修補工具
    ├── extract_rom_target.py          # payload.bin / IKCFG / EROFS .ko 符號萃取（支援本機與 HTTP Range）
    ├── verify_multi_rom.py            # 多 ROM 動態串流 KMI 冒煙門禁與報告生成器
    └── verify_crc.py                  # 單一 ROM 離線 vmlinux.symvers CRC 比對工具
README.md                              # 繁體中文說明文件
README.en.md                           # English documentation
AGENTS.md                              # 零上下文 Agent 維護與排錯契約
```
