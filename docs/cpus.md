<!-- markdownlint-disable MD013 -->

# CPUs

What the tool knows about each CPU and how it knows it. tests/test_cpus_doc.py keeps this page equal to
src/corecycler/smu/cpus.py and the command sets in src/corecycler/smu/commands.py.

## Support

| Generation | Example CPUs | CO range | SMU mailbox | PBO limits | Boost limit | Curve Shaper | Notes |
|---|---|---|---|---|---|---|---|
| Zen 1 / Zen+ | 1800X, 2700X | -- | RSMU | PPT/TDC/EDC | Read only | -- | No CO -- PBO limits and scalar only (Matisse SMU fallback) |
| Zen 2 (Matisse) | 3600X, 3700X, 3900X, 3950X | -- | RSMU | PPT/TDC/EDC | Read only | -- | No CO -- PBO limits and scalar only |
| Zen 2 (Castle Peak) | 3960X, 3970X, 3990X | -- | RSMU | PPT/TDC/EDC | Read only | -- | Threadripper, no CO |
| Zen 3 (Vermeer) | 5600X, 5800X, 5900X, 5950X | -30 to +30 | MP1 | PPT/TDC/EDC | Read only | -- | Full CO support |
| Zen 3 (Chagall) | TR PRO 5965WX, 5995WX | -30 to +30 | MP1 | PPT/TDC/EDC | Read only | -- | Threadripper PRO 5000, Vermeer SMU commands (model 0x08) |
| Zen 3 (Cezanne) | 5600G, 5700G | -30 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read only | -- | APU command set (set 0x54/0x55, get 0xC3 taking the bare slot) |
| Zen 3 (Rembrandt) | 6800U, 6900HX | -30 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | -- | APU, Phoenix-class CO commands (set 0x4B/0x4C, get 0x2F) |
| Zen 3D (Warhol) | 5800X3D | -30 to +30 | MP1 | PPT/TDC/EDC | Read only | -- | V-Cache; be conservative (>-25 risky) |
| Zen 4 (Raphael) | 7600X, 7700X, 7900X, 7950X | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | -- | Extended negative range |
| Zen 4 X3D (Raphael) | 7800X3D, 7900X3D, 7950X3D | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | -- | V-Cache; same commands as Raphael |
| Zen 4 (Phoenix) | 7840U, 7840HS, 8845HS | -50 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | -- | APU (0x74/0x75, classic 8-core CCX; set 0x4B/0x4C, get 0xE1) |
| Zen 4 (Phoenix2/HP2) | 7540U, 8500G, Ryzen 5 220 | -50 to +30 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | -- | Heterogeneous 2+4c CCX (0x78/0x7C); Phoenix commands, no per-core slot map |
| Zen 4 (Dragon Range) | 7945HX, 7845HX | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | -- | Mobile, same silicon as Raphael |
| Zen 4 (Storm Peak) | 7980X, 7970X TR | -50 to +30 | RSMU | PPT/TDC/EDC | Read/Write | -- | Threadripper PRO |
| Zen 5 (Granite Ridge) | 9600X, 9700X, 9900X, 9950X | -50 to +10 | RSMU | PPT/TDC/EDC | Read/Write | Read/Write | Widest negative CO range |
| Zen 5 X3D (Granite Ridge) | 9800X3D, 9900X3D, 9950X3D | -50 to +10 | RSMU | PPT/TDC/EDC | Read/Write | Read/Write | V-Cache; same commands as Granite Ridge |
| Zen 5 (Strix Point) | Ryzen AI 9 HX 370 | -50 to +10 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | -- | Heterogeneous 4+8c, two CCX (set 0x4B/0x4C, get 0xAF); per-core index space publicly unresolved, all-core validated |
| Zen 5 (Krackan Point) | Ryzen AI 7 350, AI 5 330 | -50 to +10 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | -- | Heterogeneous 4+4c / 1+3c (models 0x60/0x68); Strix commands |
| Zen 5 (Strix Halo) | Ryzen AI Max | -50 to +10 | MP1 set, RSMU get | PPT/TDC/EDC | Read/Write | -- | Classic 8-core CCDs, Strix commands; CO tuning unverified on this die |
| Zen 5 (Shimada Peak) | TR 9980X, PRO 9995WX | -50 to +10 | RSMU | PPT/TDC/EDC | Read/Write | -- | Model 0x08 (dump B00F81); different SMU addresses (`get_co=0xA3`) |

## How each fact is known

A fact is one of:

- measured: seen on real hardware by a maintainer, with the CPU model named
- reported: one user's report, with its issue or pull request
- from a source: taken from a named outside source, not yet seen on hardware here
- not recorded: in the code, origin not written down

Every fact not listed under a CPU is not recorded. To add or correct one, open an issue with the CPU
model, the BIOS and SMU firmware version and what the tool showed; it goes into src/corecycler/smu/cpus.py.

### Zen 3 (Vermeer)

- Core map: reported. issue #11: a 5600X whose BIOS renumbers core ids; PR #23: a 5600X with CCD 0 fused off

### Zen 3 (Cezanne)

- CO read: from a source. ZenStates-Core APUSettings1 and GetPsmMarginSingleCore: read over RSMU by bare slot

### Zen 5 (Granite Ridge)

- Curve Shaper: from a source. ZenStates-Core commit ae877b6: RSMU 0x84 reads the five bands, RSMU 0xA6 sets one

### Zen 5 X3D (Granite Ridge)

- Curve Shaper: measured. a 9950X3D: a write reads back, one write moves the voltage of both CCDs, a reboot brings the BIOS values back

### Zen 5 (Strix Point)

- CO read: reported. PR #21: an HX 370 on BIOS FA608WV.309 answers 600 to every read, so per-core CO is refused there

### Zen 5 (Strix Halo)

- CO read: reported. issue #25: a Ryzen AI Max+ 395 on SMU firmware 10.100.2.0 answers 525 to every read, so per-core CO is refused there
- CO write: reported. issue #25: writes were accepted and could not be read back

### Zen 5 (Shimada Peak)

- Core map: from a source. ZenStates-Core marks the fuse address uncertain, so harvested parts get no per-core CO

## Temperature maximum (Tjmax)

The tuner stops a test above the limit set for a session, or the model's Tjmax when that is lower, and
holds a model not named here to 89 C, the lowest one known. The Configuration tab offers
a named model no limit above its Tjmax and tells it; a model not named here keeps the whole range.

| Tjmax | Models |
|---|---|
| 95 C | 9950X3D2, 9950X3D, 9950X, 9900X3D, 9900X, 9850X3D, 9800X3D, 9700X, 9700F, 9600X, 9600, 9500F, 9980X, 9970X, 9960X, PRO 9995WX, PRO 9985WX, PRO 9975WX, PRO 9965WX, PRO 9955WX, PRO 9945WX, 7950X, 7900X, 7900, 7700X, 7700, 7600X, 7600, 7500F, 7400F, 7400, 8700G, 8700F, 8705G, 8600G, 8605G, 8500G, 8500GE, 8505G, 8505GE, 8400F, 8300G, 8300GE, 8305G, 8305GE, 7980X, 7970X, 7960X, PRO 7995WX, PRO 7985WX, PRO 7975WX, PRO 7965WX, PRO 7955WX, PRO 7945WX, 5600XT, 5600X, 5600T, 5600F, 5500F, 5700G, 5700GE, 5700, 5600GT, 5600G, 5605GE, 5500GT, 5300G, 5300GE, PRO 5995WX, PRO 5975WX, 3950X, 3900XT, 3900X, 3900, 3800XT, 3800X, 3700X, 3600XT, 3600X, 3600, 3500X, 3500, 3990X, 3970X, 3960X |
| 90 C | 5950X, 5900XT, 5900X, 5800XT, 5800X3D, 5800X, 5700X3D, 5700X, 5600X3D, 5600, 5500X3D, 5500, PRO 3995WX, PRO 3975WX, PRO 3955WX, PRO 3945WX |
| 89 C | 7950X3D, 7900X3D, 7800X3D, 7700X3D, 7600X3D, 7500X3D |
