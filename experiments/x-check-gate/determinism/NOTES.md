# check_breadboard determinism, Dec 1 evening

Symptom: check_breadboard's two runs of the same image differ (c90497aa vs 6595afee on the merge owner's trees; 8b387bbd vs c14b0624, rarely fdaa5502, on mine). Image identical between runs (no rebuild, no relink). Twelve runs: three distinct traces.

Evidence
- Raw QEMU message stream plus every host reply recorded per run (det2.py). Up to the divergence the host sent only 405 empty resume replies, no input at all, so the divergence is inside QEMU. First difference at about 405 ms emulated: the same 111-byte UART chunk at 405.62 ms in one class and 407.35 ms in the other.
- Host-side settle (letting the asyncio loop drain before each tick reply) changed nothing. Removing QEMU's RCU forced kick changed nothing.
- QEMU round-robin trace (SLATE_RR_TRACE, one line per CPU slice): runs agree slice for slice until 347.84 ms, where in one class core 1 gets a zero-instruction slice (stale exit request) and in the other it does not.
- Stack traces of kicks from outside the vCPU thread: main_loop_wait -> (inlined icount_start_warp_timer) -> qemu_clock_notify -> qemu_timer_notify_cb -> qemu_cpu_kick, about 450 per run. With -icount sleep=off the main loop warps virtual time whenever it observes all CPUs idle; it observes that at wall-clock moments, including while the vCPU thread is finishing a slice after a WAITI with the BQL released, and its kick leaves exit_request set on cores. Whether a stale exit request is pending at a given slice boundary therefore depends on host scheduling, and the two ESP32 cores interleave differently.

Prototype (qemu-icount-prototype.diff, not shipped): skip the main-loop warp when sleep=off, and have the vCPU thread warp to the next deadline and run the virtual timers itself inside rr_wait_io_event. Result: every run that booted produced the same trace (8b387bbd, 4 of 4), but 2 of 6 runs hung before boot finished (boot timed out at 30 s emulated). The tracing hooks in the diff are diagnostic only.

## Root cause and fix (later the same evening)
- Tracing kicks from outside the vCPU thread with stack traces showed pause_all_vcpus and resume_all_vcpus from qemu_main_loop at exactly 347.84 ms: the pro core releases the app core from reset, and the Espressif ESP32 model handles that with qemu_system_reset_request(SHUTDOWN_CAUSE_SUBSYSTEM_RESET). The main loop processes the request whenever it next runs, so the app core runs a host-timing-dependent number of instructions first (55 in one class, 0 in the other).
- Fix in sim/qemu.patch (hw/xtensa/esp32.c, esp32_cpu_reset): when the app core's reset is requested from the other core, reset it in place in the vCPU thread (static vectors, watchpoints, cpu_reset), the same steps esp32_soc_reset takes for ESP32_SOC_RESET_APPCPU. Pro core and whole-chip resets keep the main-loop path.
- With only that change: 20 of 20 breadboard runs gave one trace (c14b0624). The main-loop idle-warp gating (qemu-main-loop-warp-and-tracing.diff) also removed a theoretical race, but was not needed for the observed divergence and is not shipped.
- QEMU builds are now named for the patch's content (~/esp/qemu-slate-<sha256[:12]>), built by make sim-setup and picked by the harness when SLATE_QEMU is unset, so a patch change never rebuilds a QEMU other trees still use.
