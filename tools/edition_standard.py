"""Shared production vocabulary for the GI package, MASTER and intake."""

STANDARD = "sd-edition-production/2"
VARIANTS = ("ekspres", "koneser")
REGIONS = ("poland", "europe", "asia", "africa", "middle_east", "north_america", "south_america", "oceania", "global")
DOMAINS = ("politics", "economy", "security", "science", "health", "energy", "climate", "technology", "companies", "society")
CELLS = {(region, domain) for region in REGIONS for domain in DOMAINS}
COVERAGE_STATES = {"REVIEWED_NOTABLE", "REVIEWED_NO_NOTABLE", "NO_SOURCES", "NO_ACCESS", "NOT_RESEARCHED"}
KINDS = {"EDITORIAL", "AUTOMATED_DRAFT", "TECHNICAL_CANDIDATE"}
REQUIRED_SECTIONS = {
    "ekspres": {"top", "poland", "world", "economy", "regions", "science_tech", "calendar"},
    "koneser": {"corrections", "day_map", "chronicle", "analysis", "regions", "economy", "science_health_tech",
                "continuity", "calendar_7", "horizon_30", "forecast_review", "scenarios", "sources"},
}

def coverage_seed():
    return [
        {"region": region, "domain": domain, "status": "NOT_RESEARCHED", "events": []}
        for region in REGIONS for domain in DOMAINS
    ]
