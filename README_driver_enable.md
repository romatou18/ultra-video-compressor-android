Almost — a reboot alone won't be enough. There are **two** blockers, and only one of them is fixed by rebooting.

**1. Wrong kernel** — fixed by rebooting. The driver is built only for `7.1.13-200.fc44`, and that's already the default boot entry, so you'd land on it automatically.

**2. Secure Boot** — *not* fixed by rebooting. The module is signed by a locally-generated akmods key that isn't enrolled:

```
$ mokutil --test-key /etc/pki/akmods/certs/public_key.der
  ... is not enrolled
```

If you just reboot, the kernel will refuse to load `nvidia.ko` (`Key was rejected by service`), nouveau takes the card again, and you're back where you started.

So run this **before** rebooting:

```bash
sudo mokutil --import /etc/pki/akmods/certs/public_key.der
```

It asks you to invent a one-time password (typed twice). Then reboot. A blue **MOK Manager** screen appears before boot:

`Enroll MOK` → `Continue` → `Yes` → type that password → `Reboot`

Don't let that screen time out — if you miss it, the enrollment is silently discarded and you'd have to re-run the import.

No BIOS change is needed, and SELinux isn't involved.

**Verify after the second reboot:**

```bash
uname -r          # expect 7.1.13-200.fc44.x86_64
nvidia-smi        # should list the RTX A3000
ls /dev/nvidia*   # device nodes should now exist
```

Then `recompress.py` will pick NVENC on its own — the `auto` detection probes by actually encoding a frame, so it'll switch from QuickSync without any flag change. The banner line about the MOK step will disappear too.

Worth repeating one caveat from earlier: the NVENC code path has never been exercised on hardware here, since no driver was loadable. The flags are correct, but the first real run is also its first test — so try `--dry-run` then a `--limit 1 --out-dir /tmp/nvenc-test` before turning it loose on the library.
