# Android Custom ROM Root-Cause Triage Guide

Use this reference when translating `romstab triage --json` findings into concrete AOSP / LineageOS device-tree, vendor-blob, SELinux, or kernel fixes.

## Event Category → ROM Builder Fix

| `cat` in `romstab` | Severity | Typical Root Cause in Custom ROM | Where to Fix in Source Tree |
|---|---|---|---|
| `avc` | `warn` (P0 if blocking HAL) | Missing SELinux policy rule or wrong file context on `/vendor` / `/sys` / `/dev` node | `device/<oem>/<codename>/sepolicy/vendor/` (`file_contexts`, `hal_*.te`). Never ship `permissive` domains; refine `audit2allow` with specific sysfs/procfs labels. |
| `init_service` | `warn` / `critical` | Vendor daemon exiting/restarting in loop (`init.svc.<name>=restarting`) | Check `linker` / `avc` logs for that daemon; verify `init.<target>.rc`, socket/user/group definitions, and firmware blobs. |
| `linker` | `error` | `CANNOT LINK EXECUTABLE` / `dlopen failed` / missing symbol in prebuilt blob | Add missing dependency to `proprietary-files.txt`, add VNDK/libshim (`libshim_*.so` via `LD_SHIM_LIBS`), or match vendor blobs to exact stock firmware version. |
| `vintf` | `warn` | Framework waiting for HAL declared in `manifest.xml` whose service isn't running (or vice versa) | Align `manifest.xml`, `framework_compatibility_matrix.xml`, `vintf_fragments`, and `PRODUCT_PACKAGES` HAL service binaries. |
| `native_crash` (core/HAL) | `critical` | Segfault/abort (`SIGSEGV`/`SIGABRT`) in `cameraserver`, `audioserver`, `surfaceflinger`, or `android.hardware.*` | Pull tombstone from `runs/<run>/dropbox/`, symbolize with `development/scripts/stack` against `out/target/product/<dev>/symbols`. Often mismatched blob vs firmware/kernel headers. |
| `watchdog` / `system_restart` | `critical` | `system_server` blocked >60s on binder call to hung vendor HAL (Audio, Composer, Camera, Power, Gnss) | Inspect `dropbox/*system_server_watchdog*` stack trace to see which `android.hardware.*` binder call is stuck. |
| `gpu_fault` | `error` | Adreno KGSL / Mali pagefault, GPU hang, or snapshot recovery during `ui_render` or `bench` | Match Adreno/Mali userspace GLES/Vulkan blobs (`libGLES*`, `vulkan.*.so`) with kernel GPU driver version. |
| `subsystem_crash` | `error` | Qualcomm SSR (`modem`, `adsp`, `cdsp`, `slpi`, `venus`) or remoteproc crash | Firmware mismatch: ensure flashed stock firmware (`NON-HLOS.bin`, `adspso.bin`, `BTFM.bin`) matches the ROM's vendor blob base. |
| `kernel_panic` / `unexpected_reboot` | `critical` | Kernel Oops, watchdog bark/bite, SError, or thermal emergency reset | Inspect `runs/<run>/dropbox/*LAST_KMSG*` (`console-ramoops-0`) and `sys.boot.reason`. |
| `storage` | `critical` | EXT4/F2FS corruption or UFS/eMMC I/O timeout during `io` test | Check `fstab.*` mount flags (`inlinecrypt`, `checkpoint=disable` handling), F2FS kernel backports, and UFS clock scaling (`clkscale_enable`). |
| `media_error` | `info` / `warn` | `CCodec` / `OMX` / `c2.qti.*` / `c2.mtk.*` hardware encode/decode failure | Check `media_codecs*.xml`, `media_codecs_performance.xml`, Codec2 seccomp policy (`mediacodec.policy`), and `ion`/`dmabuf` permissions. |

## Metric Failures → Subsystem Check

- **`ui_render` high `jank_pct` (>30%) or `p99_ms` (>150ms)**: Check HWC composition fallback (GLES vs Device composition in `dumpsys SurfaceFlinger`), `uclamp` / `cpuset` (`top-app`, `foreground` in `init.rc`), Power HAL touch/interaction boost (`powerhint.json`), and surfaceflinger early phase offsets.
- **`cpu` low `sustained_pct` (<35%) or `thermal_window.max_status >= 3`**: Inspect `thermal-engine.conf` / `thermal_info_config.json` (Android Thermal HAL) and CPU governor (`schedutil` / WALT). Compare against Stock ROM using `romstab compare`.
- **`sleep` `suspend_success == 0` (when `unplugged=true`)**: Inspect `metrics.top_wakeups` in `results.json` (`IPA_WS`, `qcom_rx_wakelock`, `wlan_pno_wl`, `[timerfd]`, USB/typec wakelock) to find the kernel/userspace wakelock blocking suspend.
- **`memory` low `retention_pct` or launcher killed**: Check `zram` size/backing dev, `swappiness`, and LMKD PSI props (`ro.lmk.use_psi=true`, `ro.lmk.psi_partial_stall_ms`, `ro.lmk.psi_complete_stall_ms`).
