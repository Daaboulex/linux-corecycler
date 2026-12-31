# Decision: one file says what is known about each CPU, and how

`src/corecycler/smu/cpus.py` holds one row per CPU generation and, for each fact about
it, how the fact is known: measured on real hardware, reported by one user, taken from a
named source, or not recorded. [cpus.md](cpus.md) is generated from that file and the
command sets, and a test fails when the page and the code differ.

Why: the support table was written by hand next to the code and could drift from it, and
nothing said which of its values anyone had seen on hardware. A value with no origin
reads the same as a proven one.

A fact nobody can back stays not recorded. It is never filled with a likely value.
What the machine itself reports comes first: the file gives the bounds and the fallback.
