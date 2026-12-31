# Decision: memory profiles are compared from files, and nothing is written

`corecycler compare` reads records of what was measured and says what they show. It
reads no hardware, starts no test, asks for no reboot and writes no timing, voltage or
firmware setting. Every result ends with "No change applied."

Why: a Curve Optimizer value is volatile and the tool can read it back and take it back.
A memory profile is trained by the firmware before the tool runs, so the tool can neither
own it nor restore it, and a wrong one can corrupt data without any error the kernel
reports. Choosing and applying a profile stays with the person at the machine.

What earns credit follows from that:

- Every attempt is given, also a boot that never came back. One attempt of the
  candidate that earns no credit leaves the candidate without credit.
- What the firmware trained is recorded apart from what was requested. Where they differ,
  the requested profile was not tested.
- Unknown is not a pass: settings not observed, an SPD checksum not checked, an error
  source not read, a run that did not complete.
- A synthetic record is shown and never credited.
- A checksum mismatch is recorded as seen at its slot. It does not say whether the read
  or the module is at fault.

How a gain is judged:

- Samples from one boot share its training and its temperature, so they count as one
  block. Evidence is counted in blocks, each holding one boot of the baseline and one of
  the candidate.
- Discovery runs choose what to test. Only confirmation runs decide, so a profile is not
  credited on the data that picked it.
- The plan states the metric, the gain worth having and the tolerated losses. The
  candidate measured better only when the low end of the one-sided 95 % interval of its
  gain lies above the gain asked, and no guardrail can have lost more than tolerated.
- The result says "best observed among the eligible profiles for this workload" within
  the context the runs held fixed. It never says a profile is safe, the fastest possible
  or stable.

Open: should the Memory tab write the inventory record, so that it is not typed by hand?
