# Execution

Target restoration may use the network. Evaluated execution does not: target
containers use a read-only root, no network, no credentials, dropped
capabilities, no privilege gain, an isolated temporary directory, and only
explicit input/output mounts.

Mandatory checks are technical: parse records, bind required inputs, verify
declared upstream content identities, expose process failures and timeouts, and
reject malformed or misaligned result transport. Scientific applicability,
agreement, review, evidence, and pinning never determine whether an exploratory
run may execute.

