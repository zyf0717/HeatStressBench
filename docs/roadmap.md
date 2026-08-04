# Roadmap and current limits

The current application provides the primitives and workflows for a narrow
exploratory question: compare declared outdoor-WBGT operations over generated,
NASA POWER, ERA5, or mapped local inputs while preserving transport defects,
configuration differences, execution measurements, and local byte identity.

Known scope limits are:

- no independently authored normative/reference implementation;
- no empirical heat-stress dataset or validation study;
- no correctness tolerance, ranking, certification, or publication workflow;
- only the Liljegren outdoor-WBGT operation and six packaged targets;
- one fixed NASA POWER sampling profile and one small ERA5 pilot;
- no public command that projects a dataset, runs all targets, and assembles a
  comparison campaign;
- local directory evidence with manual transfer, not a remote registry;
- Docker-only evaluated execution and no supported Python API;
- limited report rendering: authoritative detail remains in `result.json`.

Plausible later exploratory work includes an independently implemented
reference project, additional heat metrics, broader realistic profiles,
empirical datasets, more target candidates, richer report generation, and a
deliberately versioned Python API.

Any future correctness, occupational guidance, or publication project must
define validation data, acceptance criteria, review, and provenance outside the
always-exploratory runtime. Those concerns should not become hidden execution
gates that prevent the current tool from recording disagreement or failure.
