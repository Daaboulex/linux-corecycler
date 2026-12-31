# Design rules

Decisions that shape the project and that no check enforces. The rules for working on it
are in [CONTRIBUTING.md](../CONTRIBUTING.md#project-rules).

## The tuner

- Every fact the tuner logs or shows is read from the machine and named for where and when
  it was read, never a constant or an old read. What the BIOS applied and what the sensors
  read are the sources.
- The tuner's rules come from measured data. A mechanism is added only when data shows the
  need.
- A decision uses only data from before it.
- The auto-tuner tunes both the Curve Shaper and the Curve Optimizer. A CO-only run is not
  the tuning run.
- A detector with no producer is wired, not dropped.
- A fix for one CPU ships with an offline proof that every other generation is unchanged.
  A CPU without Curve Optimizer says so instead of failing.

## Recorded data

- Recorded data is designed for least disk use and crash safety: held in RAM where it can
  be, compressed, no NVMe wear, no unbounded files.
- Every test goes into the one database through one writer, with no field nothing reads.
  Before adding a reader, file, table or interval, reuse an existing one.
- A row shape changes only after the measured design comes to the owner.

## The GUI

- The UI is read at a glance like a tool, not a conversation: labels, values and short
  states, no sentences where a word or a number does.
- One theme for the whole UI: every tab uses the same tiles, buttons, headings, spacing and
  colors, and fills the window.
- Colors state facts and never judge a value: a deeper CO is not bad. Warning colors are
  only for input or states that block an action.
- The left panel with the processor, cores, CCDs and per-core status stays on every tab.
- Controls use the space smartly: no rows of buttons stretched across the screen and no
  large empty areas.
- A value you can type into looks typeable at rest and shows its hover, typing, changed,
  invalid and locked states.
- The Auto-Tuner keeps one stable set of buttons in fixed places. What does not apply is
  greyed, never hidden, so the screen does not change shape between states.
- The Monitor keeps its per-core view and graphs, with the summary values on top.
- The UI never recommends deleting runs. Delete stays possible, but nothing nudges toward
  it.
- A UI redesign starts from how comparable tools lay the same thing out.
- A redesign keeps the controls that help and adds what is missing. It never strips working
  buttons, tables or views to look simpler.

## The GUI under sudo

`sudo` drops the desktop identity, and `main.py` hands it back from the invoking user's
session. To see what Qt reads, run
`env -u XDG_CURRENT_DESKTOP qtdiag6 | grep 'Platforms requested'`: it prints `kde,generic`
with the identity and `unknown,generic` without. `KDE_FULL_SESSION` alone still carries it.
