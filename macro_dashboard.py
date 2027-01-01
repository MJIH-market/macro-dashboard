"""
매크로 지표 대시보드 생성 스크립트
- 공식 소스를 우선 사용하고, 모두 실패하면 직전 저장 데이터를 사용한다.
- 기준일은 미국장 최종 마감일로 통일한다. 기준일 이후 값은 표시하지 않는다.
- 공식 지수값이 기준일보다 늦으면 같은 지수의 Yahoo 종가로 최신분만 보충한다(fill).
- 결과: data/*.csv (지표별 시계열), docs/index.html (대시보드)
"""
import io
import json
import logging
import os
import zipfile
from functools import lru_cache
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

YEARS = 5
TODAY = pd.Timestamp.today().normalize()
START = TODAY - pd.DateOffset(years=YEARS)
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
DOCS_DIR = os.path.join(BASE, "docs")
UA = {"User-Agent": "Mozilla/5.0 (macro-dashboard)"}
KST = timezone(timedelta(hours=9))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("macro")

# ---------------------------------------------------------------------------
# 지표 정의: sources는 우선순위 순서. kind = level(%) | rate(bp)
# fill: 공식값이 기준일보다 늦을 때 최신분만 보충할 Yahoo 티커 (동일 지수에만 사용)
# ---------------------------------------------------------------------------
INDICATORS = [
    dict(key="SPX", name="S&P 500", group="미국 주가지수", unit="pt", kind="level",
         sources=[("cboe", "SPX"), ("fred", "SP500"), ("yahoo", "^GSPC")], fill="^GSPC"),
    dict(key="NDX", name="나스닥100", group="미국 주가지수", unit="pt", kind="level",
         sources=[("fred", "NASDAQ100"), ("yahoo", "^NDX")], fill="^NDX"),
    dict(key="DJI", name="다우", group="미국 주가지수", unit="pt", kind="level",
         sources=[("fred", "DJIA"), ("yahoo", "^DJI")], fill="^DJI"),
    dict(key="RUT", name="러셀2000", group="미국 주가지수", unit="pt", kind="level",
         sources=[("cboe", "RUT"), ("yahoo", "^RUT")], fill="^RUT"),
    dict(key="KOSPI", name="코스피", group="한국 주가지수", unit="pt", kind="level",
         sources=[("ecos", "802Y001/0001000"), ("yahoo", "^KS11")], fill="^KS11"),
    dict(key="KOSDAQ", name="코스닥", group="한국 주가지수", unit="pt", kind="level",
         sources=[("ecos", "802Y001/0089000"), ("yahoo", "^KQ11")], fill="^KQ11"),
    dict(key="USDKRW", name="원/달러", group="환율", unit="원", kind="level",
         sources=[("ecos", "731Y001/0000001"), ("yahoo", "KRW=X"), ("fred", "DEXKOUS")]),
    dict(key="USDJPY", name="엔/달러", group="환율", unit="엔", kind="level",
         sources=[("ecb", "JPY"), ("yahoo", "JPY=X"), ("fred", "DEXJPUS")]),
    dict(key="DXY", name="달러인덱스", group="환율", unit="pt", kind="level",
         sources=[("yahoo", "DX-Y.NYB")]),
    dict(key="UST3", name="미국채 3년", group="금리", unit="%", kind="rate",
         sources=[("ust", "3 Yr"), ("fred", "DGS3")]),
    dict(key="UST10", name="미국채 10년", group="금리", unit="%", kind="rate",
         sources=[("ust", "10 Yr"), ("fred", "DGS10")]),
    dict(key="KTB3", name="한국 국고채 3년", group="금리", unit="%", kind="rate",
         sources=[("ecos", "817Y002/010200000")]),
    dict(key="JGB30", name="일본국채 30년", group="금리", unit="%", kind="rate",
         sources=[("mof", "30Y")]),
    dict(key="WTI", name="WTI 선물", group="원자재", unit="$/bbl", kind="level",
         sources=[("yahoo", "CL=F")]),
    dict(key="GOLD", name="금 선물", group="원자재", unit="$/oz", kind="level",
         sources=[("yahoo", "GC=F")]),
    dict(key="VIX", name="VIX", group="위험지표", unit="pt", kind="level",
         sources=[("cboe", "VIX"), ("fred", "VIXCLS"), ("yahoo", "^VIX")], fill="^VIX"),
]
US_INDEX = ("SPX", "NDX", "DJI", "RUT")  # 기준일 산정용

SOURCE_LABEL = {
    "cboe": ("Cboe", "공식"),
    "fred": ("FRED", "공식"),
    "ust": ("미국 재무부", "공식"),
    "ecb": ("유럽중앙은행", "공식"),
    "ecos": ("한국은행 ECOS", "공식"),
    "mof": ("일본 재무성", "공식"),
    "yahoo": ("Yahoo Finance", "비공식"),
}


# ---------------------------------------------------------------------------
# 소스별 수집 함수: 모두 날짜 인덱스(tz-naive)의 float Series 반환
# ---------------------------------------------------------------------------
def fetch_fred(series_id):
    key = os.environ.get("FRED_API_KEY")
    if not key:  # 키가 없으면 공개 CSV 사용
        r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv",
                         params=dict(id=series_id, cosd=START.strftime("%Y-%m-%d")), timeout=30)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text))
        s = pd.to_numeric(df.iloc[:, 1], errors="coerce")
        s.index = pd.to_datetime(df.iloc[:, 0])
        return s.dropna()
    try:
        r = requests.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params=dict(series_id=series_id, api_key=key, file_type="json",
                        observation_start=START.strftime("%Y-%m-%d")),
            timeout=30,
        )
    except requests.RequestException as e:  # URL에 키가 있으므로 오류 종류만 남긴다
        raise RuntimeError(f"FRED 연결 실패({type(e).__name__})") from None
    if not r.ok:
        raise RuntimeError(f"FRED HTTP {r.status_code}")
    obs = r.json()["observations"]
    data = {pd.Timestamp(o["date"]): float(o["value"])
            for o in obs if o["value"] not in (".", "")}
    return pd.Series(data, dtype=float)


def fetch_cboe(symbol):
    r = requests.get("https://cdn.cboe.com/api/global/us_indices/daily_prices/"
                     f"{symbol}_History.csv", timeout=30, headers=UA)
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.text))
    s = pd.to_numeric(df.iloc[:, -1], errors="coerce")  # 마지막 열 = 종가
    s.index = pd.to_datetime(df.iloc[:, 0], format="%m/%d/%Y")
    return s.dropna()


@lru_cache(maxsize=None)
def _ust_table():
    frames, errors = [], []
    for year in range(START.year, TODAY.year + 1):
        try:
            r = requests.get(
                "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                f"daily-treasury-rates.csv/{year}/all", timeout=30, headers=UA,
                params={"type": "daily_treasury_yield_curve",
                        "field_tdr_date_value": year, "_format": "csv"})
            r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text))
            df.index = pd.to_datetime(df.pop("Date"), format="%m/%d/%Y")
            if len(df):
                frames.append(df)
        except Exception as e:
            # 연초에는 당해 연도 파일이 비어 있을 수 있다. 과거 연도 누락은 실패로 처리
            if year != TODAY.year:
                raise RuntimeError(f"재무부 {year}년 자료 오류: {e}")
            errors.append(str(e))
    if not frames:
        raise RuntimeError("; ".join(errors))
    return pd.concat(frames).sort_index()


def fetch_ust(tenor):
    return pd.to_numeric(_ust_table()[tenor], errors="coerce").dropna()


def fetch_ecb(ccy):
    """유로 기준 고시환율로 달러당 환율 계산: (통화/EUR) / (USD/EUR)"""
    r = requests.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip",
                     timeout=30, headers=UA)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        df = pd.read_csv(z.open(z.namelist()[0]))
    df.columns = [c.strip() for c in df.columns]
    df.index = pd.to_datetime(df["Date"])
    s = pd.to_numeric(df[ccy], errors="coerce") / pd.to_numeric(df["USD"], errors="coerce")
    return s.dropna()


def fetch_ecos(code):
    key = os.environ.get("ECOS_API_KEY")
    if not key:
        raise RuntimeError("ECOS_API_KEY 미설정")
    stat, item = code.split("/")
    url = (f"https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/10000/"
           f"{stat}/D/{START:%Y%m%d}/{TODAY:%Y%m%d}/{item}")
    try:
        r = requests.get(url, timeout=30)
    except requests.RequestException as e:  # URL에 키가 있으므로 오류 종류만 남긴다
        raise RuntimeError(f"ECOS 연결 실패({type(e).__name__})") from None
    if not r.ok:
        raise RuntimeError(f"ECOS HTTP {r.status_code}")
    body = r.json()
    if "StatisticSearch" not in body:
        raise RuntimeError(f"ECOS 응답 오류: {body.get('RESULT', body)}")
    rows = body["StatisticSearch"]["row"]
    data = {pd.Timestamp(row["TIME"]): float(row["DATA_VALUE"].replace(",", ""))
            for row in rows if row.get("DATA_VALUE") not in (None, "", "-")}
    return pd.Series(data, dtype=float)


def fetch_yahoo(ticker):
    import yfinance as yf
    df = yf.download(ticker, start=START.strftime("%Y-%m-%d"),
                     progress=False, auto_adjust=False, threads=False)
    if df is None or df.empty:
        raise RuntimeError("Yahoo 응답 없음")
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    s = close.dropna().astype(float)
    idx = pd.to_datetime(s.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    s.index = idx.normalize()
    now = datetime.now(ZoneInfo("America/New_York"))
    if now.hour < 17:  # 미국장 마감 전이면 당일 미확정 값 제외
        s = s[s.index < pd.Timestamp(now.date())]
    return s


MOF_URLS = [
    "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/historical/jgbcme_all.csv",
    "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
]


def _decode(raw):
    for enc in ("utf-8-sig", "shift_jis", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def fetch_mof(tenor):
    parts, errors = [], []
    for url in MOF_URLS:  # 과거 전체(전월까지) + 당월 파일
        try:
            r = requests.get(url, timeout=60, headers=UA)
            r.raise_for_status()
            lines = _decode(r.content).splitlines()
            head = next(i for i, l in enumerate(lines) if l.strip().lower().startswith("date"))
            df = pd.read_csv(io.StringIO("\n".join(lines[head:])))
            df.columns = [str(c).strip() for c in df.columns]
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
            df = df.dropna(subset=["Date"])
            s = pd.to_numeric(df[tenor], errors="coerce")
            s.index = df["Date"]
            parts.append(s.dropna())
        except Exception as e:  # 한 파일 실패는 허용
            errors.append(f"{url.rsplit('/', 1)[-1]}: {e}")
    if not parts:
        raise RuntimeError("; ".join(errors))
    s = pd.concat(parts)
    return s[~s.index.duplicated(keep="last")]


FETCHERS = {"cboe": fetch_cboe, "fred": fetch_fred, "ust": fetch_ust, "ecb": fetch_ecb,
            "ecos": fetch_ecos, "yahoo": fetch_yahoo, "mof": fetch_mof}


# ---------------------------------------------------------------------------
# 수집 + 저장 데이터 병합
# ---------------------------------------------------------------------------
def load_saved(key):
    path = os.path.join(DATA_DIR, f"{key}.csv")
    if not os.path.exists(path):
        return None, None
    df = pd.read_csv(path, parse_dates=["date"])
    src = df["source"].iloc[-1] if "source" in df and len(df) else None
    return df.set_index("date")["value"].astype(float), src


def save(key, s, src):
    os.makedirs(DATA_DIR, exist_ok=True)
    out = pd.DataFrame({"date": s.index.strftime("%Y-%m-%d"), "value": s.values, "source": src})
    out.to_csv(os.path.join(DATA_DIR, f"{key}.csv"), index=False)


def collect(ind):
    errors = []
    for src, arg in ind["sources"]:
        try:
            s = FETCHERS[src](arg)
            s = s.sort_index()
            s = s[s.index >= START]
            if len(s) < 20:
                raise RuntimeError(f"데이터 부족({len(s)}건)")
            tag = f"{src}:{arg}"
            log.info("OK   %-7s %s (%d건, 최종 %s)", ind["key"], tag, len(s), s.index[-1].date())
            return s, tag, "live", errors
        except Exception as e:
            errors.append(f"{src}:{arg} → {e}")
            log.warning("FAIL %-7s %s:%s → %s", ind["key"], src, arg, e)
    saved, tag = load_saved(ind["key"])
    if saved is not None and len(saved):
        return saved, tag, "cached", errors
    return None, None, "failed", errors


def change(s, days, kind):
    last_date, last = s.index[-1], s.iloc[-1]
    base = s.asof(last_date - pd.Timedelta(days=days))
    if pd.isna(base):
        return None
    return round((last - base) * 100, 1) if kind == "rate" else round((last / base - 1) * 100, 2)


def fill_latest(ind, s, base):
    """공식값이 기준일보다 늦으면 같은 지수의 Yahoo 종가로 그 이후만 보충"""
    try:
        y = fetch_yahoo(ind["fill"])
        # 겹치는 최근 값이 일치할 때만 이어 붙인다
        both = pd.concat([s, y], axis=1, join="inner").dropna().tail(5)
        if both.empty or ((both.iloc[:, 0] / both.iloc[:, 1] - 1).abs() > 0.001).any():
            raise RuntimeError("공식값과 불일치")
        extra = y[(y.index > s.index[-1]) & (y.index <= base)]
        if len(extra):
            log.info("FILL %-7s yahoo:%s %d건", ind["key"], ind["fill"], len(extra))
        return pd.concat([s, extra]), len(extra)
    except Exception as e:
        log.warning("FILL %-7s 보충 실패 → %s", ind["key"], e)
        return s, 0


def build_payload():
    raw = {ind["key"]: collect(ind) for ind in INDICATORS}
    lasts = [raw[k][0].index[-1] for k in US_INDEX if raw[k][0] is not None]
    if not lasts:
        raise RuntimeError("미국 주가지수를 모두 수집하지 못해 기준일을 정할 수 없음")
    base = max(lasts)
    log.info("기준일 %s", base.date())

    items = []
    for ind in INDICATORS:
        s, tag, status, errors = raw[ind["key"]]
        item = {k: ind[k] for k in ("key", "name", "group", "unit", "kind")}
        item.update(status=status,  # 오류 상세는 공개 페이지에 넣지 않고 로그에만 남긴다
                    need_key=status == "failed" and any("API_KEY 미설정" in e for e in errors))
        if s is not None:
            src = tag.split(":", 1)[0] if tag else ""
            filled = 0
            s = s[s.index <= base]
            if ind.get("fill") and src != "yahoo" and s.index[-1] < base:
                s, filled = fill_latest(ind, s, base)
            if status == "live":
                save(ind["key"], s, tag)
            label, nature = SOURCE_LABEL.get(src, (src, ""))
            item.update(
                dates=s.index.strftime("%Y-%m-%d").tolist(),
                values=[round(float(v), 4) for v in s.values],
                last=round(float(s.iloc[-1]), 4),
                last_date=s.index[-1].strftime("%Y-%m-%d"),
                behind=bool(s.index[-1] < base), stale=(base - s.index[-1]).days > 7,
                d1=change(s, 1, ind["kind"]), m1=change(s, 30, ind["kind"]),
                y1=change(s, 365, ind["kind"]),
                source=label, nature=nature, filled=filled,
                fallback=(src != ind["sources"][0][0]),
            )
        items.append(item)
    return {"generated": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
            "base": base.strftime("%Y-%m-%d"), "items": items}


def render(payload):
    with open(os.path.join(BASE, "template.html"), encoding="utf-8") as f:
        tpl = f.read()
    html = tpl.replace("__PAYLOAD__", json.dumps(payload, ensure_ascii=False))
    os.makedirs(DOCS_DIR, exist_ok=True)
    with open(os.path.join(DOCS_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    payload = build_payload()
    render(payload)
    ok = sum(i["status"] == "live" for i in payload["items"])
    log.info("완료: 신규 %d / 전체 %d → docs/index.html", ok, len(payload["items"]))
