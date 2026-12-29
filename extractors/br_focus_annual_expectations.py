"""
Extractor for Banco Central do Brasil Focus survey: annual market expectations.

Source: BCB Olinda OData API, service Expectativas, entity ExpectativasMercadoAnuais
https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/ExpectativasMercadoAnuais

For each survey date (Data, a business day; statistics are recomputed daily over
the forecasts valid in the trailing 30 days, baseCalculo = 0) and each reference
year (DataReferencia), the median / mean / standard deviation / respondent count
of the market's forecast for that calendar year:

- IGP-M, IPCA, IPA-M, IPA-DI: % change over the reference year (Dec/Dec)
- FX BRL/USD (Câmbio): R$/US$ at the end of the reference year
- Selic: policy rate at the end of the reference year, % p.a.

IPA-M and IPA-DI were dropped from the Focus survey in Feb-2021; their history
ends there. Monthly IGP-M actuals already live in BR_BCB_MACRO_MONTHLY (SGS 189),
so they are not duplicated here.

Outputs:
- BR_FOCUS_ANNUAL_EXPECTATIONS.csv (full history, long):
  Date (survey date), Indicator, Reference_period ("Y2027"), Unit, Median, Mean, StdDev, Respondents
- BR_FOCUS_LATEST_PATH.csv (latest survey only, one row per Indicator x reference year):
  Date (Dec 31 of the reference year), Indicator, Unit, Median, Mean, StdDev, Respondents,
  Survey_date

Usage:
    python extractors/br_focus_annual_expectations.py --csv-only   # fetch + save CSVs only
    python extractors/br_focus_annual_expectations.py              # pipeline entry (CSV + offline_io hook)
"""
import sys
import time
import logging
from pathlib import Path

from urllib.parse import urlencode, quote

import pandas as pd
import requests as rq

from import_utils import save_dataset

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

BASE_URL = ("https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/"
            "ExpectativasMercadoAnuais")

# Olinda indicator name -> (output Indicator, Unit)
INDICATORS = {
    "IGP-M": ("IGP-M", "% y/y"),
    "IPCA": ("IPCA", "% y/y"),
    "IPA-M": ("IPA-M", "% y/y"),
    "IPA-DI": ("IPA-DI", "% y/y"),
    "Câmbio": ("FX BRL/USD", "R$/US$ end of year"),
    "Selic": ("Selic", "% p.a. end of year"),
}

PAGE_SIZE = 10000


class BrazilFocusAnnualExpectationsExtractor:
    """Extractor for BCB Focus annual market expectations"""

    def __init__(self):
        self.filename = 'BR_FOCUS_ANNUAL_EXPECTATIONS.csv'
        self.latest_filename = 'BR_FOCUS_LATEST_PATH.csv'
        self.session = rq.Session()

    def _get(self, params, retries=4):
        for attempt in range(retries):
            try:
                # Olinda rejects '+' for spaces; encode them as %20
                query = urlencode(params, quote_via=quote, safe="$',")
                url = f"{BASE_URL}?{query}"
                r = self.session.get(url, timeout=(30, 180))
                r.raise_for_status()
                return r.json()["value"]
            except Exception as e:
                if attempt == retries - 1:
                    raise
                wait = 5 * (attempt + 1)
                logger.warning(f"Request failed ({e}); retrying in {wait}s")
                time.sleep(wait)

    def _fetch_indicator(self, name):
        rows, skip = [], 0
        while True:
            page = self._get({
                "$format": "json",
                "$select": "Indicador,Data,DataReferencia,Media,Mediana,DesvioPadrao,"
                           "numeroRespondentes,baseCalculo",
                "$filter": f"Indicador eq '{name}' and baseCalculo eq 0",
                "$orderby": "Data asc,DataReferencia asc",
                "$top": PAGE_SIZE,
                "$skip": skip,
            })
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                break
            skip += PAGE_SIZE
        logger.info(f"{name}: {len(rows)} records")
        return rows

    def fetch_data(self):
        """Fetch the full history for every indicator in INDICATORS"""
        frames = []
        for name, (label, unit) in INDICATORS.items():
            rows = self._fetch_indicator(name)
            if not rows:
                raise RuntimeError(f"No Focus data returned for {name}")
            df = pd.DataFrame(rows)
            df["Indicator"] = label
            df["Unit"] = unit
            frames.append(df)
        df = pd.concat(frames, ignore_index=True)
        df = df.rename(columns={
            "Data": "Date",
            "DataReferencia": "Reference_period",
            "Mediana": "Median",
            "Media": "Mean",
            "DesvioPadrao": "StdDev",
            "numeroRespondentes": "Respondents",
        })
        df["Date"] = pd.to_datetime(df["Date"]).dt.date
        # "Y2027": a text label so readers treat it as a category, not a value
        df["Reference_period"] = "Y" + df["Reference_period"].astype(str).str.strip()
        for c in ("Median", "Mean", "StdDev"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["Respondents"] = pd.to_numeric(df["Respondents"], errors="coerce").astype("Int64")
        df = (df[["Date", "Indicator", "Reference_period", "Unit",
                  "Median", "Mean", "StdDev", "Respondents"]]
              .drop_duplicates(subset=["Date", "Indicator", "Reference_period"], keep="last")
              .sort_values(["Indicator", "Date", "Reference_period"])
              .reset_index(drop=True))
        logger.info(f"Successfully fetched {len(df)} records")
        return df

    def save_to_csv(self, df):
        output_path = save_dataset(df, self.filename, index=False)
        logger.info(f"Data saved to {output_path}")
        return output_path

    def build_latest_path(self, df, max_stale_days=30):
        """Forecast path from each indicator's latest survey: one row per
        Indicator x reference year, dated Dec 31 of the reference year.
        Indicators whose last survey is more than max_stale_days older than the
        newest survey overall (IPA-M / IPA-DI, discontinued 2021) are left out."""
        dates = pd.to_datetime(df["Date"])
        latest = dates.groupby(df["Indicator"]).transform("max")
        cutoff = dates.max() - pd.Timedelta(days=max_stale_days)
        cur = df[(dates == latest) & (latest >= cutoff)].copy()
        year = cur["Reference_period"].str.lstrip("Y").astype(int)
        cur["Survey_date"] = pd.to_datetime(cur["Date"]).dt.strftime("%Y-%m-%d")
        cur["Date"] = pd.to_datetime(year.astype(str) + "-12-31").dt.date
        cur = (cur[["Date", "Indicator", "Unit", "Median", "Mean", "StdDev",
                    "Respondents", "Survey_date"]]
               .sort_values(["Indicator", "Date"])
               .reset_index(drop=True))
        dropped = sorted(set(df["Indicator"]) - set(cur["Indicator"]))
        if dropped:
            logger.info(f"Latest path excludes stale indicators: {dropped}")
        return cur

    def extract(self):
        df = self.fetch_data()
        self.save_to_csv(df)
        path = save_dataset(self.build_latest_path(df), self.latest_filename, index=False)
        logger.info(f"Latest path saved to {path}")
        return df


def run():
    """Run the extractor (CSV + offline_io compatibility hook)"""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from offline_io import track_run, record_series  # noqa: E402

    with track_run("br_focus_annual_expectations") as stats:
        df = BrazilFocusAnnualExpectationsExtractor().extract()
        long = df.melt(id_vars=["Date", "Indicator", "Reference_period", "Unit"],
                       value_vars=["Median", "Mean", "StdDev", "Respondents"],
                       var_name="statistic", value_name="value")
        df_db = (
            long.assign(
                date=pd.to_datetime(long["Date"]).dt.date,
                value=pd.to_numeric(long["value"], errors="coerce"),
                dims=long.apply(lambda r: {"indicator": r["Indicator"],
                                           "reference_period": r["Reference_period"],
                                           "statistic": r["statistic"]}, axis=1),
            )
            .dropna(subset=["value"])
            [["date", "value", "dims"]]
        )
        result = record_series(df_db, series_id="BR_FOCUS_ANNUAL_EXPECTATIONS",
                               run_id=stats["run_id"])
        stats["rows_written"] += result.rows_written
        stats["rows_added"] += result.rows_added
        stats["rows_revised"] += result.rows_revised
        return df


if __name__ == "__main__":
    if "--csv-only" in sys.argv:
        BrazilFocusAnnualExpectationsExtractor().extract()
    else:
        run()
