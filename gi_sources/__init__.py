"""Real public-source adapters for Global Intelligence (Poland first).

This package is a separate lane from the GEOFON/S01 path in the repository root:
it has its own process, its own SQLite store outside the checkout, and it never
imports the gated runtime modules. See gi_sources/README_PL.md.
"""

APP_VERSION = "0.1.0"
READ_CONTRACT = "gi-read/1"
# Shared ecosystem contracts defined in swiat-dzisiaj-portal/packages/ecosystem-contracts.
# GI exports conform to them instead of defining parallel ones.
AUDIT_CONTRACT = "sd-audit/1"
AUDIT_CONTRACT_V2 = "sd-audit/2"
MODULE_STATUS_CONTRACT = "sd-module-status/1"
