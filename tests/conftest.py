from __future__ import annotations

import os


# Unit/API test processes use an explicit Dedicated TEST profile. Production
# startup and missing-setting behavior remain covered by Settings tests that
# delete or override these values before constructing the model.
os.environ.setdefault("AI_BOX_PUBLIC_ORIGIN", "http://localhost:8080")
os.environ.setdefault("AI_BOX_KEYCLOAK_PUBLIC_ORIGIN", "http://localhost:8081")
os.environ.setdefault("AI_BOX_LINE_HANDOFF_ENABLED", "false")
os.environ.setdefault("AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON", '{"v1":null}')
os.environ.setdefault("AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE", "0")
os.environ.setdefault("AI_BOX_LINE_HANDOFF_CONFIG_GENERATION", "1")
