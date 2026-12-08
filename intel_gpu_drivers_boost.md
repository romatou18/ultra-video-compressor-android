Your Intel GPU drivers are already enabled and working, so there's nothing to install. Every QSV and VA-API test in this session ran on the Intel iGPU:

- **VA-API:** ffmpeg loaded Intel's media driver from `/usr/lib64/dri-nonfree/iHD_drv_video.so` (the RPM Fusion nonfree `intel-media-driver`). That covers hardware decode for SVT-AV1 and the `hevc_vaapi` path.
- **QuickSync:** `hevc_qsv`, `-hwaccel qsv` and `vpp_qsv` all worked, so the QSV runtime is installed too.
- **Device:** the iGPU is `/dev/dri/renderD128`, which is what both tools use.

To see it for yourself:
- `sudo dnf install libva-utils`, then run `vainfo` to list what the GPU can decode and encode (`vainfo` isn't installed now).
- `sudo dnf install igt-gpu-tools`, then run `sudo intel_gpu_top` during an encode to watch the video engines work.

Two things you might mean instead:
- **The NVIDIA RTX A3000:** that's the GPU whose driver isn't loaded, which is why NVENC is unavailable. The README's "Enabling NVENC on this laptop" section has the steps (proprietary driver plus the Secure Boot / MOK key enrolment).
- **Turbo boost:** that's a CPU setting, not a driver, but it's the biggest speed lever found here. It's off (`intel_pstate/no_turbo` = 1), capping the CPU at 2.5 GHz instead of up to 4.8 GHz. `echo 0 | sudo tee /sys/devices/system/cpu/intel_pstate/no_turbo` turns it on until the next reboot. If it keeps coming back off, something is setting it on purpose: check the BIOS, TLP or other power tools, or a setting you made for heat or fan noise.
