<!-- markdownlint-disable MD013 -->

# Verdicts

What decides that a test counts, and where each kind of rule lives.

## Where a rule lives

| Layer | Holds |
|---|---|
| Engine (`engine/execution.py`) | Facts about one stress run: the CPUs it ran on, how long the least busy of them worked, the work it did, how it ended, its output, and kernel records in its window. An end-of-run check is one arm of the supervisor's grading chain, in precedence order. It stays a chain, not a table, because the mutation check proves that order by swapping neighbouring arms. |
| Rig (`tuner/live.py`, `tuner/live_hw.py`) | Facts read from the machine around a test: the setup facts, the CO read when a test starts and when it ends, and the kernel log between tests. |
| Machine (`tuner/machine/`) | Rules over several tests: strikes, re-proof, replays and the stages. The fake world's walk explores every rule there. |

## Decisions

- **Other programs' load.** A pass under it still counts and keeps a note of the share they took. Voiding a long test for a background app would cost hours, while the load only shortens the test. A run that did under half its work has no verdict anyway.
- **No verdict.** A run has none when a CPU of its lane worked for less than half of the time the payload was let run (y-cruncher sets each of its tests up on one CPU, so a second for each is left out, and a twentieth of the time is always asked), when the payload ends by itself before it is stopped, when a stop cuts the log check after its load, or when a core's CO or a setup fact moved while it ran.
- **Strikes.** An abort, a hang while the payload still works, or a soft lockup on the lane may be software. The first at a core and value is retried and the second fails it. Hardware evidence in the same window fails it at once. An outcome also seen at stock counts as software for the rest of the session.
- **Clock stretch** is recorded, not judged. Each test's samples hold every core's cpufreq clock, PM table clock, effective clock, C0 and voltage, and y-cruncher's speed per test, so a rule can be set from data later. No one of these signals is trusted alone.
- **HOT memory** has no floor. A smaller HOT run still loads every core, and the run logs the size it used.
- **The Memory tab's stress test** takes the kernel's word over the tool's. A machine check or a rise of an EDAC error counter during the run, or within one machine-check poll after it, fails it whatever the tool printed, because a corrected error leaves the tool's own check clean. One the kernel reported before the tool started is told as from before the run and judges nothing. A kernel with the Correctable Errors Collector (`RAS: Correctable Errors collector initialized.` at boot) takes a corrected ECC error before its details are logged and before EDAC counts it. Only the line `Machine check events logged` is left, so that line without details counts as a corrected machine check, here and in every CPU test. Kernel trouble or a program fault takes a pass away and leaves no verdict. An error source that could not be read is named in the result and counts neither as clean nor as faulty, so a pass with unread sources rests on the tool alone.

## The deep fault walk

`tests/test_tuner_futures.py` marks its deepest walks slow, and no gate runs them. After a change to the machine, run them with `-m slow`. They have found defects that every fast test missed.
