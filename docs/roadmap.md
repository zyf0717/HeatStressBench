# Roadmap and current limits

The application compares declared outdoor-WBGT operations over generated,
NASA POWER, ERA5, or mapped local inputs while preserving transport defects,
configuration differences, execution measurements, and artifact-local byte
identity.

Current scope limits:

- no independently authored normative/reference implementation;
- no empirical heat-stress dataset or validation study;
- no correctness tolerance, ranking, certification, or publication workflow;
- only the Liljegren outdoor-WBGT operation and six packaged targets;
- one fixed NASA POWER sampling profile, one small ERA5 pilot, and one global
  full-year ERA5 acquisition/sharded-campaign path;
- Docker-only campaigns that require prebuilt images; format-v1 execution is
  serial and format-v2 uses bounded local materialization/execution pools;
- no remote artifact registry, distributed scheduler, or supported Python API;
- pairwise analysis is separate from six-target campaign execution;
- limited Markdown reports; authoritative detail remains in JSON manifests.

Possible later work includes an independent reference project, additional heat
metrics, broader realistic profiles, empirical datasets, more targets,
multi-target analysis assembly, richer reports, remote artifact transport, and
a deliberately versioned Python API.

Any correctness, occupational-guidance, or publication project must define
validation data, acceptance criteria, review, and provenance outside the
always-exploratory runtime.
