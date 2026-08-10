"""Application error vocabulary."""


class HeatStressBenchError(Exception):
    """Base class for expected command failures."""


class RecordError(HeatStressBenchError):
    """An evidence or definition record is invalid."""


class ExecutionError(HeatStressBenchError):
    """An exploratory operation could not execute safely."""


class DataError(HeatStressBenchError):
    """A dataset could not be built or verified."""


class TargetError(HeatStressBenchError):
    """A target recipe or invocation failed."""


class RunError(HeatStressBenchError):
    """A run definition, state, or output is invalid."""


class CampaignError(HeatStressBenchError):
    """A campaign definition, state, execution, or output is invalid."""


class GenerationError(DataError):
    """Deterministic generation failed."""


class BundleError(DataError):
    """A dataset bundle is invalid."""


class VerificationError(DataError):
    """Provider-specific verification failed."""
