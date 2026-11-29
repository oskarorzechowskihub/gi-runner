"""The list of real sources. Adding a source = one adapter module + one line here."""
from __future__ import annotations

import os
from pathlib import Path

from .adapter import SourceAdapter
from .adapters.eli import EliLegalActs
from .adapters.fcdo import FcdoAdviceUpdates
from .adapters.gleif import GleifIssuedLeiCounts
from .adapters.europe import EcbKeyInterestRates, EurostatHicpEuroArea, EurostatEuCore
from .adapters.govpl import RmLegislativeAgenda
from .adapters.gus_dbw import GusDbwIndicators
from .adapters.noaa_space_weather import NoaaSpaceWeather
from .adapters.nbp import NbpExchangeRates, NbpGoldPrice
from .adapters.sejm import SejmInterpellations, SejmLegislation, SejmMembers, SejmProceedings, SejmVotings
from .adapters.worldbank import WorldBankCoreIndicators
from .adapters.worldbank_projects import WorldBankProjects
from .adapters.worldbank_sector_indicators import WorldBankHistoricalLogistics, WorldBankRenewableEnergy, WorldBankResearchActivity
from .adapters.gus_bdl import GusBdlRegional
from .adapters.press import EcPressCorner, FedPressReleases
from .adapters.governments import AustraliaPmMedia, FederalRegisterDocuments, GovUkPressReleases, JapanPmNews  # noqa: F401  (AustraliaPmMedia kept, not scheduled)
from .adapters.usa import UsTreasuryDebtToPenny
from .adapters.who_hale import WhoHealthyLifeExpectancy
from .adapters.hazards import EmscFeltEarthquakes  # noqa: F401  (adapter kept, not scheduled — see below)

DB_NAME = "gi_sources.sqlite3"


def build_adapters() -> dict[str, SourceAdapter]:
    adapters: list[SourceAdapter] = [
        SejmProceedings(),
        SejmVotings(),
        SejmLegislation(),
        SejmMembers(),
        SejmInterpellations(),
        EliLegalActs(),
        RmLegislativeAgenda(),
        NbpExchangeRates(),
        NbpGoldPrice(),
        GusDbwIndicators(),
        EcbKeyInterestRates(),
        EurostatHicpEuroArea(),
        WorldBankCoreIndicators(), WorldBankProjects(), GusBdlRegional(), EurostatEuCore(), FedPressReleases(), UsTreasuryDebtToPenny(), EcPressCorner(), GovUkPressReleases(), FederalRegisterDocuments(), JapanPmNews(),
        NoaaSpaceWeather(),
        WhoHealthyLifeExpectancy(),
        GleifIssuedLeiCounts(),
        WorldBankRenewableEnergy(),
        WorldBankHistoricalLogistics(),
        WorldBankResearchActivity(),
        FcdoAdviceUpdates(),
        # AustraliaPmMedia is NOT scheduled: rights are open (CC BY 4.0) and /rss.xml answered at first, but after a few requests
        # (2026-11-25) www.pm.gov.au served an Imperva bot challenge (HTML) to every non-browser client; GI does not get around it.
        # EmscFeltEarthquakes is NOT scheduled: www.emsc-csem.org redirects every non-browser User-Agent to an HTML mobile site
        # (checked 2026-11-25) and the FDSN query API is robots-disallowed; GI never disguises itself as a browser.
    ]
    result: dict[str, SourceAdapter] = {}
    for adapter in adapters:
        if not adapter.source_id or adapter.source_id in result:
            raise ValueError("duplicate or empty source id: %r" % adapter.source_id)
        if not adapter.allowed_hosts:
            raise ValueError("source without host allowlist: " + adapter.source_id)
        result[adapter.source_id] = adapter
    return result


def data_dir(explicit: str | None = None) -> Path:
    """Local data live outside the checkout: explicit argument, then GI_SOURCES_DATA_DIR, then LOCALAPPDATA."""
    chosen = explicit or os.environ.get("GI_SOURCES_DATA_DIR")
    if chosen:
        path = Path(chosen)
    else:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
        path = Path(base) / "GlobalIntelligence" / "sources"
    path = path.resolve()
    package_root = Path(__file__).resolve().parent.parent
    if path == package_root or package_root in path.parents:
        raise ValueError("DATA_DIR_INSIDE_CHECKOUT")
    return path


def store_path(explicit: str | None = None) -> Path:
    return data_dir(explicit) / DB_NAME
