<!-- markdownlint-disable MD013 -->

# Hardware support

Stress testing works on **any x86-64 CPU**, including Intel: per-core cycling, MCE
detection, topology detection, temperature monitoring, and every stress backend work
without the `ryzen_smu` module. Only the Curve Optimizer features (SMU read/write) are
AMD-specific.

## Curve Optimizer (SMU) support

| Generation | Example CPUs | CO Range | SMU Mailbox | PBO Limits | Boost Limit | Notes |
|---|---|---|---|---|---|---|
| Zen 1 / Zen+ | 1800X, 2700X | -- | RSMU | PPT/TDC/EDC | Read only | No CO -- PBO limits and scalar only (Matisse SMU fallback) |
| Zen 2 (Matisse) | 3600X, 3700X, 3900X, 3950X | -- | RSMU | PPT/TDC/EDC | Read only | No CO -- PBO limits and scalar only |
| Zen 2 (Castle Peak) | 3960X, 3970X, 3990X | -- | RSMU | PPT/TDC/EDC | Read only | Threadripper, no CO |
| Zen 3 (Vermeer) | 5600X, 5800X, 5900X, 5950X | -30 to +30 | MP1 | PPT/TDC/EDC | Read only | Full CO support |
| Zen 3 (Chagall) | TR PRO 5965WX, 5995WX | -30 to +30 | MP1 | PPT/TDC/EDC | Read only | Threadripper PRO 5000, Vermeer SMU commands (model 0x08) |
| Zen 3 (Cezanne) | 5600G, 5700G | -30 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read only | APU command set (set 0x54/0x55, get 0xC3 taking the bare slot) |
| Zen 3 (Rembrandt) | 6800U, 6900HX | -30 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | APU, Phoenix-class CO commands (set 0x4B/0x4C, get 0x2F) |
| Zen 3D (Warhol) | 5800X3D | -30 to +30 | MP1 | PPT/TDC/EDC | Read only | V-Cache; be conservative (>-25 risky) |
| Zen 4 (Raphael) | 7600X, 7700X, 7900X, 7950X | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | Extended negative range |
| Zen 4 X3D (Raphael) | 7800X3D, 7900X3D, 7950X3D | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | V-Cache; same commands as Raphael |
| Zen 4 (Phoenix) | 7840U, 7840HS, 8845HS | -50 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | APU (0x74/0x75, classic 8-core CCX; set 0x4B/0x4C, get 0xE1) |
| Zen 4 (Phoenix2/HP2) | 7540U, 8500G, Ryzen 5 220 | -50 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | Heterogeneous 2+4c CCX (0x78/0x7C); Phoenix commands, no per-core slot map |
| Zen 4 (Dragon Range) | 7945HX, 7845HX | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | Mobile, same silicon as Raphael |
| Zen 4 (Storm Peak) | 7980X, 7970X TR | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | Threadripper PRO |
| Zen 5 (Granite Ridge) | 9600X, 9700X, 9900X, 9950X | -50 to +10 | RSMU | PPT/TDC/EDC | Read/Write | Widest negative CO range |
| Zen 5 X3D (Granite Ridge) | 9800X3D, 9900X3D, 9950X3D | -50 to +10 | RSMU | PPT/TDC/EDC | Read/Write | V-Cache; same commands as Granite Ridge |
| Zen 5 (Strix Point) | Ryzen AI 9 HX 370 | -50 to +10 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | Heterogeneous 4+8c, two CCX (set 0x4B/0x4C, get 0xAF); per-core index space publicly unresolved, all-core validated; the CO read of the lowest core at startup must answer in range or every CO write is refused (an HX 370 on BIOS FA608WV.309 answers 600, PR #21) |
| Zen 5 (Krackan Point) | Ryzen AI 7 350, AI 5 330 | -50 to +10 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | Heterogeneous 4+4c / 1+3c (models 0x60/0x68); Strix commands and the same startup CO read check |
| Zen 5 (Strix Halo) | Ryzen AI Max | -50 to +10 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | Classic 8-core CCDs, Strix commands; CO tuning unverified on this die; the CO read answers 525 on every core (issue #25), so CO needs [trust mode](usage.md#cpus-whose-co-read-answers-garbage) |
| Zen 5 (Shimada Peak) | TR 9980X, PRO 9995WX | -50 to +10 | RSMU | PPT/TDC/EDC | Read/Write | Model 0x08 (dump B00F81); different SMU addresses (`get_co=0xA3`) |

On harvested or multi-CCD parts (5900X 6+6, 5600X 6-of-8, 9900X, ...) the SMU
addresses physical core slots, with gaps where cores are fused off. The kernel's
`/proc/cpuinfo` `core id` (decoded from the APIC ID via CPUID `Fn8000_001E`) carries
that physical, gap-preserving numbering on most machines, and the driver then derives
the slot directly (`core id % 8`, CCD from L3 topology). Some BIOS/AGESA builds
instead renumber core ids contiguously on harvested parts (reported on a 5600X,
issue #11), which hides the fused-off slots. The driver detects this: a numbering
that proves itself physical (holes, or only full 8-core CCDs) is used as-is with no
core-disable fuse read, while an ambiguous CCD has its **core-disable fuse** read over SMN --
the SMU's own record of which of the 8 slots exist -- and its cores map onto the
live slots in ascending order, the same order-preserving mapping the Windows tools
build from that fuse. The CO read cannot stand in for the fuse: it answers on every
in-range slot, fused-off ones included, which is what issue #11's 5600X reported
(all eight slots answered on a six-core CCD). Cezanne keeps that map elsewhere, in
bits 18:11 of SMN `0x5D448`; the desktop fuse address reads `0xFFFFFFFF` there. A
5600GE (issue #18) confirmed it: the register fused off slots 0 and 1, the same two
slots whose PM table rows read all zero, so its cores 0-5 are slots 2-7.

The topology numbers CCDs by the rank of their L3 id, so on a Vermeer whose physical
CCD 0 is fused off the surviving CCD 1 shows as group 0 (a 5600X, PR #23 by iam4x). On
Vermeer the driver therefore first reads the **CCD-disable fuses** at SMN `0x5D218`
and `0x5D21C`, decoded as
[ryzen_smu's `get_fuse_topology`](https://github.com/amkillam/ryzen_smu/blob/d2983668300dd2a598e5a7dc40e71ce0678cc270/userspace/monitor_cpu.c#L342)
does, and maps each group onto its physical CCD before any core-disable fuse read or
CO command; on that 5600X the core fuse at `0x32081D98` (mask `0x0C`) leaves slots
0, 1, 4, 5, 6 and 7. So every Vermeer, full CCDs included, needs the SMN access
below for per-core CO; the other generations read no CCD fuse.

Reading an SMN register is a *write* of the address, so this needs write access to
`/sys/kernel/ryzen_smu_drv/smn`, which `ryzen_smu` ships root-only -- the NixOS
module grants it to the `corecycler` group alongside the mailbox files, and
[installation.md](installation.md#ryzen_smu-kernel-module) has the equivalent unit
for other distros. If a fuse cannot be read, has no verified address for the die
(the APUs other than Cezanne, and Shimada Peak), or disagrees with the OS core or CCD count, per-core CO is
disabled with an explicit reason (GUI banner, CLI stderr, tuner refuses to start)
instead of ever writing to the wrong core. Discovery is gated per generation on the
verified classic 8-slot-per-CCD layout; heterogeneous Zen 4c/5c dies (Phoenix2,
Strix Point, Strix Halo) keep the legacy core-id addressing; Strix Point first reads
the CO of its lowest core, and a read the driver reports as failed (a transport error
or a timeout) or an answer outside the CO range refuses every CO write (PR #21 by
chevydan6: an HX 370 on BIOS FA608WV.309 answers 600). On the pinned `ryzen_smu` a
read the firmware rejects comes back as 0 and passes. Trust mode reads no CO and skips
the check.

All CO-capable generations support PBO scalar read/write (1.0x to 10.0x) and OC
mode enable/disable through their own command dialect; on APUs the PPT/TDC/EDC
columns map to the APU limit block (SetSlowLimit as the sustained-PPT analogue,
TDC/EDC-VDD, SetTctlMax). SMU features require the
[ryzen_smu](https://github.com/amkillam/ryzen_smu) kernel module (amkillam fork) and
root or appropriate sysfs permissions.

### CPU support summary

| Generation | Stress Testing | Curve Optimizer | CO Range |
|---|---|---|---|
| Zen 1 / Zen+ | Yes | No (PBO limits/scalar only) | -- |
| Zen 2 | Yes | No (PBO limits/scalar only) | -- |
| Zen 3 / 3D | Yes | Full | -30 to +30 |
| Zen 4 / 4D | Yes | Full | -50 to +30 |
| Zen 5 / 5D | Yes | Full | -50 to +10 |
| Intel | Yes | No | -- |

## Curve Shaper (Ryzen 9000)

Curve Shaper offsets voltage across 5 frequency bands and 3 temperature points (15
values) for every core of a core type, on top of per-core Curve Optimizer offsets. This
tool reads and writes it at runtime on Granite Ridge: RSMU `0x84` reads all five bands and
RSMU `0xA6` sets one band's three temperature offsets, as
[ZenStates-Core ae877b6](https://github.com/irusanov/ZenStates-Core/commit/ae877b6) does.
Proven on a 9950X3D on 2026-10-13: a write reads back, one write moves the voltage of
both CCDs, and a reboot brings the BIOS values back, so a runtime write lasts until the
next reboot; set the values in the BIOS to keep them. Per-core results are valid only for
the Curve Shaper values they were found under, and every tuning session records the
Shaper it ran with.

## PBO Boost Override and BCLK

This tool imposes no artificial limits on boost clocks. A BIOS PBO Boost Override of
+200 MHz is respected; a BCLK of 105 MHz or higher (AM5) scales the effective clocks
and the tool adapts. System-state detection reads the actual max frequency from
`cpufreq` sysfs.
