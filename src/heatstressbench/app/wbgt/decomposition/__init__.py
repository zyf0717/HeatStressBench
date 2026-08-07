"""Target-native WBGT decomposition."""

from heatstressbench.app.wbgt.decomposition.components import (
    extract_components,
    validate_components,
)
from heatstressbench.app.wbgt.decomposition.contributions import (
    analyze_component_contributions,
)
from heatstressbench.app.wbgt.decomposition.mechanisms import (
    analyze_mechanisms,
)
from heatstressbench.app.wbgt.decomposition.reporting import (
    analyze_decomposition,
    default_decomposition_output,
    write_decomposition_analysis,
)

__all__ = [
    "analyze_component_contributions",
    "analyze_decomposition",
    "analyze_mechanisms",
    "default_decomposition_output",
    "extract_components",
    "validate_components",
    "write_decomposition_analysis",
]
