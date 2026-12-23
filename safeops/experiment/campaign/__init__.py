"""The Milestone 14 campaign evidence core (decision 0047 and its M14B-0 owner amendment, A1).

Pure, offline primitives only: the frozen Phase-A and do-nothing schedules, the append-only
campaign manifest, deterministic state reconstruction with the frozen retry, canonical and stop
rules, and the replay-population library (M14B-1); the freeze and admission control plane
(M14B-2: freeze.py, evidence.py, money.py, admission.py), which validates supplied evidence and
the actual freeze bytes and records admission decisions; and M14B-3a's qualification manifest,
durable attempt evidence and reconciliation evidence (qualification.py, durable.py,
reconciliation.py: file I/O only, 0047 A19); and M14B-3b-1's rebuild authority and durable
one-shot binding with the Q6 retained-detail parser (rebuild.py, refusal_detail.py) and campaign
opening with the coherent checkout observation (opening.py). These core modules never run a unit,
contact a provider or a cluster, or write a run record. Only the `execution` subpackage builds
runners and wraps the provider request seam, for the pre-M14 qualification (M14B-3a), and drives
the physical rebuild through its backend seam (M14B-3b-1); nothing here is reachable from the
command line yet. The campaign command, the Phase-A runner and the do-nothing runner are later
M14B pieces (0047 amendment A1).
"""
