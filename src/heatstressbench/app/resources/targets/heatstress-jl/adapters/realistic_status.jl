# SPDX-License-Identifier: Apache-2.0

function normalized_status(result, ordinal)
    value = result.wbgt_c[ordinal]
    globe = result.globe_temperature_c[ordinal]
    wet = result.natural_wet_bulb_c[ordinal]
    (ismissing(value) || ismissing(globe) || ismissing(wet)) && return "non-convergent"
    (!isfinite(value) || !isfinite(globe) || !isfinite(wet)) && return "non-finite"
    return "ok"
end
