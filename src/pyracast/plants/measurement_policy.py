LEGACY_MEASUREMENT_POLICY = "manual-over-settlement-over-provisional-hour-v2"
MEASUREMENT_POLICY = "manual-over-settlement-over-provisional-hour-v3"
MEASUREMENT_POLICIES = frozenset({LEGACY_MEASUREMENT_POLICY, MEASUREMENT_POLICY})


def uses_scoped_manual_policy(policy: str) -> bool:
    return policy == MEASUREMENT_POLICY
