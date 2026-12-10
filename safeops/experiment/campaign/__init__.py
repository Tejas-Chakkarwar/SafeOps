"""The Milestone 14 campaign evidence core (decision 0047 and its M14B-0 owner amendment, A1).

Pure, offline primitives only: the frozen Phase-A and do-nothing schedules, the append-only
campaign manifest, deterministic state reconstruction with the frozen retry, canonical and stop
rules, and the replay-population library. Nothing here runs a unit, contacts a provider or a
cluster, writes a run record, or is reachable from the command line. The control plane, the
campaign command and the do-nothing runner are later M14B pieces (0047 amendment A1).
"""
