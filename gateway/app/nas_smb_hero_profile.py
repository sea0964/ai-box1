from __future__ import annotations


NAS_SMB_HERO_APPROVED_IPV4 = "127.0.0.1"
NAS_SMB_HERO_PORT = 14445
NAS_SMB_HERO_SHARE_NAME = "aibox-demo-nas"
NAS_SMB_HERO_USERNAME = "aiboxnasfixture"
NAS_SMB_HERO_SCOPE_REF = (
    f"cifs://{NAS_SMB_HERO_APPROVED_IPV4}:{NAS_SMB_HERO_PORT}/"
    f"{NAS_SMB_HERO_SHARE_NAME}"
)
