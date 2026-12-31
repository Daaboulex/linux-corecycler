<!-- markdownlint-disable MD013 -->

# Usage guide

## Quick start

1. Launch CoreCycler (`corecycler` or `python src/corecycler/main.py`). The Curve
   Optimizer needs SMU access: grant it to your user once
   ([Device access](installation.md#device-access)) or launch with `sudo`. Clock stretch
   reads the SMU's PM table, which device access covers; per-core power reads
   model-specific registers, which need `sudo` today. Without
   access it runs with reduced telemetry and a status-bar warning.
2. The CPU topology (cores, CCDs, SMT, X3D) is detected automatically.
3. In the Configuration tab, choose the test program. Use stress-ng if mprime is not
   installed. If a program is reported as not found, see
   [Where CoreCycler looks for a backend](installation.md#where-corecycler-looks-for-a-backend).
4. The default preset is **Standard** (each core 10 min, 1 round); adjust or pick another.
5. Click **Start Test** and watch the core grid: each core lights up as it is tested,
   turning green (passed) or red (failed). The Results tab shows per-core detail.

### Presets

| Preset | Time per core | Rounds | Changing load | Idle watch after each core | Pause between cores | For |
|---|---|---|---|---|---|---|
| Quick check | 2 min | 1 | No | 0 | 0 | Finds clear errors fast and misses rare ones |
| Standard | 10 min | 1 | No | 0 | 0 | A first check after changing a value |
| Thorough | 30 min | 2 | No | 0 | 5 s | Errors that show only now and then |
| Everything | 20 min | 3 | Yes | 1 min | 10 s | Load changes and idle time, closest to daily use |
| Your own settings | yours | yours | yours | yours | yours | Anything else |

The tab shows the preset whose five values match the settings below it, and **Your own
settings** when none does; the test program, temperature limit, stop at the first error
and the cores are not part of a preset. **Cores to test** has one box per core: every
ticked core is tested, and Start refuses when none is ticked.

## Finding optimal CO values (manual)

The manual workflow for tuning AMD PBO Curve Optimizer:

1. **Set conservative starting CO values in BIOS** (e.g. -15 all-core) -- your baseline.
2. **Run a screening pass**: mprime, SSE, Small FFTs, Standard preset
   (~`10 min x core_count`).
3. **Identify failing cores** -- those that cannot sustain -15 at full single-threaded
   boost.
4. **Reduce CO for failing cores** in BIOS (e.g. -15 to -10, or less); leave passing
   cores at -15.
5. **Repeat** until all cores pass.
6. **Extended validation**: switch to Thorough or Everything -- the changing-load and
   idle tests catch instability sustained load misses.
7. **Test other instruction sets**: SSE produces the highest clocks and is most
   sensitive; AVX2 exercises different execution units and can expose other failures.

The **Auto-Tuner** (below) automates this whole loop via runtime SMU writes, with no
per-step reboots.

## Curve-Tuner tab

Reads and writes each core's Curve Optimizer value and the Curve Shaper at runtime
through `ryzen_smu`. The Curve Optimizer table shows the value **Now on the CPU** and a
**Value to set** per core. **Set changed** writes each core whose Value to set differs
from Now on the CPU, which shows in bold (an unreadable core counts as different once a
value was typed or loaded for it), and
**Set all to 0** writes 0 to every core, each after a confirmation that names what it
writes. While the tab is shown it reads the CPU every 5 s into Now on the CPU and the
line under the Curve Shaper grid, and leaves the values being edited alone; **Fill from
CPU** copies what is on the CPU into them, 0 where it cannot be read. Such a 0 only
stands in: the field takes the first value its core reads, unless a value was typed or
loaded into it before. Until then Set changed does not send it and Save values to file
leaves its core out and says so. A field of the Curve Shaper grid stands in the same way
until the Curve Shaper is first read. **Remember current
values** keeps every core's value until the app closes and **Put remembered values back**
writes them again.
**Save values to file** and **Load values from file** use JSON, the same values History
loads from a completed tuning session. Loaded values go over a read of the CPU at that
moment, so every other core shows what it runs then.

The **Curve Shaper** grid holds the margin of each of its five frequency bands, Min to
Max, at -5 C, 50 C and 90 C, filled from the CPU at start, with the read or its reason
below it.
**Write Shaper** writes the grid and **Shaper to 0** writes every margin 0, each after a
confirmation, and both read it back. Write Shaper reads the Curve Shaper first, so a
field that still stood in is written as read, and writes nothing while the Curve Shaper
gives no reading; Shaper to 0 still sends it back. The Curve Shaper applies to every core and stacks
on each core's Curve Optimizer value; only Ryzen 9000 (Granite Ridge) has it here.
`corecycler shaper` prints it and `corecycler shaper --set` writes it from a terminal.

All values written here are **volatile** and reset on reboot; set them in BIOS to make
them permanent. For Zen 2 the tab says "This CPU generation has no Curve Optimizer".
No GUI or CLI path changes PBO limits, the boost limit or the PBO scalar.

## Auto-Tuner

The Auto-Tuner finds each core's most negative stable Curve Optimizer offset through
runtime SMU writes (requires `ryzen_smu`), then proves the whole set under all-core
loads. It runs as its own process, the tuner driver
(`python -m corecycler.tuner.live_hw`): the Auto-Tuner tab and the `corecycler` tuning
commands start it, and closing or crashing the GUI leaves a running session running.
Every test, CO write, sample and event lands in the history database, about 14 MB for
each hour of testing on 16 cores, nearly all of it samples. Those of a passed test are
deleted 30 days after it ended, the next time the tuner starts; its result stays. When
the database fails, the session pauses with every core it owns back at stock, and a
tuner run the tab started raises a dialog naming the failure. While the database cannot
be opened, every tuning command is refused before it starts and changes nothing, Abort
included: that is so while another program holds it for writing, while its file is
read-only or damaged, and when a newer version wrote it. One that opens and then takes
no write, as on a full disk, refuses every command but Abort the same way; each command
asks with one small write. The tab reports a refusal as how the tuner ended and raises
no dialog. An Abort is not asked: over a database that opened it sends every core that
still holds the tuner's value to stock, stored or not. Where it cannot read what the
last boot left, the session keeps its record and the next Resume judges the crash. Where
the database fails only after that question, a started command meets the failure
described above, except a Resume, which is refused the same way, with or without
`--reengage`. So is a Resume that cannot read its session, the CO journal or the stock
marker, the file a failing database leaves beside it: a value a killed tuner left stays
on its core until a Resume reads them, an Abort or a reboot. The tests use y-cruncher,
and the memory stage stressapptest; the tab asks for either when it is not found.

### What a session does

1. **Search, one thread per core**: one core at a time under y-cruncher on one of its
   CPUs, from 0 toward the deepest offset to try (default -50, never below the CPU's
   CO range) in coarse steps of 5, then steps of 1. A new session starts each core
   instead at the value the newest completed session with the same setup, the same
   power state (platform profile, governor, EPP, boost and scaling maximum) and the
   same Curve Shaper ended at, when that value is below 0 and not past the deepest
   offset, unless its `--config` file names `starts`, which then decide alone; a start
   that fails walks
   again from 0 above it. The session's events name where each core started. A value is
   proven after 10 passes taken in rounds with the other cores, 15 s apart; a failure
   sets the core's fail bound and backs it off.
2. **Search, two threads per core**: when every selected core has two online CPUs, the
   same proof with both threads of the core and 6 passes, from the one-thread value.
3. **Each core alone** (LIVE1): every value live at once, each core tested alone again.
4. **Hot all-core** (STEADY): every core enters 3 steps looser than its proven value,
   under a hot load on every selected CPU. A failure that names a core backs that core
   off one step. One that names no core is narrowed by CCD and by half until every group
   that failed holds a core or a smaller group found: each core found alone backs off,
   each group that fails only together loosens and leaves the tighten rounds, and the
   stage runs again only once all of them have; every core loosens only when the full set
   fails and no smaller group does. The groups are tested by a short hot load after a test reports a failure
   under steady heat, and otherwise, a crash included, by the failed load replayed at its
   full length; a crash during a short group makes every later group replay at full
   length. A failure whose exact replay passes is a one-off, once per stage, and moves
   nothing.
5. **Changing loads** (TRANSIENT): burst, warm, burst and idle segments until an hour
   passes without a failure, a failure handled as in STEADY.
6. **Tighten** (TIGHTEN): in rounds, every core still in them tries one step tighter at
   once, for at most 3 rounds; a failure that names a core puts it back and takes it out
   of the rounds, and one that names no core ends them. The rounds also end before a step
   that would put every core an earlier all-core failure moved at or past the value it
   failed at, a one-off included.
7. **Endurance** (ENDURANCE, off by default): hot, burst, warm, burst and idle in a cycle
   until three hours pass clean, a failure handled as in STEADY.
8. **Memory** (MEMORY, on by default): stressapptest on each selected core, skipped with
   the reason when memory is short.
9. **Idle watch** (SOAK, on by default): 30 minutes without load, watching the kernel
   log. A machine check naming a core backs that core off; any other failure, a machine
   check no core is blamed for, kernel trouble or a crash, is narrowed as in STEADY with
   every group watched for the full length, and the core found backs off. The exception is
   a crash whose kernel log holds an uncorrected machine check no core is blamed for: it
   counts an incident and the watch runs again. A back-off here sends the session to
   FINALIZE.
10. **Finishing** (FINALIZE): when a value had to back off after LIVE1, the pass runs
    again from LIVE1 without TIGHTEN; otherwise the session completes with its values.

The tab names each stage in words; the names in brackets are what the session's events
and the command line print. Every length here is a setting, fixed for the session:
the changing-load, tighten and endurance stages repeat until their clean time is
reached, and a cool-down after a heat stop waits until the CPU is cool, within its
shortest and longest time.

### Controls

**Start** begins a session with the settings shown. **Pause** lets a one-core test
finish and stops an all-core test at once, which runs again from its start on resume,
unless the stopped test had already caught a failure naming a core: that failure is
judged and the session goes on from its verdict; **Stop** stops now and drops such a
failure; both put every selected core back to its baseline and keep the
session resumable. **Abort** (with a confirmation) puts every selected core back to its
baseline and stops the session as aborted, which Resume can still take up. A paused or
interrupted session that cannot be read stops as aborted unread by its status alone and
stays in History as stored: every core its CO journal shows it wrote in this boot goes
back to stock, and when the journal cannot be read or another session wrote after it, no
CO is written, so reboot or check the CO before tuning again. **Resume**
goes on with the newest session, **Validate** proves the values that passed in a completed session again, asking first
where a core holds a CO the session did not leave on it,
and **Continue** and **Restart** answer a setup change (below). The tab follows the newest session through the history database,
so a driver started from a terminal shows there too and its controls work on it.

A completed session sets each core milder than the value that passed, by the **Safety
margin**, 5 counts unless it is set, and never above 0
([decision-safety-margin.md](decision-safety-margin.md)). The tab, History and the
session's log show both: the tested value and the final value.

The same actions run headless: `corecycler tune` (with `--config FILE` or `--cores`;
with `--simulate` it walks the new session through and writes no CO, see
[decision-write-permission.md](decision-write-permission.md)), `resume`, `validate`,
`continue`, `restart` and `abort` take a session id, `corecycler status` lists the
sessions, each with the reason it stands as it does, and `corecycler --help` lists the
flags and exit codes. `corecycler margins SESSION_ID` prints, for each core and each 100
MHz of its clock, the deepest offset its one-core tests passed above the shallowest that
failed there, beside the session's own result; it reads only a session that ran with the
Curve Shaper at 0. `corecycler split SESSION_ID` reads a completed session that ran with
the Curve Shaper at 0 and prints each core's CO and the one Curve Shaper value Max takes
at 50 C, set by the core whose single-core limit lies closest to its CO. It writes
nothing: Both mode proves the values before they are used. `corecycler tune --both
SESSION_ID` starts Both mode on that split, as Both mode in the app does after showing
it: a new session takes the parent's configuration, writes the split's CO and Curve
Shaper and proves them together: one core at a time, then under the hot all-core load and a
whole window of changing loads, then with the stages Validate runs. A failure moves the
failing core's CO one step and never the Shaper. A pause, an abort, a close or a database
failure sends the Shaper back to 0 with the cores, a completed session leaves its table
in place until the next reboot, and nothing it proves is applied at boot. A table
another program wrote is left as found at a pause, a close and a database failure, and
the session stays paused until the Shaper is put back or Continue writes its table
again; an abort writes 0 over it. An unread abort cannot tell a Both session from
another, so it leaves the Curve Shaper where it is until the next reboot.

### Settings

The tab shows the cores, the core order (alternate across CCDs, one after another or
random), the deepest offset to try, the safety margin, the temperature limit and the
memory test, idle watch and endurance stages; **Advanced settings** shows every other setting in four groups
(the search, the all-core stages, temperature, and what happens when a test goes wrong).
Every setting has its unit to the right of its box and a line saying what it does; a
duration also reads in minutes or hours. Start refuses a setting outside its range and
names it. Before Start and Restart run over anything the tuner did not set, they ask once,
in short lines: a CO already set on a tuned core, a Curve Shaper other than 0 (the values
found hold only with it), a core left out of the session that holds a CO, and what changed
since the newest session started. The tuner searches each core from 0 or from the newest
completed session with the same setup and power state, never from the BIOS value, and a
reboot brings the BIOS values back. From the command line, `tune` and `restart` print the
same lines and start once given `--acknowledge`.

### Power state and clocks

A session records the power state at Start: the platform profile, governor, EPP, boost
and the scaling maximum frequency. A capped machine (power-saver holding every core at
4300 MHz, for example) runs, and the cap is the session's range: every result belongs to
it, and a session that changes range midway pauses until the power state is put back. A
later session at another range tests the cores there. Every test also records each core's
highest observed clock, sampled ten times a second, and each CPU's scaling maximum;
History shows each core's peak in its own single-core tests of a session, and its highest
clock at every range seen so far beside the scaling maximum of the CPUs it ran on.

### Crash safety

Hard crashes are expected during CO tuning; that is how each core's limit is found.

- **Write-ahead journal**: every CO value is recorded before it reaches the SMU and marked
  survived once a test completes with it. After a crash, Resume reads the journal, the
  kernel log of the boot that died and the stored test rows, and blames what was live at
  the time: the core gets a fail bound there and backs off, and one line in the session's
  log names the core, the value and where it is now. A core that crashes at 0 is
  unstable at stock, and the session pauses. A core that held a value the tuner did not
  write, the BIOS's or another program's, is failed at no value: the session pauses and
  names it. A program's
  fault is recorded into the
  session's log from the journal a resume reads, the dead boot's after a crash or this
  boot's on a resume in the same boot, once each, naming the process, the CPU and core, and
  its time into that boot; one logged between tests in a live session is not read.
- **Quarantine**: three crash-resumes in a row with no test surviving between them put
  every selected core back to 0 and stop the session for good.
- **Setup changes**: the session records the BIOS, kernel, microcode, Curve Shaper, PBO
  limits and app build at Start, and reads the Curve Shaper and PBO limits again before
  each test, when each test ends and before it completes, since another tool can write
  them while the session runs. A test the setup changed under gives no verdict and its
  line in History says why, and a fact that cannot be read pauses the session as a
  failed read, never as a new setup. A resume that finds only the kernel changed after a
  kernel update, at boot, by hand or from the tab, continues by itself as **Continue**
  does and says so in the session's log; `restart` and `abort` never continue by
  themselves. A kernel whose build could not be read, then or now, pauses instead. Any
  other change, alone or with the kernel, and a Validate on a different setup pause
  once, naming every change in one line: put the setup back and resume, or **Continue**
  (carry the proven values into a new session under the new setup) or **Restart** (start
  over with the same settings). Continue asks first when another program wrote a core.
  When the power state moved as well, Continue and Restart wait until it is put back. A
  tuned core whose BIOS CO moved across a reboot is named in the log and changes
  nothing, as the tuner writes that core itself. A continued session proves again what
  the change voids. A new BIOS, microcode or Curve Shaper, a moved held core's CO or a
  change the tuner does not know proves every core again from its value as a start; a
  new PBO scalar or boost limit proves every value again from the single-core class; a
  new core layout runs the two-thread class again; new PPT, TDC, EDC or memory clocks
  run the all-core stages again from steady with the margin; a new tuner version or
  ryzen_smu changes nothing. A new kernel tests every core alone at its value on the new
  setup before it completes, where a value that fails moves and is proven again, and
  from the all-core stages re-enters them from steady. Several changes take the widest
  of these. Another build of a stress program neither pauses the session nor proves
  anything again: its log names the change.
- **Outside writes**: at resume, at the start of each stage, at the launch of every test
  and at its end, and before the final values are written, every core's CO is read back. A
  value the session did not write pauses it at once, and so does a CO that cannot be read;
  a test it turns up in is not judged and is owed again. The session leaves a core that holds another value as it found it
  and writes back the cores that still hold its own value and those it cannot read; a
  core that does not read its boot value afterwards is reported with its value unknown.
  An abort writes every owned core. After a suspend, a core that reads its boot value or
  0 was reset by it and is written again. A plain resume pauses again while the core
  holds the other value. In the tab, Resume asks whether to write the session's values
  again; `corecycler resume SESSION_ID --take-back` does the same headless. Either works
  only in the boot the session wrote its values in.
- **One writer**: the driver holds a lock for its whole run and the Curve-Tuner tab
  takes it for each write, so the two never write at once.
- **Temperature**: above the thermal limit, or the CPU's Tjmax when that is lower, the
  test stops and the tuner cools down and retries the same value; after three such
  retries in a row the next thermal stop pauses. Under the all-core loads the load is held
  when the CPU runs hot and goes on once it has cooled: the hot, burst and idle loads hold at
  the limit on the hottest sensor and go on 10 C under it; the warm load holds Tctl between
  55 and 65 C, or from 2 C above the Tctl read before its load when that is warmer, over the
  same span and never above the hot loads' release, and it holds while Tctl cannot be read.
  A hot, burst or idle test makes up the time it is held, and held more than 300 s in all it
  ends as a thermal stop. A warm test lasts its asked seconds with the hold cycling inside
  them, plus at most the rest of a hold still on when one of its slices ends; one hold longer
  than 300 s, a slice whose load ran under 5 percent of its time, or one whose Tctl went
  unread for more than half of it ends it with no verdict and it runs again; after three
  such warm retries in a row the next pauses the session. Both name where the hold releases and the last reading,
  and every all-core result says how many of its seconds the load ran. The burst and idle
  loads' own planned rests are not heat holds: they neither count toward the 300 s nor
  lengthen the test. A cool-down that does not bring the CPU below the limit within 300 s
  pauses the session. No readable temperature sensor refuses the run, and so does a Tctl
  that gives no reading, since the warm load holds on it.
- **Other schedulers**: a stress tool whose nice value or scheduling policy differs from
  what it was started with (ananicy-cpp renices programs by name) is not a verdict: the
  test is repeated, and if it keeps happening the session pauses naming the program and
  how to stop it. A sched_ext scheduler that runs when the tab is about to start tests
  (Start, Resume, Validate, Continue, Restart) is named first, with Start anyway or
  Cancel. When a session ends, a scheduling service
  (ananicy-cpp, scx_loader, scx) that is enabled but stopped is named with the command
  that starts it again. Manual stress runs judge a renice the same way.
- **Hang watch**: `corecycler hang-watch`, run as the user who tunes (on NixOS a user unit
  of `deviceAccessUser` when `hangReset.enable` and `deviceAccess` are on), resets the
  machine through the kernel's sysrq when two checks 15 s apart find the session's
  heartbeat stopped for more than 120 s while its process lives and is not stopped: in a
  test, the idle watch's included, and between tests (the cool-down, the CO writes, the
  kernel-log read before a test, a verdict's commit). While a session drives, each check
  also writes and syncs a small file next to its history database on a thread of its own,
  and resets the same way when no such write has finished for more than 120 s: a freeze
  that stops the disk while the board's watchdog is still fed, which stops the journal and
  the database together. A write that fails with an error is logged and is no reset. Its
  own log never holds it: a line the journal does not take in time is dropped and counted,
  and once it refuses a line with an error the watch keeps checking and resetting with
  its lines held, and exits for systemd to start it again only at a check that suspects
  no hang and probes no disk. A paused or finished session is never reset. A freeze that
  stops the watch itself while the board's watchdog is still fed is not caught; that is
  left to the kernel's panics and to a reset by hand.

`corecycler resume --interrupted` resumes the one session a crash left running; with none
it does nothing and exits 0, and with two or more it resumes neither and names them. On
NixOS, `services.corecycler.autoResume.enable` runs it at boot with no login: the
`deviceAccessUser` lingers, and a user unit of theirs runs it once `autoResume.delaySeconds`
have passed. After a refusal (the SMU driver not loaded yet, the GUI already driving a
session, another heavy test holding the shared lock, or a database that cannot be opened or
takes no writes)
the unit tries again, three times a minute apart. A paused session is your decision and is never resumed by itself.

## One heavy test at a time

Heavy tests never overlap for one user: each heavy test tool holds one shared lock, a file
in that user's runtime directory, for its whole heavy run and refuses to start while another
tool holds it. Tools run by different users take different files. The tuner driver
holds it from tune, resume, validate, continue or restart (the boot resume included) until
the session comes to rest, and **Start Test** and the Memory tab's stress test hold it for
their run. Abort runs no test and goes ahead; status, margins, split, doctor, shaper and hang-watch
never take it. A refusal names the holder,
`another heavy test holds the shared lock: <its line>`, and the driver then exits 5, so the
boot resume tries again.

Another tool takes the same lock in three steps:

1. Open `/run/user/<uid>/heavy-test.lock`, the uid of the user who runs the tool (under
   sudo, `SUDO_UID`), with `O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC` and mode 0600, never
   `O_TRUNC`. In a shell, `umask 077; exec 9<>"$path"`, never `exec 9>"$path"`, which
   empties the holder's line before the lock is tried; a shell open follows a link. Under
   sudo, a file this open created belongs to root: chown it to `SUDO_UID:SUDO_GID`, or the
   user's own runs cannot open it until reboot.
2. `flock(fd, LOCK_EX | LOCK_NB)`. On `EWOULDBLOCK`, read the file's first line and refuse
   naming it.
3. `ftruncate(fd, 0)`, then write one line at offset 0, `<tool> <pid> <time>` (a name
   without spaces, the process id, the local time in ISO 8601 to the second with its offset,
   like `vkbasalt-faults 4242 2026-10-22T14:25:03+02:00`), and keep the fd open for the whole
   heavy run: the kernel releases the lock when the process exits, however it exits.

Any error in any step refuses, naming it, and never runs unlocked.

## Test programs: instruction set and FFT size

The Configuration tab offers the instruction sets (SSE, AVX, AVX2, AVX-512) only for a
program that lets one be chosen, and the FFT size only for mprime, each size named with
its range. They mean different things per program:

- **mprime** -- the instruction set selects the torture-test instructions and the FFT
  size the range of FFTs. `SSE` with Small FFTs is the most sensitive, highest-boost
  combination.

- **stress-ng** -- no choice, the program picks its instructions itself. It runs its matrix
  product and checks it by computing it twice. A run an older version recorded with `AVX` or
  `AVX2` ran the program's FFT test, which checks no result: its pass says only that nothing
  crashed.

- **stressapptest** -- no choice either. A test started by hand takes the memory that is
  free when it starts, less a reserve of a tenth and at least 1 GB.

- **y-cruncher** -- y-cruncher ships one binary per CPU family, and each binary uses one
  instruction set. The instruction set is a ceiling: the run uses the strongest binary
  your CPU can run that needs nothing beyond it, and the form names that binary before
  you start. On a Zen 4 or Zen 5 CPU `SSE` runs `08-NHM ~ Ushio`, `AVX` `12-BD2 ~ Miyu`,
  `AVX2` `19-ZN2 ~ Kagari` and `AVX-512` the CPU's own binary. A CPU without AVX-512
  gets its strongest binary under `AVX-512` too. **Tests** picks which of y-cruncher's
  component tests run:
  - **All tests** -- every one, including the memory-bandwidth transforms
    (`FFTv4, N63, VT3`).
  - **In-cache tests** -- `BKT, BBP, SFTv4, SNT, SVT`: the compute and small in-cache
    tests.
  - **BKT only** -- scalar-integer Basecase/Karatsuba: the lowest-power, highest-boost
    test.

  A profile file may name its own list under `tests`.

## Recommended settings

| Scenario | Test program | Instruction set | FFT size | Preset |
|---|---|---|---|---|
| Quick screening | stress-ng | -- | -- | Quick check |
| Initial CO tuning | mprime | SSE | Small | Standard |
| Thorough validation | mprime | SSE | Huge | Thorough |
| Comprehensive stability | mprime | SSE | All sizes | Everything |
| AVX2 validation | mprime | AVX2 | Heavy | Standard |

## History tab

**Show** picks the view: **Stress tests by setup** groups the manual runs by BIOS, CO,
Curve Shaper, PBO scalar, boost limit and power limits, with a CO the app could not read
as **not read**, so runs at different values share that row; **All stress tests** lists them
one by one, and **Tuning sessions** lists the Auto-Tuner's sessions, newest first, by
the number their messages and `corecycler resume` use. A manual run during which one of
these changed ends as **Setup changed**: its log names the change, and its result counts
for no setup. One that ended before its last round, at the first error, for heat or for
a program that did not start, is listed as **Ended early**. A session's line names its
core order, deepest offset, passes to prove, BIOS and power state; its table shows each
core's phase, value and the value it failed at, and from its own single-core tests their
count, the last result and its highest clock. The log below lists the session's settings
by the Auto-Tuner tab's names, every test (an all-core or group test with the CPUs it
loaded and each core's value, and any core a machine check was logged on), the events,
the boots it saw and each core's highest clock at every power-state range. **Load these
values into Curve-Tuner** fills the Curve-Tuner tab's Value to set column from a
completed session, and the grid with the Curve Shaper they were proven with; nothing
reaches the CPU until Set changed and Write Shaper. The two hold only together, so a
banner stays until the CPU runs both.

**Delete Selected** deletes the selected runs or sessions, or with no run selected the
selected setup and all its runs. A stress test that is still being recorded cannot be
deleted.

When the window opens it deletes the stress tests that started more than 90 days ago. The
newest one and the tuning sessions stay. `history_retention_days` in
`~/.config/corecycler/settings.json` gives another number of days, and 0 keeps every stress
test. Change it while the window is closed: closing the window saves the settings it holds.
Settings that cannot be read delete nothing and stay as they are; the defaults are in use
until then, and the status bar says so with the place in the file.

## Comparing memory profiles from files

`corecycler compare FILE...` reads records of what was measured and prints what they show.
It reads no hardware, starts no test and writes nothing: applying a memory profile stays
with you. One file holds one JSON object of one of three kinds, and a field the reader does
not know is refused.

A plan names the baseline, the candidate and what counts:

```json
{
  "schema": 1,
  "record": "plan",
  "baseline": "5600 CL36",
  "candidate": "6000 CL30",
  "primary": {
    "metric": "tokens_per_s",
    "higher_is_better": true,
    "useful_gain_percent": 2.0
  },
  "guardrails": [
    {
      "metric": "first_token_ms",
      "higher_is_better": false,
      "tolerated_loss_percent": 1.0
    }
  ],
  "minimum_blocks": 5
}
```

A run is one profile on one boot. `observed` is what the firmware trained, read
independently of what was requested. A boot that never came back is still given, with
`boot` and `observed` as `null`. Every fact held fixed goes into `context`; runs whose
context differs are not compared. A profile name stands for one set of requested settings:
a retuned profile takes a new name.

```json
{
  "schema": 1,
  "record": "run",
  "origin": "measured",
  "context": {
    "bios": "1.20",
    "cpu_tuning": "CO as proven, Shaper 0",
    "workload": "bench 1.0, model m, 8 threads"
  },
  "profile": "6000 CL30",
  "requested": {
    "speed_mt": 6000,
    "tCL": 30
  },
  "observed": {
    "speed_mt": 6000,
    "tCL": 30
  },
  "spd_checksums": {
    "DIMM_A1": "ok",
    "DIMM_B1": "ok"
  },
  "boot": "boot id of this boot",
  "phase": "confirmation",
  "block": 1,
  "completed": true,
  "error_sources": {
    "kernel log": true,
    "EDAC": true
  },
  "errors": [],
  "metrics": {
    "tokens_per_s": [
      41.2,
      41.5,
      41.3
    ],
    "first_token_ms": [
      212,
      209,
      215
    ]
  }
}
```

An inventory describes the machine. It is shown and ranks nothing; what is not known is
`null`.

```json
{
  "schema": 1,
  "record": "inventory",
  "board": "board name",
  "bios": "1.20",
  "cpu": "CPU name",
  "modules": [
    {
      "slot": "DIMM_A1",
      "part": "part number",
      "size_gb": 32,
      "ranks": 2,
      "base_speed_mt": 5600,
      "configured_speed_mt": 6000
    },
    {
      "slot": "DIMM_B1",
      "part": "part number",
      "size_gb": 32,
      "ranks": null,
      "base_speed_mt": 5600,
      "configured_speed_mt": 6000
    }
  ],
  "clocks_mhz": {
    "FCLK": 2000,
    "UCLK": 3000,
    "MCLK": 3000
  },
  "cpu_memory_spec": {
    "speed_mt": 5600,
    "applies_to": "one module per channel",
    "source": "the maker's product page"
  }
}
```

Why a run earns no credit and how a gain is judged is in
[decision-memory-compare.md](decision-memory-compare.md).

## Understanding results

Core grid colors -- **blue**: testing now; **green**: passed, or proven by the
Auto-Tuner; **red**: failed; **orange**: tested without a verdict; **gray**: pending, or
still searching; **purple**: memory stress (all cores at once).

| Outcome | Meaning | Typical cause |
|---|---|---|
| MCE (`mce`) | The kernel logged a machine check naming the tested core, in any phase (stress, idle, load transition); the detail names the phase | CO too aggressive: voltage too low for the requested frequency |
| Computation (`computation`) | Stress test got a wrong result (rounding, sumout, mismatch) | CO too aggressive: subtle numerical instability |
| Crash (`crash`) | Stress process died of SIGILL, SIGBUS, SIGFPE or SIGSEGV | Core instability causing instruction faults |
| Thermal (`thermal`) | The temperature limit stopped the test | Cooling, not CO |
| Suspect (`aborted`, `hung`, `soft_lockup`) | Stress process died of SIGABRT or SIGTRAP, finished no test within its window while still using CPU, or the kernel logged a soft lockup on one of its CPUs | The core or software: the Auto-Tuner fails a value only when it happens twice |
| Machine check without a core (`mce_unattributed`) | The kernel logged a machine check of a part the cores share, or one without its details, such as a corrected ECC error | Memory, fabric or cache: no CO verdict, unless a corrected one comes back at the same core and value and at no other core |
| Kernel trouble (`kernel_trouble`) | The kernel logged a hard lockup, an RCU stall, a panic, an Oops, a kernel BUG or a bad page | The system: no pass stands beside it, and the Auto-Tuner retries the step |
| Apparatus (`stall`, `killed`, `startup` and the rest) | The test itself could not be judged | Not a CO verdict: the Auto-Tuner retries the step |

**MCE errors are the most serious**: the CPU detected an actual hardware-level error, so
reduce that core's CO (make it less negative). **Computation errors** are the most common
CO-tuning failure. An MCE in the idle phase is a failure mode sustained-load tests miss
entirely.

A test started by hand fails a core only for an MCE, a computation error or a crash.
After any other outcome the core has **no verdict**, with the reason beside it. Over
several rounds one failure fails the core, and one round without a verdict leaves it
without one. What the pause after a core's test shows still counts for that core.
A round you stop during its load says nothing, so the core keeps what its earlier rounds
said. Stopped in the log check after the load, it has no verdict either. An
error the CPU still held from before the run is told as a note and fails no core. An MCE
that names a core other than the one under test fails the core it names, with a line and
a History row of its own, also when you did not choose that core. A pass still counts
when other programs used the core meanwhile, and the Test Log and the run's events say
how much they took. History writes a run as `13P/1F/2?`: passed, failed, and no verdict
or never tested.

A suspect is not a verdict by itself, since a program can abort or hang for its own
reasons. The Auto-Tuner retries the first suspect at a core and value, or at an all-core
load's values, as it retries a test it could not judge, and fails that value at the
second in the session. A suspect at a core's baseline value, with the Curve Shaper at 0,
shows that outcome happens with no offset, so for the rest of the session it is never a
verdict and never counts. A suspect that comes with a machine check on the tested core,
or with the kernel's fault line for the stress process on one of its CPUs, fails the value
at once. An outside or OOM kill, a stop the tuner sent, a containment or scheduling fault,
an unknown exit code, a launch failure and a hang with no CPU used stay apparatus; any of
them, a thermal stop or kernel trouble in the same test outranks a suspect.

A segfault or trap of another program that the kernel logs during a test is never a
verdict, whatever CPU it names. The Auto-Tuner keeps each one with the test as evidence,
with the test's start, and its log shows the fault as about N s into the test, which
compares the kernel log's clock with that start. A test run with **Start Test** keeps none.
