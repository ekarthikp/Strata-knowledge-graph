# ARXML questions: agents with grep vs agents with Strata

Twelve questions about the ECU configurations and C code of TOPPERS a-comstack and ATK2 (atk2-sc1):
parameter values, filters by value, reverse references, a signal followed through Com, EcuC, PduR and CanIf,
configured callbacks and the C functions that define them, OS alarms, resources and schedule tables.

- `ecuc.py`, `gold.py`: reference answers read with `xml.etree` and regular expressions, independent of Strata.
- `qs/`: the questions. `q`: the gatekeeper every agent goes through; it logs the characters each command returns.
- `INSTRUCTIONS_*.md`: what the agents were given. `score.py`: F1 per question against the reference answers.

The scripts expect the snapshot in `/tmp/arb/snap` (the two repositories without `.git`) and the graph in
`/tmp/arb/strata.db`; edit the paths at the top of `q`, `gold.py` and `score.py` to run elsewhere.
