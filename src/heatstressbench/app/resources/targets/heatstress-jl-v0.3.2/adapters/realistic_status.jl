# SPDX-License-Identifier: Apache-2.0

function normalized_status(diagnostic, ordinal)
    input_status = diagnostic.input_status[ordinal]
    closure_mismatch = diagnostic.irradiance.closure_mismatch[ordinal]
    globe_reason = diagnostic.globe.reason[ordinal]
    wet_reason = diagnostic.natural_wet_bulb.reason[ordinal]
    value = diagnostic.result.wbgt_c[ordinal]
    closure_mismatch && return "irradiance-closure-mismatch"
    input_status == InputAccepted || return "invalid-input"
    reasons = (globe_reason, wet_reason)
    NonFiniteResidual in reasons && return "non-finite"
    ResidualValidationFailed in reasons && return "residual-validation-failed"
    IterationLimit in reasons && return "iteration-limit"
    Unbracketed in reasons && return "unbracketed"
    any(reason != NoFailure for reason in reasons) && return "target-error"
    (ismissing(value) || ismissing(diagnostic.globe.value_c[ordinal]) ||
        ismissing(diagnostic.natural_wet_bulb.value_c[ordinal])) && return "target-error"
    (!isfinite(value) || !isfinite(diagnostic.globe.value_c[ordinal]) ||
        !isfinite(diagnostic.natural_wet_bulb.value_c[ordinal])) && return "non-finite"
    return "ok"
end
