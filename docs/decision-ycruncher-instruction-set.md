# Decision: for y-cruncher the instruction set is a ceiling on the binary

y-cruncher ships one binary per CPU family, each built for one instruction set. The
instruction set chosen for a run is a ceiling: the run uses the strongest binary the CPU
can run that needs nothing beyond it. The form names that binary before a start, and a
start is refused with the reason when no installed binary stays within the ceiling.
Which of y-cruncher's tests run is a setting of its own.

Why: the setting used to pick only the tests while the binary always followed the CPU,
so `SSE` on a Zen 4 CPU ran AVX-512 code (issue #32). A label has to say what runs.

The tuner's own tests name their tests and put no ceiling on the binary.

What each binary needs is in the public y-cruncher source, in its `Common.mk`: `08-NHM`
is built for SSE4.1, `11-SNB` for AVX, `12-BD2` for AVX with FMA3 and ABM.
