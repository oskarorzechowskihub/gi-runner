"""Explicitly licensed WDI series for energy, historic transport and research."""

from decimal import Decimal

from ..adapter import Limits, Rights, SchedulePolicy
from .worldbank import NON_NEGATIVE, SHARE, SUPPLEMENT, WorldBankCoreIndicators

WDI = "https://data.worldbank.org/indicator/"
TERMS = "https://datacatalog.worldbank.org/public-licenses#cc-by"
ENERGY = "EG.FEC.RNEW.ZS"
LOGISTICS = "LP.LPI.OVRL.XQ"
RESEARCHERS = "SP.POP.SCIE.RD.P6"
RD_SPENDING = "GB.XPD.RSDV.GD.ZS"


class WorldBankRenewableEnergy(WorldBankCoreIndicators):
    source_id = "worldbank-renewable-energy"
    title = "Bank Światowy i IEA — zużycie energii odnawialnej"
    homepage = WDI + ENERGY
    parser_version = "worldbank-renewable-energy/1"
    domain = "energy"
    rights = Rights(
        ref=SUPPLEMENT + source_id,
        attribution="Bank Światowy, World Development Indicators, EG.FEC.RNEW.ZS. Źródło danych: IEA Energy Statistics. CC BY 4.0. Wybór: GI.",
        terms_url=TERMS, public_projection="ALLOW",
        note="The World Bank indicator page explicitly licenses the numeric series. Do not reuse IEA portal content.",
    )
    schedule = SchedulePolicy(interval_seconds=7 * 86400, freshness_seconds=30 * 86400)
    limits = Limits(minimum_interval_seconds=1, timeout_seconds=45, max_requests_per_run=2, max_response_bytes=4_000_000)
    INDICATORS = {
        ENERGY: ("LEVEL", "%", "Odnawialna energia w zużyciu końcowym", "NOT_APPLICABLE"),
    }
    BOUNDS = {ENERGY: SHARE}                  # GI-I39: share of total final energy consumption


class WorldBankHistoricalLogistics(WorldBankCoreIndicators):
    source_id = "worldbank-historical-logistics"
    title = "Bank Światowy — historyczny indeks sprawności logistycznej"
    homepage = WDI + LOGISTICS
    parser_version = "worldbank-historical-logistics/1"
    domain = "transport"
    rights = Rights(
        ref=SUPPLEMENT + source_id,
        attribution="Bank Światowy, Connecting to Compete — Logistics Performance Index, LP.LPI.OVRL.XQ (2007–2022). CC BY 4.0. Wybór: GI.",
        terms_url=TERMS, public_projection="ALLOW",
        note="Published historical index on a 1–5 scale. No LPI 2.0 data, partner data or inferred estimates.",
    )
    schedule = SchedulePolicy(interval_seconds=30 * 86400, freshness_seconds=120 * 86400)
    limits = Limits(minimum_interval_seconds=1, timeout_seconds=45, max_requests_per_run=2, max_response_bytes=5_000_000)
    FIRST_YEAR = 2007
    LAST_YEAR = 2022
    INDICATORS = {
        LOGISTICS: ("LEVEL", "pkt (1–5)", "Sprawność logistyczna (indeks historyczny)", "NOT_APPLICABLE"),
    }
    BOUNDS = {LOGISTICS: (Decimal(1), Decimal(5))}     # GI-I39: the index is defined on a 1–5 scale


class WorldBankResearchActivity(WorldBankCoreIndicators):
    source_id = "worldbank-science-rd"
    title = "Bank Światowy i UNESCO UIS — badacze i wydatki na badania i rozwój"
    homepage = WDI + RESEARCHERS
    parser_version = "worldbank-science-rd/1"
    domain = "science"
    rights = Rights(
        ref=SUPPLEMENT + source_id,
        attribution="Bank Światowy, World Development Indicators. Źródło danych: UNESCO Institute for Statistics. CC BY 4.0. Wybór: GI.",
        terms_url=TERMS, public_projection="ALLOW",
        note="Two explicitly licensed series only. Reporting years differ by country and indicator.",
    )
    schedule = SchedulePolicy(interval_seconds=7 * 86400, freshness_seconds=30 * 86400)
    limits = Limits(minimum_interval_seconds=1, timeout_seconds=45, max_requests_per_run=3, max_response_bytes=5_000_000)
    YEARS = 10
    INDICATORS = {
        RESEARCHERS: ("LEVEL", "na mln mieszkańców", "Badacze w działalności B+R", "NOT_APPLICABLE"),
        RD_SPENDING: ("SHARE_OF_GDP_PCT", "% PKB", "Nakłady na badania i rozwój", "NOT_APPLICABLE"),
    }
    BOUNDS = {RESEARCHERS: (Decimal(0), Decimal(1_000_000)),   # GI-I39: people per million people
              RD_SPENDING: NON_NEGATIVE}                        # spending in % of GDP
