"""axiom-bills CLI.

```bash
axiom-bills scrape --jurisdiction us --limit 50
axiom-bills scrape --jurisdiction us-ny --limit 50
axiom-bills list
```
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from zoneinfo import ZoneInfo

import click

from ._common.base import BillScraper, ScrapeFailed
from ._common.db import (
    DEFAULT_DB,
    _refresh_current_status,
    connect,
    last_successful_scrape,
    read_refresh_state,
    refresh_states,
    write,
    write_refresh_state,
    write_streaming,
)
from ._common.status import match_first
from .jurisdictions.us_al.bill.scrape import AlabamaScraper
from .jurisdictions.us_al.bill.status import PATTERNS as AL_PATTERNS
from .jurisdictions.us_al.bill.kind import classify as classify_us_al
from .jurisdictions.us_al.bill.citations import extract as extract_us_al
from .jurisdictions.us_ak.bill.scrape import AlaskaScraper
from .jurisdictions.us_ak.bill.status import PATTERNS as AK_PATTERNS
from .jurisdictions.us_ak.bill.kind import classify as classify_us_ak
from .jurisdictions.us_ak.bill.citations import extract as extract_us_ak
from .jurisdictions.us_ar.bill.scrape import ArkansasScraper
from .jurisdictions.us_ar.bill.status import PATTERNS as AR_PATTERNS
from .jurisdictions.us_ar.bill.kind import classify as classify_us_ar
from .jurisdictions.us_ar.bill.citations import extract as extract_us_ar
from .jurisdictions.us_az.bill.scrape import ArizonaScraper
from .jurisdictions.us_az.bill.status import PATTERNS as AZ_PATTERNS
from .jurisdictions.us_az.bill.kind import classify as classify_us_az
from .jurisdictions.us_az.bill.citations import extract as extract_us_az
from .jurisdictions.us_ca.bill.scrape import CaliforniaScraper
from .jurisdictions.us_ca.bill.status import PATTERNS as CA_PATTERNS
from .jurisdictions.us_ca.bill.kind import classify as classify_us_ca
from .jurisdictions.us_ca.bill.citations import extract as extract_us_ca
from .jurisdictions.us_ct.bill.scrape import ConnecticutScraper
from .jurisdictions.us_ct.bill.status import PATTERNS as CT_PATTERNS
from .jurisdictions.us_ct.bill.kind import classify as classify_us_ct
from .jurisdictions.us_ct.bill.citations import extract as extract_us_ct
from .jurisdictions.us_dc.bill.scrape import DistrictOfColumbiaScraper
from .jurisdictions.us_dc.bill.status import PATTERNS as DC_PATTERNS
from .jurisdictions.us_dc.bill.kind import classify as classify_us_dc
from .jurisdictions.us_dc.bill.citations import extract as extract_us_dc
from .jurisdictions.us_ga.bill.scrape import GeorgiaScraper
from .jurisdictions.us_ga.bill.status import PATTERNS as GA_PATTERNS
from .jurisdictions.us_ga.bill.kind import classify as classify_us_ga
from .jurisdictions.us_ga.bill.citations import extract as extract_us_ga
from .jurisdictions.us_hi.bill.scrape import HawaiiScraper
from .jurisdictions.us_hi.bill.status import PATTERNS as HI_PATTERNS
from .jurisdictions.us_hi.bill.kind import classify as classify_us_hi
from .jurisdictions.us_hi.bill.citations import extract as extract_us_hi
from .jurisdictions.us_ia.bill.scrape import IowaScraper
from .jurisdictions.us_ia.bill.status import PATTERNS as IA_PATTERNS
from .jurisdictions.us_ia.bill.kind import classify as classify_us_ia
from .jurisdictions.us_ia.bill.citations import extract as extract_us_ia
from .jurisdictions.us_federal.bill.scrape import FederalScraper
from .jurisdictions.us_federal.bill.status import PATTERNS as FEDERAL_PATTERNS
from .jurisdictions.us_federal.bill.kind import classify as classify_us
from .jurisdictions.us_federal.bill.citations import extract as extract_us
from .jurisdictions.us_ny.bill.scrape import NewYorkScraper
from .jurisdictions.us_ny.bill.status import PATTERNS as NY_PATTERNS
from .jurisdictions.us_ny.bill.kind import classify as classify_us_ny
from .jurisdictions.us_ny.bill.citations import extract as extract_us_ny
from .jurisdictions.us_co.bill.scrape import ColoradoScraper
from .jurisdictions.us_co.bill.status import PATTERNS as CO_PATTERNS
from .jurisdictions.us_co.bill.kind import classify as classify_us_co
from .jurisdictions.us_co.bill.citations import extract as extract_us_co
from .jurisdictions.us_de.bill.scrape import DelawareScraper
from .jurisdictions.us_de.bill.status import PATTERNS as DE_PATTERNS
from .jurisdictions.us_de.bill.kind import classify as classify_us_de
from .jurisdictions.us_de.bill.citations import extract as extract_us_de
from .jurisdictions.us_fl.bill.scrape import FloridaScraper
from .jurisdictions.us_fl.bill.status import PATTERNS as FL_PATTERNS
from .jurisdictions.us_fl.bill.kind import classify as classify_us_fl
from .jurisdictions.us_fl.bill.citations import extract as extract_us_fl
from .jurisdictions.us_id.bill.scrape import IdahoScraper
from .jurisdictions.us_id.bill.status import PATTERNS as ID_PATTERNS
from .jurisdictions.us_id.bill.kind import classify as classify_us_id
from .jurisdictions.us_id.bill.citations import extract as extract_us_id
from .jurisdictions.us_il.bill.scrape import IllinoisScraper
from .jurisdictions.us_il.bill.status import PATTERNS as IL_PATTERNS
from .jurisdictions.us_il.bill.kind import classify as classify_us_il
from .jurisdictions.us_il.bill.citations import extract as extract_us_il
from .jurisdictions.us_in.bill.scrape import IndianaScraper
from .jurisdictions.us_in.bill.status import PATTERNS as IN_PATTERNS
from .jurisdictions.us_in.bill.kind import classify as classify_us_in
from .jurisdictions.us_in.bill.citations import extract as extract_us_in
from .jurisdictions.us_md.bill.scrape import MarylandScraper
from .jurisdictions.us_md.bill.status import PATTERNS as MD_PATTERNS
from .jurisdictions.us_md.bill.kind import classify as classify_us_md
from .jurisdictions.us_md.bill.citations import extract as extract_us_md
from .jurisdictions.us_ks.bill.scrape import KansasScraper
from .jurisdictions.us_ks.bill.status import PATTERNS as KS_PATTERNS
from .jurisdictions.us_ks.bill.kind import classify as classify_us_ks
from .jurisdictions.us_ks.bill.citations import extract as extract_us_ks
from .jurisdictions.us_ky.bill.scrape import KentuckyScraper
from .jurisdictions.us_ky.bill.status import PATTERNS as KY_PATTERNS
from .jurisdictions.us_ky.bill.kind import classify as classify_us_ky
from .jurisdictions.us_ky.bill.citations import extract as extract_us_ky
from .jurisdictions.us_la.bill.scrape import LouisianaScraper
from .jurisdictions.us_la.bill.status import PATTERNS as LA_PATTERNS
from .jurisdictions.us_la.bill.kind import classify as classify_us_la
from .jurisdictions.us_la.bill.citations import extract as extract_us_la
from .jurisdictions.us_me.bill.scrape import MaineScraper
from .jurisdictions.us_me.bill.status import PATTERNS as ME_PATTERNS
from .jurisdictions.us_me.bill.kind import classify as classify_us_me
from .jurisdictions.us_me.bill.citations import extract as extract_us_me
from .jurisdictions.us_ma.bill.scrape import MassachusettsScraper
from .jurisdictions.us_ma.bill.status import PATTERNS as MA_PATTERNS
from .jurisdictions.us_ma.bill.kind import classify as classify_us_ma
from .jurisdictions.us_ma.bill.citations import extract as extract_us_ma
from .jurisdictions.us_mi.bill.scrape import MichiganScraper
from .jurisdictions.us_mi.bill.status import PATTERNS as MI_PATTERNS
from .jurisdictions.us_mi.bill.kind import classify as classify_us_mi
from .jurisdictions.us_mi.bill.citations import extract as extract_us_mi
from .jurisdictions.us_mn.bill.scrape import MinnesotaScraper
from .jurisdictions.us_mn.bill.status import PATTERNS as MN_PATTERNS
from .jurisdictions.us_mn.bill.kind import classify as classify_us_mn
from .jurisdictions.us_mn.bill.citations import extract as extract_us_mn
from .jurisdictions.us_mo.bill.scrape import MissouriScraper
from .jurisdictions.us_mo.bill.status import PATTERNS as MO_PATTERNS
from .jurisdictions.us_mo.bill.kind import classify as classify_us_mo
from .jurisdictions.us_mo.bill.citations import extract as extract_us_mo
from .jurisdictions.us_ms.bill.scrape import MississippiScraper
from .jurisdictions.us_ms.bill.status import PATTERNS as MS_PATTERNS
from .jurisdictions.us_ms.bill.kind import classify as classify_us_ms
from .jurisdictions.us_ms.bill.citations import extract as extract_us_ms
from .jurisdictions.us_mt.bill.scrape import MontanaScraper
from .jurisdictions.us_mt.bill.status import PATTERNS as MT_PATTERNS
from .jurisdictions.us_mt.bill.kind import classify as classify_us_mt
from .jurisdictions.us_mt.bill.citations import extract as extract_us_mt
from .jurisdictions.us_nh.bill.scrape import NewHampshireScraper
from .jurisdictions.us_nh.bill.status import PATTERNS as NH_PATTERNS
from .jurisdictions.us_nh.bill.kind import classify as classify_us_nh
from .jurisdictions.us_nh.bill.citations import extract as extract_us_nh
from .jurisdictions.us_nj.bill.scrape import NewJerseyScraper
from .jurisdictions.us_nj.bill.status import PATTERNS as NJ_PATTERNS
from .jurisdictions.us_nj.bill.kind import classify as classify_us_nj
from .jurisdictions.us_nj.bill.citations import extract as extract_us_nj
from .jurisdictions.us_nm.bill.scrape import NewMexicoScraper
from .jurisdictions.us_nm.bill.status import PATTERNS as NM_PATTERNS
from .jurisdictions.us_nm.bill.kind import classify as classify_us_nm
from .jurisdictions.us_nm.bill.citations import extract as extract_us_nm
from .jurisdictions.us_nv.bill.scrape import NevadaScraper
from .jurisdictions.us_nv.bill.status import PATTERNS as NV_PATTERNS
from .jurisdictions.us_nv.bill.kind import classify as classify_us_nv
from .jurisdictions.us_nv.bill.citations import extract as extract_us_nv
from .jurisdictions.us_ok.bill.scrape import OklahomaScraper
from .jurisdictions.us_ok.bill.status import PATTERNS as OK_PATTERNS
from .jurisdictions.us_ok.bill.kind import classify as classify_us_ok
from .jurisdictions.us_ok.bill.citations import extract as extract_us_ok
from .jurisdictions.us_pa.bill.scrape import PennsylvaniaScraper
from .jurisdictions.us_pa.bill.status import PATTERNS as PA_PATTERNS
from .jurisdictions.us_pa.bill.kind import classify as classify_us_pa
from .jurisdictions.us_pa.bill.citations import extract as extract_us_pa
from .jurisdictions.us_nc.bill.scrape import NorthCarolinaScraper
from .jurisdictions.us_nc.bill.status import PATTERNS as NC_PATTERNS
from .jurisdictions.us_nc.bill.kind import classify as classify_us_nc
from .jurisdictions.us_nc.bill.citations import extract as extract_us_nc
from .jurisdictions.us_ne.bill.scrape import NebraskaScraper
from .jurisdictions.us_ne.bill.status import PATTERNS as NE_PATTERNS
from .jurisdictions.us_ne.bill.kind import classify as classify_us_ne
from .jurisdictions.us_ne.bill.citations import extract as extract_us_ne
from .jurisdictions.us_nd.bill.scrape import NorthDakotaScraper
from .jurisdictions.us_nd.bill.status import PATTERNS as ND_PATTERNS
from .jurisdictions.us_nd.bill.kind import classify as classify_us_nd
from .jurisdictions.us_nd.bill.citations import extract as extract_us_nd
from .jurisdictions.us_or.bill.scrape import OregonScraper
from .jurisdictions.us_or.bill.status import PATTERNS as OR_PATTERNS
from .jurisdictions.us_or.bill.kind import classify as classify_us_or
from .jurisdictions.us_or.bill.citations import extract as extract_us_or
from .jurisdictions.us_oh.bill.scrape import OhioScraper
from .jurisdictions.us_oh.bill.status import PATTERNS as OH_PATTERNS
from .jurisdictions.us_oh.bill.kind import classify as classify_us_oh
from .jurisdictions.us_oh.bill.citations import extract as extract_us_oh
from .jurisdictions.us_ri.bill.scrape import RhodeIslandScraper
from .jurisdictions.us_ri.bill.status import PATTERNS as RI_PATTERNS
from .jurisdictions.us_ri.bill.kind import classify as classify_us_ri
from .jurisdictions.us_ri.bill.citations import extract as extract_us_ri
from .jurisdictions.us_sc.bill.scrape import SouthCarolinaScraper
from .jurisdictions.us_sc.bill.status import PATTERNS as SC_PATTERNS
from .jurisdictions.us_sc.bill.kind import classify as classify_us_sc
from .jurisdictions.us_sc.bill.citations import extract as extract_us_sc
from .jurisdictions.us_sd.bill.scrape import SouthDakotaScraper
from .jurisdictions.us_sd.bill.status import PATTERNS as SD_PATTERNS
from .jurisdictions.us_sd.bill.kind import classify as classify_us_sd
from .jurisdictions.us_sd.bill.citations import extract as extract_us_sd
from .jurisdictions.us_tn.bill.scrape import TennesseeScraper
from .jurisdictions.us_tn.bill.status import PATTERNS as TN_PATTERNS
from .jurisdictions.us_tn.bill.kind import classify as classify_us_tn
from .jurisdictions.us_tn.bill.citations import extract as extract_us_tn
from .jurisdictions.us_tx.bill.scrape import TexasScraper
from .jurisdictions.us_tx.bill.status import PATTERNS as TX_PATTERNS
from .jurisdictions.us_tx.bill.kind import classify as classify_us_tx
from .jurisdictions.us_tx.bill.citations import extract as extract_us_tx
from .jurisdictions.us_ut.bill.scrape import UtahScraper
from .jurisdictions.us_ut.bill.status import PATTERNS as UT_PATTERNS
from .jurisdictions.us_ut.bill.kind import classify as classify_us_ut
from .jurisdictions.us_ut.bill.citations import extract as extract_us_ut
from .jurisdictions.us_va.bill.scrape import VirginiaScraper
from .jurisdictions.us_va.bill.status import PATTERNS as VA_PATTERNS
from .jurisdictions.us_va.bill.kind import classify as classify_us_va
from .jurisdictions.us_va.bill.citations import extract as extract_us_va
from .jurisdictions.us_vt.bill.scrape import VermontScraper
from .jurisdictions.us_vt.bill.status import PATTERNS as VT_PATTERNS
from .jurisdictions.us_vt.bill.kind import classify as classify_us_vt
from .jurisdictions.us_vt.bill.citations import extract as extract_us_vt
from .jurisdictions.us_wa.bill.scrape import WashingtonScraper
from .jurisdictions.us_wa.bill.status import PATTERNS as WA_PATTERNS
from .jurisdictions.us_wa.bill.kind import classify as classify_us_wa
from .jurisdictions.us_wa.bill.citations import extract as extract_us_wa
from .jurisdictions.us_wi.bill.scrape import WisconsinScraper
from .jurisdictions.us_wi.bill.status import PATTERNS as WI_PATTERNS
from .jurisdictions.us_wi.bill.kind import classify as classify_us_wi
from .jurisdictions.us_wi.bill.citations import extract as extract_us_wi
from .jurisdictions.us_wv.bill.scrape import WestVirginiaScraper
from .jurisdictions.us_wv.bill.status import PATTERNS as WV_PATTERNS
from .jurisdictions.us_wv.bill.kind import classify as classify_us_wv
from .jurisdictions.us_wv.bill.citations import extract as extract_us_wv
from .jurisdictions.us_wy.bill.scrape import WyomingScraper
from .jurisdictions.us_wy.bill.status import PATTERNS as WY_PATTERNS
from .jurisdictions.us_wy.bill.kind import classify as classify_us_wy
from .jurisdictions.us_wy.bill.citations import extract as extract_us_wy

# Exit codes for a scrape that leaves bills worth syncing and a saved place behind.
EXIT_BILLS_FAILED = 3
EXIT_OUT_OF_TIME = 4
FEDERAL_MISSES_MIGRATION = "20261224120000_federal_misses.sql"

REGISTRY: dict[str, type[BillScraper]] = {
    "us":    FederalScraper,
    "us-al": AlabamaScraper,
    "us-ak": AlaskaScraper,
    "us-ar": ArkansasScraper,
    "us-az": ArizonaScraper,
    "us-ca": CaliforniaScraper,
    "us-ct": ConnecticutScraper,
    "us-dc": DistrictOfColumbiaScraper,
    "us-ga": GeorgiaScraper,
    "us-hi": HawaiiScraper,
    "us-ia": IowaScraper,
    "us-ny": NewYorkScraper,
    "us-co": ColoradoScraper,
    "us-de": DelawareScraper,
    "us-fl": FloridaScraper,
    "us-id": IdahoScraper,
    "us-il": IllinoisScraper,
    "us-in": IndianaScraper,
    "us-md": MarylandScraper,
    "us-ks": KansasScraper,
    "us-ky": KentuckyScraper,
    "us-la": LouisianaScraper,
    "us-me": MaineScraper,
    "us-ma": MassachusettsScraper,
    "us-mi": MichiganScraper,
    "us-mn": MinnesotaScraper,
    "us-mo": MissouriScraper,
    "us-ms": MississippiScraper,
    "us-mt": MontanaScraper,
    "us-nh": NewHampshireScraper,
    "us-nj": NewJerseyScraper,
    "us-nm": NewMexicoScraper,
    "us-nv": NevadaScraper,
    "us-ok": OklahomaScraper,
    "us-pa": PennsylvaniaScraper,
    "us-nc": NorthCarolinaScraper,
    "us-ne": NebraskaScraper,
    "us-nd": NorthDakotaScraper,
    "us-oh": OhioScraper,
    "us-or": OregonScraper,
    "us-ri": RhodeIslandScraper,
    "us-sc": SouthCarolinaScraper,
    "us-sd": SouthDakotaScraper,
    "us-tn": TennesseeScraper,
    "us-tx": TexasScraper,
    "us-ut": UtahScraper,
    "us-va": VirginiaScraper,
    "us-vt": VermontScraper,
    "us-wa": WashingtonScraper,
    "us-wi": WisconsinScraper,
    "us-wv": WestVirginiaScraper,
    "us-wy": WyomingScraper,
}

# Patterns per jurisdiction, used by the `reclassify` command to re-walk
# existing bill_actions in-place when we tune the status vocabulary.
PATTERNS_BY_JURISDICTION = {
    "us":    FEDERAL_PATTERNS,
    "us-al": AL_PATTERNS,
    "us-ak": AK_PATTERNS,
    "us-ar": AR_PATTERNS,
    "us-az": AZ_PATTERNS,
    "us-ca": CA_PATTERNS,
    "us-ct": CT_PATTERNS,
    "us-dc": DC_PATTERNS,
    "us-ga": GA_PATTERNS,
    "us-hi": HI_PATTERNS,
    "us-ia": IA_PATTERNS,
    "us-ny": NY_PATTERNS,
    "us-co": CO_PATTERNS,
    "us-de": DE_PATTERNS,
    "us-fl": FL_PATTERNS,
    "us-id": ID_PATTERNS,
    "us-il": IL_PATTERNS,
    "us-in": IN_PATTERNS,
    "us-md": MD_PATTERNS,
    "us-ks": KS_PATTERNS,
    "us-ky": KY_PATTERNS,
    "us-la": LA_PATTERNS,
    "us-me": ME_PATTERNS,
    "us-ma": MA_PATTERNS,
    "us-mi": MI_PATTERNS,
    "us-mn": MN_PATTERNS,
    "us-mo": MO_PATTERNS,
    "us-ms": MS_PATTERNS,
    "us-mt": MT_PATTERNS,
    "us-nh": NH_PATTERNS,
    "us-nj": NJ_PATTERNS,
    "us-nm": NM_PATTERNS,
    "us-nv": NV_PATTERNS,
    "us-ok": OK_PATTERNS,
    "us-pa": PA_PATTERNS,
    "us-nc": NC_PATTERNS,
    "us-ne": NE_PATTERNS,
    "us-nd": ND_PATTERNS,
    "us-oh": OH_PATTERNS,
    "us-or": OR_PATTERNS,
    "us-ri": RI_PATTERNS,
    "us-sc": SC_PATTERNS,
    "us-sd": SD_PATTERNS,
    "us-tn": TN_PATTERNS,
    "us-tx": TX_PATTERNS,
    "us-ut": UT_PATTERNS,
    "us-va": VA_PATTERNS,
    "us-vt": VT_PATTERNS,
    "us-wa": WA_PATTERNS,
    "us-wi": WI_PATTERNS,
    "us-wv": WV_PATTERNS,
    "us-wy": WY_PATTERNS,
}

# Title-to-kind classifiers, used by `reclassify-kinds`.
KIND_CLASSIFIERS = {
    "us":    classify_us,
    "us-al": classify_us_al,
    "us-ak": classify_us_ak,
    "us-ar": classify_us_ar,
    "us-az": classify_us_az,
    "us-ca": classify_us_ca,
    "us-ct": classify_us_ct,
    "us-dc": classify_us_dc,
    "us-ga": classify_us_ga,
    "us-hi": classify_us_hi,
    "us-ia": classify_us_ia,
    "us-ny": classify_us_ny,
    "us-co": classify_us_co,
    "us-de": classify_us_de,
    "us-fl": classify_us_fl,
    "us-id": classify_us_id,
    "us-il": classify_us_il,
    "us-in": classify_us_in,
    "us-md": classify_us_md,
    "us-ks": classify_us_ks,
    "us-ky": classify_us_ky,
    "us-la": classify_us_la,
    "us-me": classify_us_me,
    "us-ma": classify_us_ma,
    "us-mi": classify_us_mi,
    "us-mn": classify_us_mn,
    "us-mo": classify_us_mo,
    "us-ms": classify_us_ms,
    "us-mt": classify_us_mt,
    "us-nh": classify_us_nh,
    "us-nj": classify_us_nj,
    "us-nm": classify_us_nm,
    "us-nv": classify_us_nv,
    "us-ok": classify_us_ok,
    "us-pa": classify_us_pa,
    "us-nc": classify_us_nc,
    "us-ne": classify_us_ne,
    "us-nd": classify_us_nd,
    "us-oh": classify_us_oh,
    "us-or": classify_us_or,
    "us-ri": classify_us_ri,
    "us-sc": classify_us_sc,
    "us-sd": classify_us_sd,
    "us-tn": classify_us_tn,
    "us-tx": classify_us_tx,
    "us-ut": classify_us_ut,
    "us-va": classify_us_va,
    "us-vt": classify_us_vt,
    "us-wa": classify_us_wa,
    "us-wi": classify_us_wi,
    "us-wv": classify_us_wv,
    "us-wy": classify_us_wy,
}

# Citation extractors, used by `extract-citations`.
CITATION_EXTRACTORS = {
    "us":    extract_us,
    "us-al": extract_us_al,
    "us-ak": extract_us_ak,
    "us-ar": extract_us_ar,
    "us-az": extract_us_az,
    "us-ca": extract_us_ca,
    "us-ct": extract_us_ct,
    "us-dc": extract_us_dc,
    "us-ga": extract_us_ga,
    "us-hi": extract_us_hi,
    "us-ia": extract_us_ia,
    "us-ny": extract_us_ny,
    "us-co": extract_us_co,
    "us-de": extract_us_de,
    "us-fl": extract_us_fl,
    "us-id": extract_us_id,
    "us-il": extract_us_il,
    "us-in": extract_us_in,
    "us-md": extract_us_md,
    "us-ks": extract_us_ks,
    "us-ky": extract_us_ky,
    "us-la": extract_us_la,
    "us-me": extract_us_me,
    "us-ma": extract_us_ma,
    "us-mi": extract_us_mi,
    "us-mn": extract_us_mn,
    "us-mo": extract_us_mo,
    "us-ms": extract_us_ms,
    "us-mt": extract_us_mt,
    "us-nh": extract_us_nh,
    "us-nj": extract_us_nj,
    "us-nm": extract_us_nm,
    "us-nv": extract_us_nv,
    "us-ok": extract_us_ok,
    "us-pa": extract_us_pa,
    "us-nc": extract_us_nc,
    "us-ne": extract_us_ne,
    "us-nd": extract_us_nd,
    "us-oh": extract_us_oh,
    "us-or": extract_us_or,
    "us-ri": extract_us_ri,
    "us-sc": extract_us_sc,
    "us-sd": extract_us_sd,
    "us-tn": extract_us_tn,
    "us-tx": extract_us_tx,
    "us-ut": extract_us_ut,
    "us-va": extract_us_va,
    "us-vt": extract_us_vt,
    "us-wa": extract_us_wa,
    "us-wi": extract_us_wi,
    "us-wv": extract_us_wv,
    "us-wy": extract_us_wy,
}


@click.group()
def main() -> None:
    """Bill scrapers for axiom-bills."""


@main.command(name="list")
def list_jurisdictions() -> None:
    """List registered jurisdictions."""
    for code, cls in REGISTRY.items():
        click.echo(f"{code:<8} {cls.source_name}")


@main.command()
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Jurisdiction code to scrape.",
)
@click.option("--limit", "-n", type=int, default=None,
              help="Stop after N bills (smoke testing).")
@click.option("--congress", type=int, default=None,
              help="Federal-only: target a specific Congress number "
                   "(118 = 2023-2024). Defaults to current.")
@click.option("--bill", multiple=True,
              help="Federal-only: scrape specific bills by id like "
                   "'hr/7024' (repeatable). When set, skips the "
                   "recent-updates listing.")
@click.option("--since", default=None,
              help="Federal-only: set the ISO refresh cursor. Read timed updates from two hours "
                   "before it. A plain date or midnight means the whole Washington day. "
                   "Read all such days that overlap the window, including the cursor's day.")
@click.option("--dry-run", is_flag=True,
              help="Scrape but do not write to Postgres.")
@click.option("--time-budget-minutes", type=click.FloatRange(min=0, min_open=True), default=None,
              help="New York only: stop fetching bills after this long and save the "
                   f"rest for the next run. Exits {EXIT_OUT_OF_TIME} for a budget-only "
                   "stop after fetching a bill.")
def scrape(jurisdiction: str, limit: int | None, congress: int | None,
           bill: tuple[str, ...], since: str | None, dry_run: bool,
           time_budget_minutes: float | None) -> None:
    """Run a scraper end-to-end.

    A scraper that keeps refresh state can exit with two more codes, and leaves
    a checkpoint in both cases. Exit 4 means the budget alone stopped the
    scrape after fetching a bill. Exit 3 means a bill or a later plan failed,
    or the budget ran out after planning but before fetching any bill.

    A federal scrape without --bill or --limit saves the bills it can't read in
    Supabase, goes on and exits 0; sync-supabase then exits 3. It also retries the
    saved ones, and reads on from the last such run if --since is later.
    With no stored bills or refresh date, a whole-list --since sets the
    starting date. Otherwise the first run protects the list back to 1970.
    """
    cls = REGISTRY[jurisdiction]
    if time_budget_minutes is not None and not cls.supports_refresh_state:
        raise click.UsageError(f"{jurisdiction} doesn't support --time-budget-minutes.")
    kwargs: dict = {"limit": limit}
    if time_budget_minutes is not None:
        kwargs["time_budget"] = time_budget_minutes * 60
    if congress is not None and jurisdiction == "us":
        kwargs["congress"] = congress
    if bill and jurisdiction == "us":
        kwargs["bill_ids"] = list(bill)
    if since and jurisdiction == "us":
        kwargs["since"] = _parse_since_cursor(since)
        click.echo(f"Refresh since {kwargs['since'].isoformat()}.")
    scraper = cls(**kwargs)
    if jurisdiction == "us" and not since and not bill:
        # Routine refresh: cap the pagination using the last successful
        # scrape of this Congress as a since-cursor. A targeted --bill run
        # skips this so backfills aren't accidentally clipped.
        scraper.since = last_successful_scrape(jurisdiction, scraper.session().name, DEFAULT_DB)
        if scraper.since is not None:
            click.echo(f"Refresh since {scraper.since.isoformat()} (set --bill to bypass).")
    # A --limit run is a smoke test: it starts from nothing and saves nothing.
    keeps_state = cls.supports_refresh_state and limit is None
    if keeps_state and not dry_run:
        _scrape_new_york(scraper)
        return
    if keeps_state:
        scraper.refresh_state = read_refresh_state(
            jurisdiction, scraper.session().name, DEFAULT_DB
        )

    if dry_run:
        try:
            bills = list(scraper.bills_iter()) if hasattr(scraper, "bills_iter") \
                    else scraper.scrape().bills
        except ScrapeFailed as failure:
            raise click.ClickException(str(failure)) from None
        finally:
            scraper.close()
        click.echo(f"Dry run: {len(bills)} bills (not writing).")
        return

    began = None
    try:
        if jurisdiction == "us":
            began = _take_up_federal_misses(scraper)
        # Federal and New York scrapers stream bills one at a time and we
        # commit per bill so a network blip can't lose 6500-bill of work.
        # Other jurisdictions still use the bulk path.
        if hasattr(scraper, "bills_iter") and hasattr(scraper, "session"):
            counts = write_streaming(
                jurisdiction, scraper.session(), scraper.bills_iter(), db_path=DEFAULT_DB
            )
        else:
            result = scraper.scrape()
            counts = write(result)
    except ScrapeFailed as failure:
        click.echo(f"Scrape failed: {failure}", err=True)
        raise SystemExit(1) from None
    finally:
        scraper.close()

    if began:
        # Without a bill: this run read the whole list and saved what it missed.
        fetched = [*scraper.fetched, *([""] if scraper.save_misses else [])]
        _federal_fetches((scraper.session().name, bill_id, began) for bill_id in fetched)
    _echo_scrape_counts(counts)


def _retry_names(name: str) -> tuple[str, ...]:
    """Only retry keys may also use the old blanket 'th' suffix."""
    from .jurisdictions.us_federal.bill.scrape import _ordinal

    match = re.fullmatch(r"([1-9][0-9]*)(?:st|nd|rd|th) Congress", name)
    if match:
        number = int(match[1])
        current, legacy = f"{_ordinal(number)} Congress", f"{number}th Congress"
        if current != legacy and name in (current, legacy):
            return current, legacy
    return (name,)


def _take_up_federal_misses(scraper: FederalScraper) -> str | None:
    """Give the scraper the bills to retry, the date to read on from and a place for
    its own misses. Returns the time in Supabase, or None if it can't hold misses."""
    from ._common import supabase_sync as remote
    from .jurisdictions.us_federal.bill.scrape import _current_congress, _ordinal
    if not remote.SUPABASE_KEY:
        return None
    name = scraper.session().name
    whole_list = scraper.limit is None and not scraper.bill_ids
    for last_try in (False, True):
        try:
            with remote._client() as client:
                names = _retry_names(name)
                misses = remote._select_all(client, "federal_misses", {
                    "select": "bill_id",
                    "session_name": f"in.({','.join(names)})" if len(names) > 1 else f"eq.{name}",
                    "order": "failed_at.asc,bill_id.asc"})
                dates = {row["session_name"]: row["feed_cursor"] for row in remote._select_all(
                    client, "refresh_state", {
                        "select": "session_name,feed_cursor", "jurisdiction": "eq.us"})}
                clock = remote._select_all(client, "rpc/federal_clock", {"select": "began_at"})
                if undated := {name, f"{_ordinal(_current_congress())} Congress"} - dates.keys():
                    # Until a date is stored, a refresh starts at its Congress's newest
                    # last_scraped_at. Every sync moves that, whatever its run left unread.
                    # So a run of any kind stores it first, for its own and the current one.
                    # Without bills, use a whole-list run's supplied date, otherwise 1970.
                    own = [scraper.since] if whole_list and scraper.since else []
                    for session in undated:
                        newest = remote.newest_federal_scrape(session)
                        starts = [_parse_since_cursor(newest)] if newest else []
                        starts += own if session == name else []
                        dates[session] = min(starts, default=datetime(1970, 1, 1)).replace(
                            tzinfo=ZoneInfo("America/New_York")).isoformat()
                    _store_federal_dates(client, {s: dates[s] for s in undated})
            break
        except Exception as error:
            if remote._names_a_missing_table(str(error)):
                click.echo("Can't keep unreadable bills for a retry: apply supabase/migrations/"
                           f"{FEDERAL_MISSES_MIGRATION}, and refresh_state's before it.", err=True)
                if not whole_list and not remote.newest_federal_scrape(name):
                    raise click.ClickException(
                        f"Can't save the starting date for {name} before its first partial refresh. "
                        "Run without --limit or --bill, or apply the migrations first."
                    ) from None
                return None
            if last_try:
                click.echo(f"Couldn't read the bills to retry: {error}", err=True)
                raise SystemExit(1) from None

    def save(bill_ids: list[str]) -> None:
        rows = [{"session_name": name, "bill_id": bill_id} for bill_id in bill_ids]
        with remote._client() as client:
            remote._upsert(client, "federal_misses", rows, on_conflict="session_name,bill_id")

    if whole_list:
        scraper.pending, scraper.save_misses = [row["bill_id"] for row in misses], save
        if scraper.since:
            stored = _parse_since_cursor(dates[name])
            if stored < scraper.since:
                scraper.since = stored
                click.echo(f"Refresh since {stored.isoformat()} instead, the stored date.")
    return clock[0]["began_at"]


def _store_federal_dates(client, dates: dict[str, str]) -> None:
    """Store the date to read each session on from."""
    from ._common import supabase_sync as remote
    remote._upsert(client, "refresh_state", [
        # Postgres reads "now" as its own time.
        {"jurisdiction": "us", "session_name": name, "feed_cursor": date, "updated_at": "now"}
        for name, date in dates.items()
    ], on_conflict="jurisdiction,session_name")


def _federal_fetches(rows: Iterable[tuple] = ()) -> list[sqlite3.Row]:
    """Add to the federal bills fetched since the last sync, and return them all."""
    with connect(DEFAULT_DB) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS federal_fetches (session_name, bill_id, "
                     "began_at, PRIMARY KEY (session_name, bill_id))")
        conn.executemany("INSERT OR REPLACE INTO federal_fetches VALUES (?, ?, ?)", rows)
        return conn.execute("SELECT * FROM federal_fetches").fetchall()


def _settle_federal_misses() -> list[str]:
    """Once the fetched bills are synced, take them off the list of misses and store
    the date to read on from. Returns the bills still on the list."""
    from ._common import supabase_sync as remote
    began = {}
    for row in _federal_fetches():
        # Whole-list markers advance only the original session's date.
        names = _retry_names(row["session_name"]) if row["bill_id"] else (row["session_name"],)
        for name in names:
            key = (name, row["bill_id"])
            began[key] = max(began.get(key, ""), row["began_at"])
    query = {"select": "session_name,bill_id", "order": "session_name.asc,failed_at.asc,bill_id.asc"}
    with remote._client() as client:
        try:
            misses = remote._select_all(client, "federal_misses", query)
        except RuntimeError as error:
            # A full scrape can still run before the retry migration.
            if not began and remote._names_a_missing_table(str(error)):
                return []
            raise
        if not began:
            return [f"{row['bill_id']} ({row['session_name']})" for row in misses]
        for row in misses:
            if (key := (row["session_name"], row["bill_id"])) in began:
                remote._send_with_retry(lambda key=key: client.delete("/federal_misses", params={
                    "session_name": f"eq.{key[0]}", "bill_id": f"eq.{key[1]}",
                    # Compared as it deletes: another run may have failed since.
                    "failed_at": f"lt.{began[key]}",
                }), what="delete federal_misses").raise_for_status()
        waiting = remote._select_all(client, "federal_misses", query)
        _store_federal_dates(client, {
            name: date for (name, bill_id), date in began.items() if not bill_id})
    with connect(DEFAULT_DB) as conn:
        conn.execute("DELETE FROM federal_fetches")
    return [f"{row['bill_id']} ({row['session_name']})" for row in waiting]


def _scrape_new_york(scraper: NewYorkScraper) -> None:
    current_year = scraper.session_year
    counts: Counter[str] = Counter()
    status = 0
    try:
        states = refresh_states(scraper.jurisdiction, DEFAULT_DB)
        earlier_years = []
        for name, state in states.items():
            match = re.fullmatch(r"([0-9]{4})-([0-9]{4}) Regular Session", name)
            if state.pending and match:
                year, end = map(int, match.groups())
                if year % 2 == 1 and year < current_year and end == year + 1:
                    earlier_years.append(year)

        # One client and one deadline cover the entire dispatch, even at rollover.
        for index, year in enumerate([*sorted(earlier_years), current_year]):
            scraper.session_year = year
            session = scraper.session()
            scraper.refresh_state = states.get(session.name)
            bills = scraper.bills_iter(previous_bills=counts["bills_seen"] if index else None)
            failure = None
            try:
                counts.update(write_streaming(
                    scraper.jurisdiction, session, bills, db_path=DEFAULT_DB,
                ))
            except ScrapeFailed as error:
                failure = error

            state = scraper.next_refresh_state()
            if state is None:
                # A failed plan leaves this session's checkpoint untouched.
                # Earlier completed plans can still be synced and saved.
                if index == 0 or not scraper.out_of_time:
                    click.echo(f"Scrape failed: {failure}", err=True)
                    if index == 0:
                        raise SystemExit(1)
                    status = EXIT_BILLS_FAILED
                else:
                    click.echo(f"The time budget ran out while planning {session.name}.", err=True)
                    status = status or (EXIT_OUT_OF_TIME if counts["bills_seen"] else EXIT_BILLS_FAILED)
                break

            write_refresh_state(scraper.jurisdiction, session.name, state, DEFAULT_DB)
            if failure is not None:
                click.echo(f"Scrape failed: {failure}", err=True)
                status = EXIT_BILLS_FAILED
                if scraper.retry_after_too_long:
                    break
            if scraper.out_of_time:
                click.echo(f"The time budget ran out. Bills still pending: {len(state.pending)}.", err=True)
                status = status or EXIT_OUT_OF_TIME
                break
    finally:
        scraper.close()

    if status != EXIT_BILLS_FAILED:
        _echo_scrape_counts(counts)
    if status:
        raise SystemExit(status)


def _echo_scrape_counts(counts: dict[str, int]) -> None:
    click.echo(
        f"Wrote: bills_seen={counts['bills_seen']} "
        f"bills_new={counts['bills_new']} actions_new={counts['actions_new']}"
    )


def _parse_since_cursor(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
    return dt


@main.command()
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Re-walk existing actions for this jurisdiction.",
)
def reclassify(jurisdiction: str) -> None:
    """Re-run the status patterns against actions already in the DB.

    Use this after tuning patterns in jurisdictions/<code>/bill/status.py
    so existing rows pick up the new classifications without a full
    re-scrape. Updates bill_actions.normalized_status in place, then
    rolls up bills.current_status.
    """
    patterns = PATTERNS_BY_JURISDICTION[jurisdiction]
    reclassified = 0
    with connect(DEFAULT_DB) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.bill_id, a.action_text, a.normalized_status
            FROM bill_actions a
            JOIN bills b ON b.id = a.bill_id
            WHERE b.jurisdiction = ?
            """,
            (jurisdiction,),
        ).fetchall()

        affected_bill_ids: set[str] = set()
        for row in rows:
            status = match_first(row["action_text"], patterns)
            new_value = status.value if status else None
            if new_value != row["normalized_status"]:
                conn.execute(
                    "UPDATE bill_actions SET normalized_status = ? WHERE id = ?",
                    (new_value, row["id"]),
                )
                reclassified += 1
                affected_bill_ids.add(row["bill_id"])

        # Roll up current_status for every affected bill.
        for bill_id in affected_bill_ids:
            _refresh_current_status(conn, bill_id)
        bills_touched = len(affected_bill_ids)

    click.echo(
        f"Reclassified {reclassified} actions across {bills_touched} bills "
        f"in {jurisdiction}."
    )


@main.command(name="fetch-texts")
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Download bill text for bills in this jurisdiction.",
)
@click.option("--limit", "-n", type=int, default=None,
              help="Stop after N bills fetched.")
def fetch_texts(jurisdiction: str, limit: int | None) -> None:
    """Download bill text from bill_versions URLs into bill_texts.

    Prefers HTML > XML > TXT > PDF formats (PDF text is extracted via
    pypdf; scanned/encrypted PDFs are skipped). Re-running is
    idempotent — already-stored rows are only rewritten when the SHA
    changes.
    """
    from ._common.text_fetcher import fetch_for_jurisdiction
    counts = fetch_for_jurisdiction(jurisdiction, limit=limit)
    click.echo(
        f"Bills seen: {counts['bills_seen']}  "
        f"versions: {counts['versions_seen']}  "
        f"fetched: {counts['fetched']}  "
        f"skipped: {counts['skipped']}  "
        f"unreadable format: {counts['unreadable_format']}"
    )


@main.command(name="precompute-diffs")
@click.option("--jurisdiction", "-j", default=None,
              help="Limit to one jurisdiction code (e.g. 'us').")
def precompute_diffs(jurisdiction: str | None) -> None:
    """Compute the diff JSON payload for every bill and store on the
    bill row. The frontend reads this directly — no API at runtime."""
    from ._common.diff_precompute import precompute_all
    counts = precompute_all(jurisdiction=jurisdiction)
    click.echo(
        f"  bills processed: {counts['bills']}\n"
        f"  with sections:   {counts['with_sections']}\n"
        f"  with applied ops:{counts['with_ops']}"
    )


@main.command(name="propose-llm-variants")
@click.option("--jurisdiction", "-j", default=None)
@click.option("--limit", "-n", type=int, default=None,
              help="Stop after N successful proposals.")
@click.option("--dry-run", is_flag=True,
              help="Call the LLM but don't write proposals to the DB.")
@click.option("--retry-rejected", is_flag=True,
              help="Also re-attempt variants a previous run's validator "
                   "rejected (skipped by default to avoid re-spending "
                   "tokens on the same inputs).")
def propose_llm_variants(jurisdiction: str | None, limit: int | None,
                         dry_run: bool, retry_rejected: bool) -> None:
    """LLM-assisted Tier 3: draft patched YAML for structural variants.

    Walks every variant where tier is 'list' or 'structural' and
    patched_yaml is null, calls Claude with the baseline YAML + bill's
    amendment text, validates the response, and stores it as the
    proposed re-encoding. Requires ANTHROPIC_API_KEY in env.
    """
    from ._common.variants_llm import propose_all
    counts = propose_all(jurisdiction=jurisdiction, limit=limit,
                         dry_run=dry_run, retry_rejected=retry_rejected)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<12} {v}")


@main.command(name="reconcile")
@click.option("--jurisdiction", "-j", default=None)
@click.option("--bill", "bill_id", default=None,
              help="Limit to one bill id.")
@click.option("--limit", "-n", type=int, default=None,
              help="Stop after N sections analyzed.")
@click.option("--dry-run", is_flag=True,
              help="List sections that WOULD be analyzed without "
                   "calling the API.")
def reconcile(jurisdiction: str | None, bill_id: str | None,
              limit: int | None, dry_run: bool) -> None:
    """Agentic bill↔encoding reconciliation verdicts.

    For every bill section that touches an encoded RuleSpec file (an
    encoding match plus at least one applied/unapplied op), asks Claude
    for two enum-constrained verdicts — billVsLaw (is the change
    substantive?) and modelVsLaw (would the current encoding be wrong
    post-enactment?) — and stores them in bill_reconciliations.
    Idempotent: sections whose input fingerprint is unchanged are
    skipped. Requires ANTHROPIC_API_KEY in env (or
    ~/.axiom-bills/keys.env locally) unless --dry-run.
    """
    from ._common.reconcile_llm import reconcile_all
    counts = reconcile_all(jurisdiction=jurisdiction, bill_id=bill_id,
                           limit=limit, dry_run=dry_run)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<14} {v}")


@main.command(name="trigger-encodes")
@click.option("--jurisdiction", "-j", default=None)
@click.option("--run", "run_queue", is_flag=True,
              help="LOCAL ONLY: after the enqueue scan, shell out to "
                   "`axiom-encode encode` for each pending queue row "
                   "(validate-only; never --apply). Needs "
                   "AXIOM_CORPUS_PATH, AXIOM_POLICY_REPO_PATH and "
                   "AXIOM_RULES_ENGINE_PATH in env.")
@click.option("--limit", "-n", type=int, default=None,
              help="With --run: stop after N encoder invocations.")
@click.option("--dry-run", is_flag=True,
              help="Print what the scan WOULD enqueue without writing.")
def trigger_encodes(jurisdiction: str | None, run_queue: bool,
                    limit: int | None, dry_run: bool) -> None:
    """Materialize the re-encode queue from the staleness signals.

    Scans bills flagged needs_new_encoding (backlog citations from their
    diffs), rule_variants superseded by a fingerprint change, and
    enacted/signed bills that amend encoded files, and enqueues one
    encode_queue row per (bill, citation, reason). Enqueue-once: an
    existing row — including a dismissed one — is never re-enqueued.
    CI runs the scan only; --run is the local runner.
    """
    from ._common.encode_queue import enqueue_scan, run_pending
    if run_queue and dry_run:
        raise click.UsageError("--run and --dry-run are mutually exclusive.")
    counts = enqueue_scan(jurisdiction=jurisdiction, dry_run=dry_run)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<20} {v}")
    if run_queue:
        click.echo("Running pending queue rows (validate-only, no --apply):")
        run_counts = run_pending(jurisdiction=jurisdiction, limit=limit)
        for k, v in sorted(run_counts.items()):
            click.echo(f"  {k:<20} {v}")


@main.command(name="hydrate-refresh-state")
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Jurisdiction whose saved state to copy down.",
)
def hydrate_refresh_state(jurisdiction: str) -> None:
    """Copy a jurisdiction's refresh state from Supabase into local SQLite.

    Run before `scrape` when working from a fresh database (CI does this every
    run), so the scrape picks up where the last one stopped instead of starting
    a full load. Requires SUPABASE_URL and SUPABASE_SERVICE_KEY.
    """
    from ._common.supabase_sync import hydrate_refresh_state as hydrate
    counts = hydrate(DEFAULT_DB, jurisdiction)
    click.echo(f"  sessions {counts['sessions']}")


@main.command(name="push-refresh-state")
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Jurisdiction whose state to save.",
)
def push_refresh_state(jurisdiction: str) -> None:
    """Save a jurisdiction's refresh state from local SQLite to Supabase.

    Run after `sync-supabase` succeeds: the saved state tells the next run that
    every bill it doesn't list has reached Supabase. Requires SUPABASE_URL and
    SUPABASE_SERVICE_KEY.
    """
    from ._common.supabase_sync import push_refresh_state as push
    counts = push(DEFAULT_DB, jurisdiction)
    click.echo(f"  sessions {counts['sessions']}")


@main.command(name="hydrate-reconciliations")
def hydrate_reconciliations() -> None:
    """Copy still-valid reconciliation verdicts from Supabase into
    local SQLite.

    Run after `index-encodings`, `precompute-diffs`, `hydrate-diffs`,
    `precompute-variants`, `hydrate-variants` and `propose-llm-variants`,
    in that order, and before `reconcile`, when working from a fresh
    database (CI does this every run): any remote verdict whose
    fingerprint still matches the locally recomputed one is copied down,
    so `reconcile` skips those sections instead of re-spending tokens.
    The fingerprint covers the section, the encoded rules and the bill's
    variant, so a step that runs later makes stored verdicts miss.
    Requires SUPABASE_URL and SUPABASE_SERVICE_KEY.
    """
    from ._common.supabase_sync import hydrate_reconciliations as hydrate
    from ._common.db import DEFAULT_DB
    counts = hydrate(DEFAULT_DB)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<14} {v}")


@main.command(name="hydrate-diffs")
def hydrate_diffs() -> None:
    """Keep stored diff sections the live corpus no longer answers for.

    Run after `precompute-diffs` and before `precompute-variants` when
    working from a fresh database (CI does this every run): a section
    whose corpus lookup missed, but which an earlier run had matched to
    real text for the same amendment instruction, gets the stored section
    back, marked `corpus_stale`. Without this the following sync would
    overwrite that text with "no corpus text". Requires SUPABASE_URL and
    SUPABASE_SERVICE_KEY.
    """
    from ._common.supabase_sync import hydrate_stored_sections
    from ._common.db import DEFAULT_DB
    counts = hydrate_stored_sections(DEFAULT_DB)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<18} {v}")


@main.command(name="hydrate-variants")
def hydrate_variants() -> None:
    """Copy still-valid LLM proposals from Supabase into local SQLite.

    Run after `precompute-variants` and before `propose-llm-variants`
    when working from a fresh database (CI does this every run): any
    remote proposal whose source fingerprint still matches the local
    variant is reused instead of re-calling the LLM, and the following
    sync won't overwrite it with NULL. A remote proposal whose inputs
    changed is stamped superseded; one whose fingerprint differs only
    because the fingerprint's definition changed is left for redrafting
    without the stamp. Requires SUPABASE_URL and SUPABASE_SERVICE_KEY.
    """
    from ._common.supabase_sync import hydrate_llm_proposals
    from ._common.db import DEFAULT_DB
    counts = hydrate_llm_proposals(DEFAULT_DB)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<14} {v}")


@main.command(name="verify-variants")
@click.option("--rulespec-root", default=None,
              help="Rulespec checkout the file_paths are relative to "
                   "(default: RULESPEC_US_ROOT or ~/rulespec-us/us).")
@click.option("--encode-bin", default=None,
              help="axiom-encode CLI (default: AXIOM_ENCODE_BIN or PATH).")
def verify_variants(rulespec_root: str | None, encode_bin: str | None) -> None:
    """Execute rulespec companion tests against every patched variant.

    Swaps each patched YAML into a scratch copy of the rulespec
    checkout and runs its .test.yaml via `axiom-encode test` — the
    executable proof that a draft preserves back-dated computation.
    Outcome is stamped into the variant note as 'engine-test: ...'.
    Requires the axiom-encode toolchain.
    """
    from ._common.variant_verify import verify_all
    counts = verify_all(rulespec_root=rulespec_root, encode_bin=encode_bin)
    for k, v in sorted(counts.items()):
        click.echo(f"  {k:<10} {v}")


@main.command(name="export-variants")
@click.option("--out", "-o", required=True,
              type=click.Path(file_okay=False),
              help="Directory to write patched YAML files into.")
@click.option("--jurisdiction", "-j", default=None,
              help="Limit to one jurisdiction code (e.g. 'us').")
@click.option("--status", "statuses", multiple=True,
              help="Only bills in these normalized statuses "
                   "(e.g. --status enacted --status signed). Default: all.")
def export_variants(out: str, jurisdiction: str | None,
                    statuses: tuple[str, ...]) -> None:
    """Export patched rule YAML for downstream consumption.

    Writes <out>/<repo>/<bill_number>/<file_path> for every variant with
    a patched_yaml, plus a manifest.json describing each file's
    provenance (bill, status, tier, proposer, fingerprint). This is the
    hand-off surface toward rulespec-* PRs and other consumers.
    """
    import json as _json
    from pathlib import Path
    out_dir = Path(out)
    where = ["v.patched_yaml IS NOT NULL"]
    params: list = []
    if jurisdiction:
        where.append("b.jurisdiction = ?")
        params.append(jurisdiction)
    if statuses:
        where.append(
            f"b.current_status IN ({','.join('?' * len(statuses))})")
        params.extend(statuses)
    manifest = []
    with connect(DEFAULT_DB) as conn:
        rows = conn.execute(
            f"""
            SELECT v.file_path, v.tier, v.patched_rule_names, v.patched_yaml,
                   v.effective_from, v.proposed_by, v.proposed_model,
                   v.source_ops_fingerprint, v.computed_at,
                   b.jurisdiction, b.number, b.current_status,
                   e.repo, e.citation
              FROM rule_variants v
              JOIN bills b ON b.id = v.bill_id
              LEFT JOIN axiom_encodings e ON e.id = v.encoding_id
             WHERE {' AND '.join(where)}
             ORDER BY b.jurisdiction, b.number, v.file_path
            """,
            params,
        ).fetchall()
        for r in rows:
            repo = r["repo"] or "unknown-repo"
            bill_slug = r["number"].replace(" ", "").replace("/", "-")
            dest = out_dir / repo / bill_slug / r["file_path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(r["patched_yaml"])
            manifest.append({
                "path": str(dest.relative_to(out_dir)),
                "repo": repo,
                "file_path": r["file_path"],
                "citation": r["citation"],
                "jurisdiction": r["jurisdiction"],
                "bill_number": r["number"],
                "bill_status": r["current_status"],
                "tier": r["tier"],
                "patched_rule_names": _json.loads(r["patched_rule_names"] or "[]"),
                "effective_from": r["effective_from"],
                "proposed_by": r["proposed_by"],
                "proposed_model": r["proposed_model"],
                "source_ops_fingerprint": r["source_ops_fingerprint"],
                "computed_at": r["computed_at"],
            })
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "manifest.json").write_text(_json.dumps(manifest, indent=2))
    click.echo(f"Exported {len(manifest)} patched files to {out_dir}")


@main.command(name="precompute-variants")
@click.option("--jurisdiction", "-j", default=None)
def precompute_variants(jurisdiction: str | None) -> None:
    """Compute rule_variants for every bill whose ops touch an encoding."""
    from ._common.variants import compute_all
    totals = compute_all(jurisdiction=jurisdiction)
    for k, v in sorted(totals.items()):
        click.echo(f"  {k:<14} {v}")


@main.command(name="sync-supabase")
def sync_supabase() -> None:
    """Push local SQLite → Supabase Postgres (bills schema).

    Requires SUPABASE_URL and SUPABASE_SERVICE_KEY env vars. The service-
    role key is the *only* credential allowed to write into the bills
    schema; the frontend uses the anon key for reads.

    Exits 3 after syncing a federal scrape if federal bills wait for a retry.
    """
    from ._common.supabase_sync import sync
    from ._common.db import DEFAULT_DB
    counts = sync(DEFAULT_DB)
    for table, n in counts.items():
        click.echo(f"  {table:<22} {n}")
    if not counts.get("sessions"):
        return
    # Even an empty federal scrape writes its session. State-only jobs
    # must not fail on another workflow's federal retries.
    with connect(DEFAULT_DB) as conn:
        if not conn.execute("SELECT 1 FROM sessions WHERE jurisdiction='us' LIMIT 1").fetchone():
            return
    waiting = _settle_federal_misses()
    if waiting:
        click.echo(f"Synced, but {len(waiting)} federal bills couldn't be read and wait "
                   f"for a retry: {', '.join(waiting)}", err=True)
        raise SystemExit(EXIT_BILLS_FAILED)


@main.command(name="fetch-corpus")
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Fetch corpus provisions for bills in this jurisdiction.",
)
def fetch_corpus(jurisdiction: str) -> None:
    """Pull axiom-corpus text for every citation extracted from bills.

    Idempotent and incremental: skips citations whose corpus provision is
    already cached locally. Use --force inside the Python module to bust
    the cache when corpus releases a new version.
    """
    from ._common.corpus_client import fetch
    bills = []
    with connect(DEFAULT_DB) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT c.citation
              FROM bill_citations c
              JOIN bills b ON b.id = c.bill_id
             WHERE b.jurisdiction = ?
            """,
            (jurisdiction,),
        ).fetchall()
        bills = [row["citation"] for row in rows]
    found = 0
    missing = 0
    for citation in bills:
        prov = fetch(citation)
        if prov is not None:
            found += 1
        else:
            missing += 1
    click.echo(
        f"Citations: {len(bills)}  cached/fetched: {found}  not-in-corpus: {missing}"
    )


@main.command(name="extract-citations")
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Extract citations from existing bills in this jurisdiction.",
)
def extract_citations(jurisdiction: str) -> None:
    """Run the citation extractor over existing bills + bill_texts.

    Idempotent: replaces all citations for each bill before writing the
    new pass. Re-run after tuning the per-jurisdiction patterns or after
    `fetch-texts` brings in more full-text material.
    """
    from ._common.citation_writer import extract_for_jurisdiction
    counts = extract_for_jurisdiction(
        jurisdiction, CITATION_EXTRACTORS[jurisdiction]
    )
    click.echo(
        f"Bills: {counts['bills']}  "
        f"title-hits: {counts['title_hits']}  "
        f"summary-hits: {counts['summary_hits']}  "
        f"text-hits: {counts['text_hits']}  "
        f"rows: {counts['rows_written']}"
    )


@main.command(name="index-encodings")
@click.option("--repo", required=True, type=click.Path(exists=True, file_okay=False),
              help="Path to a local rulespec-* clone (e.g. ~/rulespec-us).")
@click.option("--jurisdiction", "-j", default="us", show_default=True,
              help="Jurisdiction these encodings belong to.")
@click.option("--repo-name", default=None,
              help="Repo identifier stored in axiom_encodings.repo. "
                   "Defaults to the directory name of --repo.")
def index_encodings(repo: str, jurisdiction: str, repo_name: str | None) -> None:
    """Walk a rulespec-* repo and index its YAML inventory."""
    from pathlib import Path
    from ._common.encodings import index_repo
    repo_path = Path(repo).resolve()
    name = repo_name or repo_path.name
    counts = index_repo(repo_path, jurisdiction=jurisdiction, repo_name=name)
    click.echo(
        f"Indexed {name}: scanned={counts['scanned']} "
        f"indexed={counts['indexed']} skipped={counts['skipped']}"
    )
    if counts.get("nonconforming_sources"):
        # Loud, not fatal: these rule sources don't normalize to any
        # recognized citation form, so scope checks and the UI slicer
        # can't reason about them. New drift shows up here first.
        click.echo(
            f"WARNING: {counts['nonconforming_sources']} rule source(s) "
            "don't match any recognized citation format after "
            "normalization — file format drift in the rulespec repo?",
            err=True,
        )
    if counts["scanned"] and not counts["indexed"]:
        # Every YAML skipped means the path convention didn't match —
        # e.g. the repo reorganized (statutes/ moved under us/). Fail
        # loudly: downstream steps would otherwise recompute every diff
        # with zero encodings and sync the degradation to prod.
        raise click.ClickException(
            f"scanned {counts['scanned']} YAML files but indexed none — "
            "wrong --repo root for this repo's layout?"
        )


@main.command(name="precompute-graph")
@click.option("--repo", required=True, type=click.Path(exists=True, file_okay=False),
              help="Path to a local rulespec-* clone (e.g. ~/rulespec-us).")
@click.option("--repo-name", default=None,
              help="Repo identifier stored in encoding_graphs.repo. "
                   "Defaults to the directory name of --repo.")
def precompute_graph(repo: str, repo_name: str | None) -> None:
    """Build the RuleSpec dependency-graph snapshot for a rulespec-* repo.

    Derives one node per module YAML and edges from imports / import
    atoms / formula references, then upserts the JSON payload into
    encoding_graphs (one row per repo). Run after index-encodings so
    the graph reflects the same checkout.
    """
    from pathlib import Path
    from ._common.rulespec_graph import build_graph, write_graph
    repo_path = Path(repo).resolve()
    name = repo_name or repo_path.name
    graph = build_graph(repo_path, name)
    counts = graph["meta"]["counts"]
    if counts["sections"] == 0:
        # Same failure mode index-encodings guards against: a wrong
        # --repo root for the repo's layout would otherwise overwrite a
        # good snapshot with an empty graph.
        raise click.ClickException(
            "built an empty graph (0 sections) — "
            "wrong --repo root for this repo's layout?"
        )
    write_graph(name, graph)
    click.echo(
        f"Graph {name}: sections={counts['sections']} "
        f"rules={counts['rules']} edges={counts['edges']} "
        f"deferred={counts['deferredOutputs']}"
    )


@main.command(name="reclassify-kinds")
@click.option(
    "--jurisdiction", "-j", required=True,
    type=click.Choice(list(REGISTRY)),
    help="Re-classify bill kinds for this jurisdiction.",
)
def reclassify_kinds(jurisdiction: str) -> None:
    """Re-run the kind classifier against existing bills.

    Use after tuning jurisdictions/<code>/bill/kind.py. Updates
    bills.kind in place; no re-scrape required.
    """
    classify = KIND_CLASSIFIERS[jurisdiction]
    changed = 0
    with connect(DEFAULT_DB) as conn:
        rows = conn.execute(
            "SELECT id, title, kind FROM bills WHERE jurisdiction = ?",
            (jurisdiction,),
        ).fetchall()
        for row in rows:
            new_kind = classify(row["title"]).value
            if new_kind != row["kind"]:
                conn.execute(
                    "UPDATE bills SET kind = ? WHERE id = ?",
                    (new_kind, row["id"]),
                )
                changed += 1
    click.echo(f"Reclassified {changed} bills in {jurisdiction}.")


if __name__ == "__main__":
    main()
