# Architecture

The package has two dependency layers. `heatstressbench.framework` owns
canonical records, local evidence, isolated process execution, and resumable
state. `heatstressbench.app` owns all data-provider, WBGT, target, workflow,
resource, reporting, and CLI behavior. Dependencies point from the application
to the framework.

One packaged resource index names built-in profiles, targets, and runs. The CLI
also accepts explicit local JSON definitions. Definitions cannot identify
Python modules or extend dispatch; the four run implementations are a literal
mapping in application code.

There is no study layer, repository validator, task graph, runtime plugin
system, or repository-history provenance. Python imports are not a supported
v1 API.

