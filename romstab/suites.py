"""Suite presets. Each item is (test_name, params_override)."""

STANDARD_FLOWS = "3dmark_wildlife_stress,pcmark_work,geekbench6_cpu,androbench,antutu"
ALL_BENCH_FLOWS = "3dmark_wildlife,3dmark_wildlife_stress,pcmark_work,geekbench6_cpu,androbench,cpu_throttling_test,antutu"

SUITES = {
    "quick": {
        "desc": "Cek cepat semua subsistem + multi-loop termal aman (~35-45 menit)",
        "plan": [
            ("sanity", {}),
            ("launch", {"rounds": 2, "max_apps": 4}),
            ("ui_render", {"rounds": 4}),
            ("screen", {"cycles": 20}),
            ("rotation", {"cycles": 4}),
            ("toggles", {"cycles": 2}),
            ("camera", {"cycles": 5, "video_every": 5}),
            ("video", {"record_count": 1, "record_s": 20, "play_s": 45, "max_files": 2}),
            ("memory", {"apps": 10}),
            ("io", {"size_mb": 256, "cycles": 1}),
            ("thermal_loop", {"loops": 4, "encode_s": 15, "play_s": 10, "burst_mb": 128}),
            ("cpu", {"minutes": 2}),
            ("monkey", {"events": 5000}),
            ("sleep", {"minutes": 3}),
            ("reboot", {"cycles": 1}),
            ("sanity", {}),
        ],
    },
    "standard": {
        "desc": "Validasi rilis lengkap + auto-install benchmark (~2.5-3.5 jam)",
        "plan": [
            ("sanity", {}),
            ("launch", {}),
            ("ui_render", {}),
            ("screen", {"cycles": 50}),
            ("rotation", {"cycles": 10}),
            ("toggles", {"cycles": 6}),
            ("camera", {"cycles": 20}),
            ("video", {"record_count": 2, "record_s": 45, "play_s": 120}),
            ("memory", {"apps": 18}),
            ("io", {"size_mb": 768, "cycles": 2}),
            ("thermal_loop", {"loops": 8}),
            ("cpu", {"minutes": 4}),
            ("bench", {"flows": STANDARD_FLOWS}),
            ("monkey", {"events": 25000}),
            ("sleep", {"minutes": 15}),
            ("reboot", {"cycles": 3}),
            ("sanity", {}),
        ],
    },
    "soak": {
        "desc": "Uji ketahanan berjam-jam (default 8 jam, atur --hours). Loop campuran beban aman sampai waktu habis",
        "hours": 8,
        "start": [("sanity", {})],
        "loop": [
            ("ui_render", {"rounds": 5}),
            ("screen", {"cycles": 30}),
            ("toggles", {"cycles": 4}),
            ("camera", {"cycles": 10}),
            ("video", {"record_count": 1, "record_s": 30, "play_s": 180, "max_files": 2}),
            ("memory", {"apps": 16}),
            ("thermal_loop", {"loops": 6}),
            ("cpu", {"minutes": 3}),
            ("monkey", {"events": 15000}),
            ("io", {"size_mb": 512, "cycles": 1}),
            ("sleep", {"minutes": 20}),
        ],
        "end": [("reboot", {"cycles": 3}), ("sanity", {})],
    },
    "thermal": {
        "desc": "Uji termal & sustained performance berbasis loop realistis + rem darurat suhu (~35-50 menit)",
        "plan": [
            ("sanity", {}),
            ("thermal_loop", {"loops": 10}),
            ("cpu", {"minutes": 4}),
            ("bench", {"flows": "3dmark_wildlife_stress,cpu_throttling_test,antutu"}),
            ("ui_render", {"rounds": 6}),
        ],
    },
    "bench": {
        "desc": "Auto-install & jalankan semua benchmark pihak ketiga yang tersedia (3DMark, PCMark, Geekbench 6, AndroBench, CPU Throttling, AnTuTu)",
        "plan": [
            ("sanity", {}),
            ("bench", {"flows": ALL_BENCH_FLOWS}),
        ],
    },
}
