"""
ETF 추세 추종 분석기 v4 - 대시보드 버전
실행: streamlit run etf_web_app.py

좌측: 골드크로스 상태인 ETF 자동 추천
우측: 내가 보유한 종목 (매수가 입력 -> 수익률/신호 자동계산)
하단: 클릭한 종목의 상세 차트
"""

import warnings
warnings.filterwarnings('ignore')

import streamlit as st
import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
import sqlite3
from datetime import datetime, timedelta
from functools import partial
import json
import os
import hmac
import time
import threading
import requests
from google.oauth2.service_account import Credentials
import gspread

# ── 페이지 설정 ──────────────────────────────────────────────────
st.set_page_config(
    page_title="ETF 추세 추종 대시보드",
    page_icon="📈",
    layout="wide"
)

# ── 한글 폰트 설정 ──────────────────────────────────────────────
def set_korean_font():
    """로컬 PC와 클라우드(Linux) 환경 모두에서 한글이 보이도록 폰트를 준비합니다."""
    font_candidates = ['Malgun Gothic', 'AppleGothic', 'NanumGothic', 'NanumBarunGothic']
    available = [f.name for f in fm.fontManager.ttflist]

    for font in font_candidates:
        if font in available:
            plt.rcParams['font.family'] = font
            plt.rcParams['axes.unicode_minus'] = False
            return

    font_path = os.path.join(os.path.dirname(__file__), "fonts", "NanumGothic.ttf")
    if os.path.exists(font_path):
        fm.fontManager.addfont(font_path)
        plt.rcParams['font.family'] = fm.FontProperties(fname=font_path).get_name()
    plt.rcParams['axes.unicode_minus'] = False

set_korean_font()

# ── Google Sheets 연동 ───────────────────────────────────────────
SPREADSHEET_ID = "11CsPSsBYxb9xdHD4DUgF644unusLJ1xw4RlNSI6RII8"
SHEET_NAME     = "note"
SCOPES         = ["https://www.googleapis.com/auth/spreadsheets"]

# ════════════════════════════════════════════════════════════════
#  소유자 로그인 (공개 페이지에서 보유종목·시트 수정·AI 호출을 보호)
# ════════════════════════════════════════════════════════════════
# 로그인하지 않은 방문자(게스트)는 스크리너·차트·레짐만 볼 수 있고,
#  - 구글 시트(보유종목)를 읽지도 쓰지도 못하며 (체험용 보유종목은 이 화면 세션에만 임시 보관)
#  - AI 버튼(Gemini 크레딧 소모)도 쓸 수 없습니다.
# 비밀번호는 Streamlit Secrets의 OWNER_PASSWORD (로컬은 환경변수 OWNER_PASSWORD)에서 읽습니다.
# 설정이 없으면 소유자 로그인 자체가 꺼져 모두 게스트로 동작합니다 (fail-closed).
LOGIN_MAX_FAILS   = 5     # 이 횟수만큼 틀리면
LOGIN_WINDOW_SEC  = 600   # 이 시간(초) 동안 로그인 시도를 전체 잠금 (모든 세션 공통)
AI_CALL_LIMIT_PER_SESSION = 30   # 소유자 세션당 AI 호출 상한 (실수·폭주 방지)

def _owner_password():
    try:
        pw = st.secrets["OWNER_PASSWORD"]
    except Exception:
        pw = None
    return str(pw) if pw else (os.environ.get("OWNER_PASSWORD") or None)

@st.cache_resource
def _login_state():
    """모든 방문자 세션이 공유하는 실패 기록 (비밀번호 무차별 대입 방지용)"""
    return {"fails": [], "lock": threading.Lock()}

def is_owner() -> bool:
    return bool(st.session_state.get("is_owner"))

def try_owner_login(password_input: str):
    """(성공 여부, 안내 문구) 반환. 틀린 횟수가 많으면 잠시 전체 잠금."""
    expected = _owner_password()
    if not expected:
        return False, "소유자 로그인이 설정되어 있지 않습니다."
    state, now = _login_state(), time.time()
    with state["lock"]:
        state["fails"] = [t for t in state["fails"] if now - t < LOGIN_WINDOW_SEC]
        if len(state["fails"]) >= LOGIN_MAX_FAILS:
            wait = int(LOGIN_WINDOW_SEC - (now - state["fails"][0])) // 60 + 1
            return False, f"로그인 시도가 너무 많아 잠겼습니다. 약 {wait}분 뒤 다시 시도해 주세요."
        if hmac.compare_digest(password_input.encode("utf-8"), expected.encode("utf-8")):
            state["fails"].clear()
            return True, ""
        state["fails"].append(now)
        left = LOGIN_MAX_FAILS - len(state["fails"])
        return False, f"비밀번호가 맞지 않습니다. (남은 시도 {left}회)"

def owner_logout():
    """소유자 상태·시트에서 읽어온 데이터·AI 답변을 모두 비움"""
    for k in list(st.session_state.keys()):
        if k.startswith("ai_comment_") or k in ("ai_summary_text", "ai_call_count", "holdings_blocked_notice",
                                                "holdings_sheet_unsafe", "selected_code", "selected_name"):
            del st.session_state[k]
    st.session_state["is_owner"] = False
    st.session_state["holdings"] = {}

@st.cache_resource
def get_gsheet():
    """Google Sheets 클라이언트 연결 (Streamlit Secrets에서 인증 정보 읽기)"""
    try:
        creds = Credentials.from_service_account_info(
            st.secrets["gcp_service_account"],
            scopes=SCOPES
        )
        client = gspread.authorize(creds)
        sheet  = client.open_by_key(SPREADSHEET_ID).worksheet(SHEET_NAME)
        return sheet
    except Exception as e:
        st.warning(f"Google Sheets 연결 실패: {e}\n로컬 파일로 대체 실행합니다.")
        return None

def _valid_buy_price(value):
    """매수가가 0보다 큰 유한한 숫자면 float로, 아니면 None 반환 (빈 칸·문자·0·음수 방어)"""
    try:
        v = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v and v != float("inf") else None

def load_holdings() -> dict:
    """Google Sheets에서 보유종목 불러오기. 실패 시 로컬 파일로 폴백.
    시트를 제대로 못 읽었거나 일부 행을 건너뛴 경우에는 'holdings_sheet_unsafe' 플래그를 세워서,
    불완전한 목록으로 시트를 덮어써 기존 보유종목이 사라지는 일을 save_holdings가 막게 한다."""
    if not is_owner():
        return {}   # 게스트는 저장된 보유종목(시트·파일)을 절대 읽지 않음
    st.session_state["holdings_sheet_unsafe"] = False
    sheet = get_gsheet()
    if sheet:
        try:
            rows = sheet.get_all_records()   # [{"종목코드":..,"종목명":..,"매수가":..,"매수일":..}, ...]
            result, skipped = {}, []
            for r in rows:
                code = str(r.get("종목코드", "")).strip()
                if not code:
                    continue
                price = _valid_buy_price(r.get("매수가"))
                if price is None:
                    skipped.append(code)   # 매수가가 비었거나 숫자가 아닌 행: 건너뛰고 아래에서 알림
                    continue
                result[code] = {
                    "name":      str(r.get("종목명", "")) or code,
                    "buy_price": price,
                    "buy_date":  str(r["매수일"]) if r.get("매수일") else None
                }
            if skipped:
                st.session_state["holdings_sheet_unsafe"] = True
                st.warning(
                    f"시트의 일부 행({', '.join(skipped)})은 매수가가 비었거나 숫자가 아니어서 불러오지 못했어요. "
                    "시트를 고치기 전까지는 보유종목 저장을 막아 기존 데이터를 보호합니다."
                )
            return result
        except Exception as e:
            st.session_state["holdings_sheet_unsafe"] = True
            st.warning(f"시트 읽기 오류: {e}\n시트 보호를 위해 이 상태에서는 시트 저장을 막습니다.")
    # 폴백: 로컬 파일
    if os.path.exists("etf_holdings.json"):
        try:
            with open("etf_holdings.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            return {c: h for c, h in data.items()
                    if isinstance(h, dict) and _valid_buy_price(h.get("buy_price")) is not None}
        except Exception:
            pass
    return {}

def save_holdings(holdings: dict):
    """Google Sheets에 보유종목 저장. 실패 시 로컬 파일로 폴백.
    시트는 먼저 새 내용을 위에서부터 덮어쓰고, 남는 아랫부분만 지우는 순서로 갱신한다
    (예전처럼 전체를 먼저 지우면, 쓰기 단계에서 실패했을 때 시트가 텅 비어버림)."""
    if not is_owner():
        return True   # 게스트의 체험용 보유종목은 세션에만 두고 시트·파일에는 쓰지 않음
    sheet = get_gsheet()
    if sheet:
        if st.session_state.get("holdings_sheet_unsafe"):
            return False   # 호출한 쪽에서 안내 (st.rerun이 메시지를 지워버리지 않게 반환값으로 알림)
        try:
            rows = [["종목코드", "종목명", "매수가", "매수일"]]
            for code, h in holdings.items():
                rows.append([code, h["name"], h["buy_price"], h.get("buy_date") or ""])
            sheet.update(rows, "A1")
            sheet.batch_clear([f"A{len(rows) + 1}:D"])   # 이전보다 줄어든 만큼 남은 행 정리
            return True
        except Exception as e:
            st.warning(f"시트 저장 오류: {e}")
    # 폴백: 로컬 파일
    with open("etf_holdings.json", "w", encoding="utf-8") as f:
        json.dump(holdings, f, ensure_ascii=False, indent=2)
    return True

SAVE_BLOCKED_MSG = ("시트를 정상적으로 읽지 못한 상태라 시트에는 저장하지 않았어요 (기존 보유종목 보호). "
                    "시트의 매수가 칸 등을 확인한 뒤 페이지를 새로고침(F5)해 주세요. 지금 변경은 이 화면에만 임시로 반영됩니다.")

# ── 내장 ETF 목록 (추세추종 스캔 대상) ────────────────────────────
COMMON_ETFS = {
    # ── 국내 지수 ──────────────────────────────────────────────
    "069500": "KODEX 200",
    "229200": "KODEX 코스닥150",
    "278530": "KODEX 200TR",
    # ── 국내 섹터 ──────────────────────────────────────────────
    "091160": "KODEX 반도체",
    "305720": "KODEX 2차전지산업",
    "117700": "KODEX 건설",
    "117460": "KODEX 에너지화학",
    "140710": "KODEX 운송",
    "091170": "KODEX 은행",
    "091180": "KODEX 자동차",
    "266390": "KODEX 경기소비재",
    "266410": "KODEX 필수소비재",
    "266360": "KODEX K콘텐츠",         # 구 KRX 미디어&엔터테인먼트
    "445290": "KODEX 로봇액티브",
    "495850": "KODEX 코리아밸류업",
    "0038A0": "KODEX 미국휴머노이드로봇",
    "0080G0": "KODEX 방산TOP10",
    # ── 해외 지수 ──────────────────────────────────────────────
    "379800": "KODEX 미국S&P500",
    "379810": "KODEX 미국나스닥100",
    "314250": "KODEX 미국빅테크10(H)",
    "487230": "KODEX 미국AI전력핵심인프라",
    "390390": "KODEX 미국반도체",
    "0167Z0": "KODEX 미국우주항공",
    "099140": "KODEX China H",
    "283580": "KODEX 차이나CSI300",
    "101280": "KODEX 일본TOPIX100",
    "251350": "KODEX MSCI선진국",
    # ── 원자재/채권 ────────────────────────────────────────────
    "132030": "KODEX 골드선물(H)",
    "471230": "KODEX 국고채10년액티브",
    "308620": "KODEX 미국10년국채선물",
    "153130": "KODEX 단기채권",
    "214980": "KODEX 단기채권PLUS",
    "273130": "KODEX 종합채권(AA-이상)액티브",
    "144600": "KODEX 은선물(H)",
}

# ── 레버리지(항상 제외) / 인버스·채권(토글로 제어) 키워드 분리 ───────────
# 레버리지·2배(곱버스)는 위험도가 높아 토글과 무관하게 항상 제외합니다.
# 1배 인버스는 하락장 대응용으로 토글을 켜면 포함할 수 있습니다.
# 채권/단기채는 백테스트 결과 추세추종 전략과 궁합이 안 맞아(승률 22.5%) 기본적으로 제외하고,
# 필요하면 토글로 켜서 포함할 수 있게 합니다.
LEVERAGE_KEYWORDS = ["레버리지", "2X", "곱버스"]
INVERSE_KEYWORDS  = ["인버스"]  # "선물인버스" 등도 이 substring으로 함께 걸러짐
BOND_KEYWORDS     = [
    "채권", "국채", "국고채", "국공채", "CD", "KOFR", "머니마켓", "MMF", "통안채", "회사채",
    "금융채", "은행채", "특수채", "여전채", "단기채", "전단채", "단기자금",
    "물가채", "SOFR", "하이일드",   # 2026-12 검증에서 필터를 빠져나간 채권성 상품 추가
]

def is_excluded(name: str, include_inverse: bool = False, include_bond: bool = False) -> bool:
    if any(kw in name for kw in LEVERAGE_KEYWORDS):
        return True  # 레버리지/2배는 토글과 무관하게 항상 제외
    if not include_inverse and any(kw in name for kw in INVERSE_KEYWORDS):
        return True
    if not include_bond and any(kw in name for kw in BOND_KEYWORDS):
        return True
    return False

# 내장 목록 자체에서도 레버리지는 미리 제거 (이중 안전장치, 폴백용 목록이라 인버스는 유지)
# ※ KRX API/DB 조회가 실패할 때를 대비한 "폴백(fallback)" 목록으로만 사용됩니다.
COMMON_ETFS = {code: name for code, name in COMMON_ETFS.items()
               if not any(kw in name for kw in LEVERAGE_KEYWORDS)}

# ── KRX 데이터 DB (수집기가 미리 채워둔 데이터를 읽기만 함) ──────────────
# krx_data_collector.py 를 주기적으로 실행하면 이 DB(etf_data.db)가 자동으로
# 최신 상태로 갱신됩니다. 앱은 실시간으로 KRX/pykrx를 호출하지 않고
# 이 로컬 DB만 읽기 때문에 훨씬 빠르고 안정적으로 동작합니다.
# (최근 약 500일치만 유지하는 "롤링 윈도우" 방식이라 파일 용량이 크게 늘지 않습니다)
DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "etf_data.db")

def get_db_conn():
    """DB 연결 반환. DB 파일이 없으면 None"""
    if os.path.exists(DB_FILE):
        return sqlite3.connect(DB_FILE)
    return None

@st.cache_data(ttl=1800)
def get_etf_universe_from_db():
    """DB에 저장된 가장 최근 기준일 기준 ETF 목록 조회.
    반환: (딕셔너리 또는 None, 기준일 또는 None)"""
    conn = get_db_conn()
    if conn is None:
        return None, None
    try:
        last_dd = conn.execute("SELECT MAX(bas_dd) FROM etf_daily").fetchone()[0]
        if not last_dd:
            return None, None
        rows = conn.execute(
            "SELECT isu_cd, isu_nm FROM etf_daily WHERE bas_dd = ?", (last_dd,)
        ).fetchall()
        return {code: name for code, name in rows}, last_dd
    except Exception:
        return None, None
    finally:
        conn.close()

def get_etf_universe() -> dict:
    """현재 앱 전체에서 사용할 ETF 유니버스 (DB 우선, 없으면 내장 목록으로 폴백)"""
    universe, _ = get_etf_universe_from_db()
    return universe if universe else COMMON_ETFS

def get_etf_universe_status():
    """화면 표시용 (소스라벨, 기준일, 안내메시지) 반환"""
    universe, last_dd = get_etf_universe_from_db()
    if universe:
        return "KRX DB", last_dd, None
    return "내장 목록(폴백)", None, "etf_data.db 파일이 없습니다. krx_data_collector.py를 먼저 실행해주세요."

def search_etf(keyword: str) -> dict:
    """ETF 유니버스(DB 또는 폴백)에서 검색 (레버리지는 항상 제외, 인버스/채권은 토글에 따름)"""
    results = {}
    include_inverse = st.session_state.get("include_inverse", False)
    include_bond    = st.session_state.get("include_bond", False)
    keyword_lower = keyword.lower().replace(" ", "")
    for code, name in get_etf_universe().items():
        if is_excluded(name, include_inverse=include_inverse, include_bond=include_bond):
            continue
        if keyword_lower in name.lower().replace(" ", ""):
            results[f"{name} ({code})"] = (name, code)
    return results

# ── 데이터 수집 (DB에서 읽기) ────────────────────────────────────────
@st.cache_data(ttl=1800)
def fetch_data(ticker_code: str) -> pd.DataFrame:
    """DB에서 종목 일별 시세 조회"""
    conn = get_db_conn()
    if conn is None:
        return pd.DataFrame()
    try:
        rows = conn.execute("""
            SELECT bas_dd, cls_prc, opn_prc, hgh_prc, low_prc, trd_vol, fluc_rt
            FROM etf_daily
            WHERE isu_cd = ? AND cls_prc IS NOT NULL
            ORDER BY bas_dd ASC
        """, (ticker_code,)).fetchall()
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=["날짜", "종가", "시가", "고가", "저가", "거래량", "등락률"])
        df["날짜"] = pd.to_datetime(df["날짜"], format="%Y%m%d")
        df = df.set_index("날짜")
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()

# ── 시장 레짐 필터 (백테스트 결과: 벤치마크가 200일선 위일 때만 신규 진입하면
#    승률·CAGR·MDD·Sharpe가 전부 개선됨 — 장기 백테스트로 확인함) ──────────
REGIME_BENCHMARK_CANDIDATES = ["KODEX 200", "TIGER 200"]
REGIME_MA_WINDOW = 200

@st.cache_data(ttl=1800)
def get_market_regime() -> dict:
    """벤치마크(코스피200 추종 ETF)가 자기 200일선 위에 있는지로 시장 레짐 판단.
    반환: {"is_bull": bool 또는 None(판단 불가), "benchmark_name", "cur_price", "ma200"}"""
    universe = get_etf_universe()
    for name_candidate in REGIME_BENCHMARK_CANDIDATES:
        code = next((c for c, n in universe.items() if n == name_candidate), None)
        if code is None:
            continue
        df = fetch_data(code)
        if len(df) < REGIME_MA_WINDOW:
            continue
        ma200 = df["종가"].rolling(REGIME_MA_WINDOW).mean().iloc[-1]
        cur_price = df["종가"].iloc[-1]
        if pd.isna(ma200):
            continue
        return {
            "is_bull": bool(cur_price > ma200),
            "benchmark_name": name_candidate,
            "cur_price": cur_price,
            "ma200": ma200,
        }
    return {"is_bull": None, "benchmark_name": None, "cur_price": None, "ma200": None}

# ── 실시간 현재가 (네이버 금융 비공식 API) ──────────────────────────
# ⚠️ 비공식 API라 네이버 쪽 사정으로 형식이 바뀌거나 막힐 수 있음. 실패 시 조용히
#    빈 dict를 반환하고, 호출부에서 DB의 전일 종가로 자연스럽게 폴백함.
@st.cache_data(ttl=30)
def get_realtime_prices(codes: tuple) -> dict:
    """종목코드 여러 개를 한 번에 조회해서 {코드: {현재가, 전일대비, 전일대비율}} 반환"""
    if not codes:
        return {}
    try:
        url = "https://polling.finance.naver.com/api/realtime/domestic/stock/" + ",".join(codes)
        resp = requests.get(url, timeout=5, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        datas = resp.json().get("datas", [])
        result = {}
        for item in datas:
            code  = item.get("itemCode")
            price = item.get("closePrice")
            if not code or price is None:
                continue
            def _num(v):
                try:
                    return float(str(v).replace(",", ""))
                except (TypeError, ValueError):
                    return None
            result[code] = {
                "현재가":     _num(price),
                "전일대비":   _num(item.get("compareToPreviousClosePrice")),
                "전일대비율": _num(item.get("fluctuationsRatio")),
            }
        return result
    except Exception:
        return {}

# ── 골드크로스 탐지 ──────────────────────────────────────────────
def find_last_golden_cross(ma5, ma20):
    for i in range(len(ma5) - 1, 0, -1):
        if pd.isna(ma5.iloc[i]) or pd.isna(ma20.iloc[i]):
            continue
        if pd.isna(ma5.iloc[i-1]) or pd.isna(ma20.iloc[i-1]):
            continue
        if ma5.iloc[i-1] <= ma20.iloc[i-1] and ma5.iloc[i] > ma20.iloc[i]:
            return ma5.index[i], i
    return None, None

# ── 신호 계산 ────────────────────────────────────────────────────
def calc_signals(df: pd.DataFrame) -> dict:
    if df.empty or len(df) < 120:
        return None

    close = df["종가"]
    ma5   = close.rolling(5).mean()
    ma20  = close.rolling(20).mean()
    ma120 = close.rolling(120).mean()

    last_price = close.iloc[-1]
    last_ma5   = ma5.iloc[-1]
    last_ma20  = ma20.iloc[-1]
    last_ma120 = ma120.iloc[-1]

    cross_5_20   = "골드크로스" if last_ma5 > last_ma20  else "데드크로스"
    cross_20_120 = "골드크로스" if last_ma20 > last_ma120 else "데드크로스"

    # ── 매수/매도 신호 (절충안) ─────────────────────────────────
    # 매수 신호: 5일선 > 20일선 > 120일선 (정배열) - 장기 하락장 진입 방지를 위해 신중하게
    # 매도 신호: 5일선 < 20일선 (5/20 교차) - 손실을 빠르게 차단하기 위해 민감하게
    is_buy_signal  = last_ma5 > last_ma20 > last_ma120   # 정배열일 때만 매수 신호
    is_sell_signal = last_ma5 < last_ma20                 # 5/20 데드크로스면 매도 신호

    if is_buy_signal:
        signal = "🟡 매수신호"
    elif is_sell_signal:
        signal = "🔵 매도신호"
    else:
        signal = "⚪ 보유/관망"   # 5>20이지만 20<120인 경우 (아직 정배열 완성 전)

    if last_ma5 > last_ma20 > last_ma120:
        trend = "📈 강한 상승"
    elif last_ma5 < last_ma20 < last_ma120:
        trend = "📉 강한 하락"
    elif last_ma5 > last_ma20:
        trend = "↗ 단기 상승"
    elif last_ma5 < last_ma20:
        trend = "↘ 단기 하락"
    else:
        trend = "➡ 횡보"

    if len(close) >= 2:
        change     = last_price - close.iloc[-2]
        change_pct = change / close.iloc[-2] * 100
    else:
        change = change_pct = 0

    gc_date, gc_idx = find_last_golden_cross(ma5, ma20)
    if gc_date is not None:
        gc_price  = close.iloc[gc_idx]
        ret_pct   = (last_price - gc_price) / gc_price * 100
        days_held = (close.index[-1] - gc_date).days
        gc_trading_days_ago = (len(close) - 1) - gc_idx  # 영업일 기준 경과일 (0 = 오늘 크로스)
    else:
        gc_price = ret_pct = days_held = None
        gc_date  = None
        gc_trading_days_ago = None

    # ── 추세 경사(기울기) 계산 ──────────────────────────────────
    # MA20의 최근 5거래일 변화율(%)로 "추세가 얼마나 급한지"를 측정
    # (단순 가격 변화 대신 MA20을 쓰면 단기 노이즈가 줄어 더 안정적인 경사 비교가 됨)
    if len(ma20.dropna()) >= 6:
        ma20_now  = ma20.iloc[-1]
        ma20_prev = ma20.iloc[-6]
        slope_pct = (ma20_now - ma20_prev) / ma20_prev * 100
    else:
        slope_pct = 0.0

    # ── 20일 신고가 돌파 (터틀 트레이딩 진입 타이밍) ──────────────────
    # 오늘을 제외한 직전 20거래일 중 최고가를 오늘 종가가 넘었는지 확인
    # (정배열 필터를 통과한 종목 중 "지금이 진입 적기인지"를 보여주는 보조 신호)
    high20 = df["고가"].rolling(20).max().shift(1)
    last_high20 = high20.iloc[-1]
    if pd.isna(last_high20):
        is_20d_breakout = False
    else:
        is_20d_breakout = last_price > last_high20

    return {
        "현재가":         last_price,
        "전일대비":       change,
        "전일대비율":     change_pct,
        "MA5":           last_ma5,
        "MA20":          last_ma20,
        "MA120":         last_ma120,
        "5/20 크로스":   cross_5_20,
        "20/120 크로스": cross_20_120,
        "매수신호":       is_buy_signal,
        "매도신호":       is_sell_signal,
        "신호":           signal,
        "추세":           trend,
        "골드크로스일":   gc_date,
        "매수가":         gc_price,
        "기대수익률":     ret_pct,
        "보유일수":       days_held,
        "골드크로스경과영업일": gc_trading_days_ago,
        "추세경사":       slope_pct,
        "20일고점":       last_high20,
        "20일신고가돌파": is_20d_breakout,
        "복합매수신호":   is_buy_signal and is_20d_breakout,
        "_close":  close,
        "_ma5":    ma5,
        "_ma20":   ma20,
        "_ma120":  ma120,
        "_gc_date":  gc_date,
        "_gc_price": gc_price,
    }

# ── 청산 전략: 5/20 데드크로스 OR 고정 -5% 손절 (전략 B) ────────────────
# 한때 샹들리에(트레일링 ATR) 방식(H5)으로 바꿨었으나, 장기(2014~2026) 백테스트에서
# Sharpe/MDD 등 리스크 조정 지표를 새로 붙여서 다시 비교해보니 데드크로스를 유지하는
# 기존 방식(B)이 위험 대비 성과가 더 좋게 나와 원래 방식으로 되돌림.
def calc_exit_status(data: dict, buy_price: float, cur_price: float) -> dict:
    """보유종목의 청산 신호 계산 (5/20 데드크로스 또는 매수가 대비 -5% 손절)."""
    # 매수가가 0 이하인 잘못된 데이터가 들어와도 0으로 나누지 않도록 방어 (이 경우 손절은 판단하지 않음)
    profit_pct = (cur_price - buy_price) / buy_price * 100 if buy_price and buy_price > 0 else 0.0
    return {
        "청산신호":   data["매도신호"] or profit_pct <= -5.0,
        "고정손절가": (buy_price or 0) * 0.95,
    }

# ── UI 헬퍼: 배지(badge) & 반응형 지표 카드 ─────────────────────────
def render_badge(text: str, fg: str, bg: str) -> str:
    return (
        f"<span style='background:{bg}; color:{fg}; padding:3px 11px; "
        f"border-radius:12px; font-size:0.85rem; font-weight:600; "
        f"white-space:nowrap; display:inline-block;'>{text}</span>"
    )

def signal_badge(signal_text: str) -> str:
    """매매신호(매수/매도/보유 등)를 색깔 배지로 (텍스트에 이미 아이콘이 포함돼 있으므로 추가하지 않음)"""
    if "매수" in signal_text:
        return render_badge(signal_text, "#0a7d2c", "#e3f7e8")
    elif "매도" in signal_text:
        return render_badge(signal_text, "#0b5fc7", "#e5f0fd")
    else:
        return render_badge(signal_text, "#555555", "#ececec")

def stop_loss_badge(is_danger: bool) -> str:
    """손절 필요 여부를 색깔 배지로"""
    if is_danger:
        return render_badge("🚨 손절 필요", "#b3261e", "#fbe4e2")
    return render_badge("✅ 정상", "#0a7d2c", "#e3f7e8")

def breakout_badge() -> str:
    """20일 신고가 돌파 뱃지 (테마 primaryColor 계열)"""
    return render_badge("🚀 신고가 돌파", "#a8620a", "#fdf0dc")

def metric_card(label: str, value: str, sub: str = None, sub_color: str = None) -> str:
    """지표 카드 한 칸의 HTML (st.metric 대체, 폭에 맞춰 자동 줄바꿈)"""
    sub_html = ""
    if sub:
        color = sub_color or "inherit"
        sub_html = f"<div style='font-size:0.72rem; color:{color}; margin-top:2px;'>{sub}</div>"
    return (
        "<div style='background:rgba(120,120,120,0.06); border-radius:8px; "
        "padding:9px 12px; min-width:0;'>"
        f"<div style='font-size:0.75rem; opacity:0.65; white-space:nowrap;'>{label}</div>"
        f"<div style='font-size:1.05rem; font-weight:700; word-break:break-word; margin-top:2px;'>{value}</div>"
        f"{sub_html}</div>"
    )

def metric_grid(cards: list) -> str:
    """카드 리스트를 화면 폭에 따라 자동으로 열 개수가 조절되는 그리드로 묶음"""
    cards_html = "".join(cards)
    return (
        "<div style='display:grid; grid-template-columns:repeat(auto-fit, minmax(115px, 1fr)); "
        f"gap:8px; margin:8px 0 16px 0;'>{cards_html}</div>"
    )

# ── 차트 생성 ────────────────────────────────────────────────────
def make_chart(name: str, code: str, data: dict, buy_price: float = None, exit_status: dict = None):
    fig, ax = plt.subplots(figsize=(14, 5))

    close = data["_close"].iloc[-90:]
    ma5   = data["_ma5"].iloc[-90:]
    ma20  = data["_ma20"].iloc[-90:]
    ma120 = data["_ma120"].iloc[-90:]

    ax.plot(close.index, close, color="#333333", linewidth=1.5, label="종가",  zorder=3)
    ax.plot(close.index, ma5,   color="#F4A300", linewidth=1.2, label="MA5",   linestyle="--")
    ax.plot(close.index, ma20,  color="#2196F3", linewidth=1.2, label="MA20",  linestyle="-.")
    ax.plot(close.index, ma120, color="#E91E63", linewidth=1.5, label="MA120")

    gc_date  = data["_gc_date"]
    gc_price = data["_gc_price"]
    if gc_date is not None and gc_date in close.index:
        ax.axvline(x=gc_date, color="#FF6600", linewidth=1.5, linestyle=":", alpha=0.8)
        ax.scatter([gc_date], [gc_price], color="#FF6600", zorder=5, s=90,
                   label=f"골드크로스 ({gc_date.strftime('%m/%d')})")

    # 매수가 라인 표시 (보유종목인 경우)
    if buy_price is not None:
        ax.axhline(y=buy_price, color="#9C27B0", linewidth=1.3, linestyle="--", alpha=0.7,
                   label=f"내 매수가 ({buy_price:,.0f}원)")
        # 손절 기준선 (매수가 대비 -5%)
        if exit_status is not None:
            floor_price = exit_status["고정손절가"]
            ax.axhline(y=floor_price, color="#F44336", linewidth=1.2, linestyle="--", alpha=0.7,
                       label=f"손절 기준 -5% ({floor_price:,.0f}원)")

    is_golden = data["매수신호"]
    ax.set_facecolor("#FFF9E6" if is_golden else "#E8F4FD")
    ax.set_title(f"{name} ({code})  |  최근 90거래일", fontsize=14, fontweight="bold")
    ax.legend(loc="upper left", fontsize=10, framealpha=0.85)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.tick_params(axis="x", rotation=30, labelsize=9)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x:,.0f}"))
    plt.tight_layout()
    return fig

# ════════════════════════════════════════════════════════════════
#  Gemini AI 애널리스트 코멘트
# ════════════════════════════════════════════════════════════════
GEMINI_MODELS = ["gemini-flash-latest", "gemini-2.5-flash", "gemini-3.1-flash-lite"]

# 모든 AI 코멘트(개별 종목/전체 브리핑)에 공통으로 적용되는 말투·문체 규칙.
# systemInstruction으로 전달해 호출마다 어조가 흔들리지 않도록 함.
ANALYST_STYLE_GUIDE = """당신은 국내 증권사 리서치센터 소속의 ETF·추세추종 전략 담당 시니어 애널리스트입니다.
고객에게 배포하는 데일리 리포트의 코멘트 문단을 작성하는 관점으로, 모든 답변에 아래 문체 규칙을 동일하게 적용합니다.

[문체 규칙]
- 종결어미는 '~입니다', '~습니다', '~판단됩니다', '~해석됩니다', '~필요가 있습니다'로 통일하는 격식체(합쇼체)만 사용합니다. '~해요', '~예요', '~네요', '~죠' 같은 구어체와 '~다.' 단독 평서체를 섞지 않습니다.
- 1인칭('저는', '제 생각에')과 2인칭('여러분', '당신')을 쓰지 않고, 객관적인 3인칭 서술로 일관합니다. 필요하면 '동 종목', '해당 ETF', '현 구간' 같은 리포트식 표현을 씁니다.
- 수치를 먼저 제시하고 그 의미를 해석하는 순서로 서술합니다. 주어진 데이터에 없는 수치나 사실은 만들어내지 않습니다.
- 등락률과 수익률은 '+2.10%', '-1.35%'처럼 부호와 % 기호로 표기하고('플러스 2.10퍼센트' 식의 풀어쓰기 금지), 이동평균 교차 용어는 화면과 동일하게 '골드크로스', '데드크로스'로 통일합니다.
- 어조는 중립적이고 절제되어 있어야 합니다. 느낌표, 이모지, 감탄, 과장된 수식어(폭등, 대박, 급락 위기 등)와 '무조건', '반드시', '확실히' 같은 단정 표현을 쓰지 않습니다.
- 의견은 '매수 우위', '관망', '비중 축소 검토'처럼 리포트식 용어로 제시하되, 근거 → 의견 → 리스크 요인 순서를 지킵니다. 리스크 요인은 반드시 한 문장 이상 포함합니다.
- 마크다운 서식(제목 #, 굵게 **, 목록 -, 표)을 쓰지 않고 줄글 문단으로만 작성합니다. 화면 표시 오류를 막기 위해 물결표(~)와 달러 기호($)는 사용하지 않고, 범위는 '5일에서 20일'처럼 풀어 쓰며 금액은 '원' 단위로 표기합니다.
- 분석 과정, 검토 메모, 검색 과정 설명 없이 최종 코멘트 본문만 출력합니다.
- 마지막 문장은 항상 '본 내용은 정보 제공을 목적으로 한 것이며, 투자 판단과 그에 따른 손익의 책임은 투자자 본인에게 있습니다.'로 끝냅니다."""

def call_gemini(prompt: str, use_search: bool = False) -> str:
    """Gemini API 호출. Streamlit Secrets에 GEMINI_API_KEY가 있어야 동작합니다.
    모델이 지원 중단되어 404가 나는 경우를 대비해 여러 모델명을 순서대로 시도합니다.
    use_search=True면 Google 검색 그라운딩을 켜서, 모델이 학습 데이터에만 기대지 않고
    최신 뉴스/이슈를 실제로 검색해서 답변에 반영하게 함 (전체 시장 브리핑처럼 최신
    이슈 연계가 필요한 경우에만 켜기 — 검색 그라운딩은 호출당 비용이 추가로 붙을 수 있음)."""
    if not is_owner():
        return "🔒 AI 의견은 소유자 로그인 후에만 사용할 수 있어요."
    n_calls = st.session_state.get("ai_call_count", 0)
    if n_calls >= AI_CALL_LIMIT_PER_SESSION:
        return "⚠️ 이 접속에서 사용할 수 있는 AI 호출 횟수를 모두 사용했어요. 새로고침 후 다시 시도해 주세요."
    st.session_state["ai_call_count"] = n_calls + 1
    try:
        api_key = st.secrets["GEMINI_API_KEY"]
    except Exception:
        return "⚠️ Gemini API 키가 설정되지 않았어요. Streamlit Secrets에 GEMINI_API_KEY를 추가해주세요."

    last_error = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            payload = {
                "systemInstruction": {"parts": [{"text": ANALYST_STYLE_GUIDE}]},
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.25,   # 낮출수록 호출마다 문체·구성이 일정해짐
                    "maxOutputTokens": 1500,
                    # 최신 모델(2.5/3.x)은 답변 전 내부 "사고" 과정을 거치는데,
                    # 이를 꺼야 사고 과정이 답변에 섞이거나 토큰을 다 써서 잘리는 문제를 막을 수 있음
                    "thinkingConfig": {"thinkingBudget": 0},
                },
            }
            if use_search:
                payload["tools"] = [{"google_search": {}}]
            # API 키는 URL 쿼리(?key=)가 아니라 헤더로 전달 — requests 예외 메시지에 URL이 그대로
            # 찍혀서 화면에 키가 노출되는 것을 막기 위함
            resp = requests.post(
                url,
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                json=payload,
                timeout=30,
            )
            if resp.status_code == 404:
                last_error = f"{model}: 404 (모델 없음)"
                continue   # 다음 모델로 재시도
            if resp.status_code == 402:
                # 선불 크레딧 소진 등 계정 단위 문제라 다른 모델로 바꿔도 똑같이 실패함
                return "⚠️ Gemini API 선불 크레딧이 소진되어 AI 응답을 만들 수 없어요. Google AI Studio(ai.studio/projects)에서 결제·충전 상태를 확인해주세요."
            resp.raise_for_status()
            result = resp.json()

            candidate = result["candidates"][0]
            parts = candidate.get("content", {}).get("parts", [])
            # 여러 part가 있을 수 있으므로 text만 모두 합침 (thinking part는 thinkingBudget=0이면 생기지 않음)
            text = "".join(p.get("text", "") for p in parts).strip()

            if not text:
                # 토큰 부족 등으로 본문이 비어있는 경우
                finish_reason = candidate.get("finishReason", "UNKNOWN")
                last_error = f"{model}: 빈 응답 (finishReason={finish_reason})"
                continue

            return text
        except Exception as e:
            # 예외 메시지에 키가 섞여 들어가도 화면에는 가려서 표시
            last_error = f"{model}: {str(e).replace(api_key, '***')}"
            continue

    return f"⚠️ AI 응답 생성 중 오류가 발생했어요: {last_error}"

def build_single_stock_prompt(name: str, code: str, data: dict, buy_price: float = None,
                               exit_status: dict = None) -> str:
    """개별 종목용 AI 분석 프롬프트 생성"""
    ret      = data["기대수익률"]
    days     = data["보유일수"]
    ret_str  = f"{ret:+.2f}% ({days}일 보유)" if ret is not None else "골드크로스 기록 없음"
    slope    = data["추세경사"]

    holding_info = ""
    if buy_price is not None:
        my_profit = (data["현재가"] - buy_price) / buy_price * 100
        exit_hit  = exit_status["청산신호"] if exit_status else (my_profit <= -5.0)
        holding_info = f"""
- 사용자 매수가: {buy_price:,.0f}원
- 사용자 현재 수익률: {my_profit:+.2f}%
- 청산 기준: 5/20 데드크로스 또는 매수가 대비 -5% 손절
- 청산 신호 도달 여부: {"예 (청산 검토 필요)" if exit_hit else "아니오"}
"""

    prompt = f"""아래 데이터를 바탕으로 이 종목에 대한 개별 종목 코멘트를 작성하십시오.

[종목 정보]
- 종목명: {name} ({code})
- 현재가: {data['현재가']:,.0f}원 (전일대비 {data['전일대비']:+,.0f}원, {data['전일대비율']:+.2f}%)
- MA5: {data['MA5']:,.0f} / MA20: {data['MA20']:,.0f} / MA120: {data['MA120']:,.0f}
- 매매 신호: {data['신호']}
- 추세: {data['추세']}
- 최근 5일 추세 경사(MA20 변화율): {slope:+.2f}%
- 직전 골드크로스 시점 매수 가정 수익률: {ret_str}
{holding_info}

[작성 지침]
- 한 개의 문단, 5~6문장으로 작성하며 다음 순서를 지킬 것
  1) 이동평균 배열과 현재가 위치(MA5/MA20/MA120)를 근거로 한 현재 추세 진단
  2) 추세 경사와 직전 골드크로스 이후 성과가 시사하는 모멘텀 강도
  3) 매수 우위 / 관망 / 비중 축소 검토 중 하나의 의견 (데이터에 기반한 해석이며 투자 권유가 아님)
  4) 리스크 요인 (청산 기준 근접 여부, 추세 둔화 가능성 등)
- 사용자 보유 정보가 주어진 경우에는 3)과 4)에서 보유 수익률과 청산 신호 여부를 반영할 것
- 맨 마지막 문장은 스타일 가이드의 면책 문구로 끝낼 것"""
    return prompt

def build_summary_prompt(sorted_golden: list) -> str:
    """추천 종목 전체 요약용 AI 분석 프롬프트 생성"""
    lines = []
    for rank, (code, info) in enumerate(sorted_golden, 1):
        name = info["name"]
        data = info["data"]
        ret  = data["기대수익률"]
        ret_str = f"{ret:+.2f}%" if ret is not None else "-"
        lines.append(
            f"{rank}. {name}({code}) - 현재가 {data['현재가']:,.0f}원, "
            f"경사 {data['추세경사']:+.2f}%, 예상수익률 {ret_str}, 추세: {data['추세']}"
        )
    stock_list_text = "\n".join(lines)

    prompt = f"""아래는 추세추종 전략(매수: 5일선>20일선>120일선 정배열, 청산: 5일선<20일선 데드크로스 또는 매수가 대비 -5% 손절)으로 골라낸 매수신호 상태 ETF 상위 종목들입니다. 이 목록을 바탕으로 금일 시장 전반에 대한 데일리 브리핑을 작성하십시오.

[오늘의 매수신호 ETF 목록 - 추세 경사 급한 순]
{stock_list_text}

[작성 지침]
- 먼저 최근(오늘 기준 최근 며칠) 실제 국내외 주요 뉴스·이슈(미국 연준 금리 결정, 중동/지정학적 갈등, 주요국 경제지표, 환율, 유가 등)를 검색해서 확인할 것 — 확인되지 않은 이슈를 지어내지 말고, 실제로 검색된 사실만 근거로 사용
- 위 ETF 목록에서 보이는 섹터/테마 쏠림(예: 반도체/2차전지/원자재/방산 등)이 그런 최신 이슈와 어떻게 연결되는지 종합적으로 해석 (예: 유가 상승세가 원자재 ETF 강세와 맞물리는지, 금리 동향이 특정 섹터에 어떤 영향을 줬는지 등)
- 국내 종목과 해외(미국/중국/일본 등) 종목 비중도 함께 언급
- 채권/금 등 안전자산 ETF가 포함되어 있다면 그 의미도 (예: 지정학적 리스크 회피 심리 등) 짧게 해석
- 뉴스와의 연관성은 '~영향으로 해석됩니다', '~와 맞물린 것으로 판단됩니다'처럼 신중한 어조로 서술 (단정적 인과관계 주장 지양)
- 전체 7~8문장, 빈 줄로 구분한 3개 문단으로 구성하되 소제목은 붙이지 말고 다음 순서를 지킬 것
  1문단(2~3문장): 최근 거시·대외 환경 요약 (실제 검색된 사실만)
  2문단(3문장): 목록에서 나타나는 섹터·지역 쏠림과 그 배경 해석, 안전자산 편입 여부
  3문단(2문장): 시장 전반에 대한 균형 잡힌 종합 의견(과도한 낙관·비관 지양)과 유의해야 할 리스크 요인
- 맨 마지막 문장은 스타일 가이드의 면책 문구로 끝낼 것"""
    return prompt


def scan_all_etfs() -> dict:
    """ETF 유니버스(DB 또는 폴백) 전체를 스캔해서 신호 결과 딕셔너리로 반환 (레버리지는 항상 제외, 인버스/채권은 토글에 따름)"""
    results = {}
    include_inverse = st.session_state.get("include_inverse", False)
    include_bond    = st.session_state.get("include_bond", False)
    for code, name in get_etf_universe().items():
        if is_excluded(name, include_inverse=include_inverse, include_bond=include_bond):
            continue
        df   = fetch_data(code)
        data = calc_signals(df)
        if data is not None:
            results[code] = {"name": name, "data": data}
    return results

# ── TOP10 정렬 기준 옵션 ──────────────────────────────────────────
BREAKOUT_BONUS = 5.0  # 정배열+돌파 동시신호 종목에 주는 가산점 (추천순 정렬용)

SORT_OPTIONS = {
    "추천순 (경사+돌파 가산점)": (
        lambda item: item[1]["data"]["추세경사"] + (BREAKOUT_BONUS if item[1]["data"]["20일신고가돌파"] else 0),
        True,
    ),
    "추세경사 높은 순": (lambda item: item[1]["data"]["추세경사"], True),
    "예상수익률 높은 순": (
        lambda item: item[1]["data"]["기대수익률"] if item[1]["data"]["기대수익률"] is not None else float("-inf"),
        True,
    ),
    "현재가 높은 순": (lambda item: item[1]["data"]["현재가"], True),
    "골드크로스 최근 순": (
        lambda item: item[1]["data"]["골드크로스경과영업일"] if item[1]["data"]["골드크로스경과영업일"] is not None else float("inf"),
        False,
    ),
    "종목명 (가나다순)": (lambda item: item[1]["name"], False),
}

# ── 최근 신호 이력 ────────────────────────────────────────────────
# 추천 목록은 "최신 기준일"에 조건을 만족하고 필터를 통과한 종목만 보여주므로,
# 접속하지 않은 날이나 필터에 가려진 신호는 화면에 남지 않습니다.
# 그래서 최근 며칠의 신호를 날짜별로 따로 보여줍니다 (추천 규칙은 바꾸지 않음).
HISTORY_DAYS = 10
DEFAULT_RECENT_GC_DAYS = 5  # '최근 골드크로스만' 필터의 기본값

def get_bull_days() -> pd.Series:
    """날짜별 시장 레짐(벤치마크 종가 > 200일선). 판단할 수 없는 날은 들어 있지 않음."""
    universe = get_etf_universe()
    for name_candidate in REGIME_BENCHMARK_CANDIDATES:
        code = next((c for c, n in universe.items() if n == name_candidate), None)
        if code is None:
            continue
        df = fetch_data(code)
        if len(df) < REGIME_MA_WINDOW:
            continue
        ma = df["종가"].rolling(REGIME_MA_WINDOW).mean()
        return (df["종가"] > ma)[ma.notna()]
    return pd.Series(dtype=bool)

def build_signal_history(scan_results: dict, bull_days: pd.Series, days: int = HISTORY_DAYS) -> list:
    """최근 days거래일에 나온 '정배열 + 20일 신고가 돌파' 신호 (최신일 먼저, 같은 날은 경사 순).

    각 항목의 "hidden"은 기본 설정(시장 레짐 필터, 최근 골드크로스 5영업일, TOP 10)에서
    그날 추천 목록에 보이지 않았던 이유이며, 보였으면 빈 문자열입니다.
    """
    dates = sorted({d for info in scan_results.values() for d in info["data"]["_close"].index[-days:]})[-days:]
    signals = {day: [] for day in dates}
    for code, info in scan_results.items():
        data = info["data"]
        close, ma5, ma20, ma120 = data["_close"], data["_ma5"], data["_ma20"], data["_ma120"]
        aligned = (ma5 > ma20) & (ma20 > ma120)
        if not aligned.iloc[-days:].any():
            continue
        signal = aligned & (close > fetch_data(code)["고가"].rolling(20).max().shift(1))
        cross = (ma5 > ma20) & (ma5.shift(1) <= ma20.shift(1))
        position = pd.Series(range(len(close)), index=close.index)
        since_cross = position - position.where(cross).ffill()
        slope = (ma20 - ma20.shift(5)) / ma20.shift(5) * 100
        for day in dates:
            if not signal.get(day, False):
                continue
            signals[day].append({
                "date": day, "code": code, "name": info["name"],
                "price": close[day], "current": data["현재가"],
                "state": "정배열 유지" if data["매수신호"] else "매도신호" if data["매도신호"] else "정배열 깨짐",
                "gc_ago": None if pd.isna(since_cross[day]) else int(since_cross[day]),
                "slope": slope[day],
            })

    history = []
    for day in reversed(dates):
        bull = bull_days.get(day)
        rank = 0  # 골드크로스 필터를 통과한 종목 안에서의 순위
        for item in sorted(signals[day], key=lambda s: s["slope"], reverse=True):
            reasons = []
            if bull is not None and not bull:
                reasons.append("약세장")
            if item["gc_ago"] is None:
                reasons.append("크로스 기록 없음")
            elif item["gc_ago"] > DEFAULT_RECENT_GC_DAYS:
                reasons.append(f"크로스 {item['gc_ago']}일 지남")
            else:
                rank += 1
                if rank > 10:
                    reasons.append("10위 밖")
            history.append({**item, "hidden": " · ".join(reasons)})
    return history

def select_history_row(codes: list, names: list):
    """이력 표에서 행을 고르면 아래 상세 차트에 그 종목을 띄움."""
    rows = st.session_state["signal_history_table"]["selection"]["rows"]
    if rows:
        st.session_state.selected_code = codes[rows[0]]
        st.session_state.selected_name = names[rows[0]]

# ════════════════════════════════════════════════════════════════
#  UI 시작
# ════════════════════════════════════════════════════════════════

# ── 타이틀 (높이 줄임) ──────────────────────────────────────────
# 실제 DB에 저장된 최신 기준일을 표시 (접속한 오늘 날짜가 아님 — DB 갱신이
# 늦어지면 "오늘"과 다를 수 있으므로, 화면에 보이는 날짜가 곧 데이터 시점임)
_source_label, _bas_dd, _error = get_etf_universe_status()
_bas_dd_display = f"{_bas_dd[:4]}.{_bas_dd[4:6]}.{_bas_dd[6:]}" if _bas_dd else "-"
st.markdown(
    f"<h3 style='margin-bottom:0'>📈 ETF 추세 추종 대시보드 &nbsp;"
    f"<span style='font-size:0.6em; color:gray; font-weight:normal'>"
    f"기준일 {_bas_dd_display} &nbsp;|&nbsp; MA5 / MA20 / MA120</span></h3>",
    unsafe_allow_html=True
)

# ── 전략 설명 (타이틀 바로 아래) ──────────────────────────────────
_universe = get_etf_universe()
_include_inverse = st.session_state.get("include_inverse", False)
_include_bond    = st.session_state.get("include_bond", False)
_scan_universe = {
    c: n for c, n in _universe.items()
    if not is_excluded(n, include_inverse=_include_inverse, include_bond=_include_bond)
}
_note_parts = []
if _include_inverse:
    _note_parts.append("인버스 포함")
if _include_bond:
    _note_parts.append("채권 포함")
_universe_note = f" ({', '.join(_note_parts)})" if _note_parts else ""
_strategy_caption = f"국내 ETF {len(_scan_universe)}개 ({_source_label}"
_strategy_caption += f", 기준일 {_bas_dd})" if _bas_dd else ")"
_strategy_caption += f"{_universe_note} 중 정배열(5>20>120) + 급경사 상위 10개 (20일 신고가 돌파 시 가산점 🚀)"
st.caption(_strategy_caption)
if _error:
    st.caption(f"⚠️ KRX API 사용 불가 — {_error}")

# ── 소유자 로그인 / 로그아웃 ────────────────────────────────────────
# 게스트: 스크리너·차트만. 소유자: 저장된 보유종목(구글 시트)·AI 사용.
if is_owner():
    _oc1, _oc2 = st.columns([6, 1.4])
    with _oc1:
        st.caption("🔓 소유자 모드 — 저장된 보유종목과 AI 기능을 사용 중입니다.")
    with _oc2:
        if st.button("로그아웃", key="owner_logout_btn", use_container_width=True):
            owner_logout()
            st.rerun()
elif _owner_password():
    with st.expander("🔒 소유자 로그인 (보유종목·AI 기능)"):
        with st.form("owner_login_form", clear_on_submit=True):
            _pw = st.text_input("비밀번호", type="password", label_visibility="collapsed",
                                placeholder="소유자 비밀번호")
            if st.form_submit_button("로그인", use_container_width=True):
                _ok, _msg = try_owner_login(_pw)
                if _ok:
                    st.session_state["is_owner"] = True
                    st.session_state["holdings"] = load_holdings()
                    st.rerun()
                else:
                    st.error(_msg)
else:
    st.caption("🔒 읽기 전용 화면입니다. (소유자 로그인이 설정되지 않음)")

# ── 지표 카드(metric) 글자 크기 조정: 좁은 화면에서 잘리지 않도록 ──
st.markdown("""
<style>
    div[data-testid="stMetric"] {
        background-color: rgba(120, 120, 120, 0.06);
        border-radius: 8px;
        padding: 8px 10px;
    }
    div[data-testid="stMetricValue"] {
        font-size: 1.15rem !important;
        white-space: normal !important;
        overflow-wrap: break-word !important;
        line-height: 1.25 !important;
    }
    div[data-testid="stMetricLabel"] {
        font-size: 0.78rem !important;
        opacity: 0.75;
    }
    div[data-testid="stMetricDelta"] {
        font-size: 0.78rem !important;
    }
    /* TOP10 / 보유종목 카드 행 간 여백 (border=True 컨테이너) */
    div[data-testid="stVerticalBlockBorderWrapper"] {
        margin-bottom: 8px;
    }

    /* ── 태블릿 세로 화면 최적화 (~900px 이하: iPad 세로 등) ──
       ※ "> div >" 로 딱 1단계만 지정해서, 카드 내부(종목명/가격/버튼)의
          중첩된 st.columns 행까지 같이 걸리지 않도록 범위를 좁힘 */
    @media (max-width: 900px) {
        /* 컨트롤 토글 4개를 한 줄에 욱여넣지 않고 2열로 줄바꿈 */
        .st-key-controls_area > div > div[data-testid="stHorizontalBlock"] {
            flex-wrap: wrap !important;
            row-gap: 10px;
        }
        .st-key-controls_area > div > div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] {
            min-width: 46% !important;
            flex: 1 1 46% !important;
        }
        /* TOP10 추천 / 내 보유 종목을 좌우 배치 대신 위아래로 전환 */
        .st-key-main_split > div > div[data-testid="stHorizontalBlock"] {
            flex-direction: column !important;
        }
        .st-key-main_split > div > div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] {
            width: 100% !important;
        }
        /* 카드 안 버튼(📊/🗑️) 터치 영역을 살짝 키움 */
        div[data-testid="stVerticalBlockBorderWrapper"] button {
            min-height: 2.4rem;
        }
    }
</style>
""", unsafe_allow_html=True)

# 세션 상태 초기화
if "holdings" not in st.session_state:
    st.session_state.holdings = load_holdings()
if "selected_code" not in st.session_state:
    st.session_state.selected_code = None
if "selected_name" not in st.session_state:
    st.session_state.selected_name = None
if "include_inverse" not in st.session_state:
    st.session_state.include_inverse = False  # 기본값: 인버스 제외 (하락장 대응용, 필요시 토글로 켬)
if "include_bond" not in st.session_state:
    st.session_state.include_bond = False  # 기본값: 채권/단기채 제외 (백테스트상 승률 22.5%로 전략과 안 맞아 기본 제외, 필요시 토글로 켬)
if "use_regime_filter" not in st.session_state:
    st.session_state.use_regime_filter = True  # 기본값: 켜짐 (장기 백테스트에서 B/GC5 모두 개선 확인, 필요시 토글로 끔)

if get_db_conn() is None:
    st.warning("⚠️ etf_data.db 파일을 찾을 수 없어요. `python krx_data_collector.py` 를 먼저 실행해서 데이터를 수집해주세요. (수집 전까지는 내장 목록으로 임시 동작합니다)")

# ── 컨트롤 영역: 새로고침 + 스캔 대상/필터 토글을 한곳에 모음 ──────────
# key="controls_area" → 태블릿 세로 화면 폭에서 아래 CSS(@media)로 2열 줄바꿈시키기 위한 훅
with st.container(key="controls_area"):
    col_refresh, col_inverse, col_bond, col_breakout, col_regime = st.columns([1, 2, 2, 2.4, 2.2])
    with col_refresh:
        if st.button("🔄 새로고침", use_container_width=True):
            st.cache_data.clear()
            st.rerun()
    with col_inverse:
        st.session_state.include_inverse = st.toggle(
            "🔻 인버스 포함",
            value=st.session_state.include_inverse,
            help="하락장 대응용. 레버리지·2배 상품은 이 토글과 무관하게 항상 제외됩니다. 켜면 1배 인버스 ETF도 추천/검색 대상에 포함됩니다."
        )
    with col_bond:
        st.session_state.include_bond = st.toggle(
            "🏦 채권/단기채 포함",
            value=st.session_state.include_bond,
            help="채권/단기채는 백테스트 결과 추세추종 전략과 궁합이 안 맞아(승률 22.5%) 기본적으로 제외됩니다. 켜면 추천/검색 대상에 포함됩니다."
        )
    with col_breakout:
        require_breakout = st.toggle(
            "🚀 20일 신고가 돌파만",
            value=True,
            key="require_breakout_toggle",
            help="꺼두면 정배열(5>20>120)만 만족해도 목록에 뜹니다. 켜면 그중 20일 신고가를 갱신한 종목만 남깁니다."
        )
    with col_regime:
        st.session_state.use_regime_filter = st.toggle(
            "🌊 시장 레짐 필터",
            value=st.session_state.use_regime_filter,
            help="코스피200(KODEX 200 기준)이 200일선 아래(약세장 레짐)일 때는 신규 매수 추천을 쉽니다. "
                 "장기(2014~) 백테스트 결과 승률·CAGR·MDD·Sharpe가 전부 개선됨을 확인했습니다."
        )

    col_gc1, col_gc2, _ = st.columns([1.6, 2, 4])
    with col_gc1:
        filter_recent_gc = st.checkbox(
            "최근 골드크로스만", value=True, key="filter_recent_gc_toggle",
            help="골드크로스(MA5가 MA20을 상향 돌파)가 발생한 지 얼마 안 된 종목만 보여줍니다"
        )
    with col_gc2:
        recent_days = st.slider(
            "영업일 이내", min_value=1, max_value=20, value=DEFAULT_RECENT_GC_DAYS, key="recent_days_slider",
            disabled=not filter_recent_gc, label_visibility="collapsed" if filter_recent_gc else "visible"
        )

st.divider()

# ── 상단: 좌(추천) / 우(보유종목) ───────────────────────────────
# key="main_split" → 태블릿 세로 화면 폭에서 아래 CSS(@media)로 좌우 배치를 위아래로 전환하기 위한 훅
with st.container(key="main_split"):
    top_left, top_right = st.columns(2)

# ─────────────────────────────────────────────────────
# 좌측: 추세추종 추천 종목
# ─────────────────────────────────────────────────────
with top_left:
    title_col, sort_col = st.columns([3, 2])
    with title_col:
        st.markdown("#### 🟡 추세추종 추천 TOP 10")
    with sort_col:
        sort_option = st.selectbox(
            "정렬 기준", list(SORT_OPTIONS.keys()),
            key="top10_sort_option", label_visibility="collapsed"
        )

    with st.spinner("ETF 전체 스캔 중..."):
        scan_results = scan_all_etfs()

    regime = get_market_regime()
    if regime["is_bull"] is True:
        st.caption(f"🌊 시장 레짐: 강세장 ({regime['benchmark_name']} {regime['cur_price']:,.0f}원 > 200일선 {regime['ma200']:,.0f}원)")
    elif regime["is_bull"] is False:
        st.caption(f"🌊 시장 레짐: 약세장 ({regime['benchmark_name']} {regime['cur_price']:,.0f}원 < 200일선 {regime['ma200']:,.0f}원)")
    else:
        st.caption("🌊 시장 레짐: 판단 불가 (벤치마크 데이터 부족)")

    signal_key = "복합매수신호" if require_breakout else "매수신호"
    regime_blocks_entry = st.session_state.use_regime_filter and regime["is_bull"] is False

    if regime_blocks_entry:
        golden_list = {}
    else:
        golden_list = {
            code: info for code, info in scan_results.items()
            if info["data"][signal_key]
        }
        if filter_recent_gc:
            golden_list = {
                code: info for code, info in golden_list.items()
                if info["data"]["골드크로스경과영업일"] is not None
                and info["data"]["골드크로스경과영업일"] <= recent_days
            }

    if not golden_list:
        if regime_blocks_entry:
            msg = f"🌊 시장 레짐 필터: {regime['benchmark_name']}이 200일선 아래(약세장)라 신규 추천을 쉬고 있습니다."
        else:
            msg = (
                "현재 정배열 + 20일 신고가 돌파를 동시에 만족하는 ETF가 없습니다."
                if require_breakout else
                "현재 매수신호(정배열) 상태인 ETF가 없습니다."
            )
            if filter_recent_gc:
                msg = f"최근 {recent_days}영업일 이내 골드크로스가 발생한 매수신호 ETF가 없습니다."
        st.info(msg)
    else:
        _sort_key, _sort_reverse = SORT_OPTIONS[sort_option]
        sorted_golden = sorted(
            golden_list.items(),
            key=_sort_key,
            reverse=_sort_reverse
        )[:10]

        # 표 헤더
        st.markdown(
            "<div style='display:flex; font-size:0.78rem; opacity:0.6; "
            "padding:2px 10px; margin-bottom:4px;'>"
            "<div style='width:32px;'>#</div>"
            "<div style='flex:2;'>종목명</div>"
            "<div style='flex:1; text-align:right;'>현재가</div>"
            "<div style='flex:1; text-align:right;'>경사</div>"
            "<div style='flex:1; text-align:right;'>예상수익률</div>"
            "<div style='width:56px;'></div>"
            "</div>",
            unsafe_allow_html=True
        )

        # 고정 높이 컨테이너 (약 5개 표시, 나머지 스크롤)
        with st.container(height=300):
            for rank, (code, info) in enumerate(sorted_golden, 1):
                name  = info["name"]
                data  = info["data"]
                ret   = data["기대수익률"]
                slope = data["추세경사"]
                ret_str = f"{ret:+.2f}%" if ret is not None else "-"

                with st.container(border=True):
                    row_c1, row_c2, row_c3 = st.columns([5.2, 2.6, 0.9])
                    with row_c1:
                        gc_ago = data["골드크로스경과영업일"]
                        gc_ago_str = f" · 크로스 {gc_ago}영업일 전" if gc_ago is not None else ""
                        badge_html = "&nbsp;" + breakout_badge() if data["20일신고가돌파"] else ""
                        st.markdown(
                            f"<div><b>#{rank} {name}</b>{badge_html}"
                            f"<div style='font-size:0.75rem; opacity:0.65; margin-top:2px;'>"
                            f"{data['추세']}{gc_ago_str}</div></div>",
                            unsafe_allow_html=True
                        )
                    with row_c2:
                        st.markdown(
                            f"<div style='text-align:right; font-size:0.85rem;'>"
                            f"{data['현재가']:,.0f}원<br>"
                            f"<span style='opacity:0.65;'>경사 {slope:+.2f}% · {ret_str}</span>"
                            f"</div>",
                            unsafe_allow_html=True
                        )
                    with row_c3:
                        if st.button("📊", key=f"rec_{code}", help="차트 보기", use_container_width=True):
                            st.session_state.selected_code = code
                            st.session_state.selected_name = name

        if st.button("🤖 AI 시장 브리핑 보기", key="ai_summary_btn", use_container_width=True,
                     disabled=not is_owner(), help=None if is_owner() else "소유자 로그인 후 사용할 수 있습니다"):
            with st.spinner("AI가 오늘의 추천 종목을 분석하고 있어요..."):
                summary_text = call_gemini(build_summary_prompt(sorted_golden), use_search=True)
            st.session_state.ai_summary_text = summary_text

        if st.session_state.get("ai_summary_text"):
            st.info(st.session_state.ai_summary_text)

# ─────────────────────────────────────────────────────
# 우측: 내 보유 종목
# ─────────────────────────────────────────────────────
with top_right:
    st.markdown("#### 💼 내 보유 종목")

    @st.fragment
    def render_holdings_section():
        # 종목 추가 폼 (접힘 상태로 기본 표시)
        with st.expander("➕ 보유 종목 추가", expanded=len(st.session_state.holdings) == 0):
            col1, col2 = st.columns(2)
            with col1:
                h_keyword = st.text_input("종목 검색", placeholder="예: TIGER 200", key="holding_search")
            with col2:
                h_code_direct = st.text_input("또는 종목코드 직접입력", placeholder="예: 102110", key="holding_code_direct")

            chosen_code = None
            chosen_name = None

            if h_keyword:
                sr = search_etf(h_keyword)
                if sr:
                    sel = st.selectbox("검색 결과 선택", list(sr.keys()), key="holding_select")
                    chosen_name, chosen_code = sr[sel]
                else:
                    st.warning("검색 결과가 없습니다. 종목코드로 직접 입력해주세요.")

            if h_code_direct.strip():
                code = h_code_direct.strip().upper()
                if len(code) >= 5 and len(code) <= 7 and code.isalnum():
                    chosen_code = code
                    chosen_name = get_etf_universe().get(code, f"종목_{code}")
                else:
                    st.error("종목코드는 5~7자리 숫자/영문 조합이어야 합니다.")

            buy_price_input = st.number_input("매수가격 (원)", min_value=0.0, step=100.0, format="%.0f")

            if st.button("✅ 추가", use_container_width=True):
                if chosen_code and buy_price_input > 0:
                    st.session_state.holdings[chosen_code] = {
                        "name": chosen_name,
                        "buy_price": buy_price_input,
                        "buy_date": datetime.now().strftime("%Y-%m-%d")
                    }
                    if save_holdings(st.session_state.holdings) is False:
                        st.warning(SAVE_BLOCKED_MSG)
                    else:
                        st.success(f"[{chosen_name}] {buy_price_input:,.0f}원으로 추가됨!")
                        st.rerun(scope="fragment")  # 이 섹션만 새로고침 (좌측 추천 목록은 그대로 유지)
                elif not chosen_code:
                    st.error("종목을 검색하거나 코드를 입력해주세요.")
                else:
                    st.error("매수가격을 입력해주세요.")

        if not is_owner():
            st.caption("🔒 체험 모드: 여기에 입력한 보유종목은 이 화면에서만 임시로 유지되며 저장되지 않습니다. "
                       "저장된 내 보유종목은 소유자 로그인 후에 표시됩니다.")
        if st.session_state.get("holdings_blocked_notice"):
            st.warning(SAVE_BLOCKED_MSG)

        # 보유 종목 리스트 (고정 높이 + 스크롤)
        if not st.session_state.holdings:
            st.info("아직 등록된 보유 종목이 없습니다.")
        else:
            rt_prices = get_realtime_prices(tuple(st.session_state.holdings.keys()))
            with st.container(height=300):
                for code, h in list(st.session_state.holdings.items()):
                    name      = h["name"]
                    buy_price = h["buy_price"]

                    df   = fetch_data(code)
                    data = calc_signals(df)

                    with st.container(border=True):
                        row_col1, row_col2, row_col3 = st.columns([4.4, 0.8, 0.8])
                        with row_col1:
                            if data is None:
                                st.markdown(
                                    f"<div>⚠️ {name} "
                                    f"<span style='opacity:0.6; font-size:0.8rem;'>(데이터 부족)</span></div>",
                                    unsafe_allow_html=True
                                )
                            else:
                                rt = rt_prices.get(code)
                                is_realtime = rt is not None and rt["현재가"] is not None
                                cur_price  = rt["현재가"] if is_realtime else data["현재가"]
                                price_tag  = "" if is_realtime else " (전일종가)"
                                profit_pct = (cur_price - buy_price) / buy_price * 100
                                profit_color = "#c0392b" if profit_pct < 0 else "#0a7d2c"
                                profit_icon  = "🔺" if profit_pct >= 0 else "🔻"

                                exit_status = calc_exit_status(data, buy_price, cur_price)

                                st.markdown(
                                    f"<div><b>{name}</b>  "
                                    f"{signal_badge(data['신호'])}  "
                                    f"{stop_loss_badge(exit_status['청산신호'])}"
                                    f"<div style='font-size:0.85rem; margin-top:4px;'>"
                                    f"현재 {cur_price:,.0f}원{price_tag} &nbsp;·&nbsp; "
                                    f"<span style='color:{profit_color};'>{profit_icon} {profit_pct:+.2f}%</span>"
                                    f"</div></div>",
                                    unsafe_allow_html=True
                                )
                        with row_col2:
                            if st.button("📊", key=f"hold_{code}", help="차트 보기", use_container_width=True):
                                st.session_state.selected_code = code
                                st.session_state.selected_name = name
                                st.rerun()  # 차트 영역(fragment 바깥)을 갱신하려면 전체 새로고침 필요
                        with row_col3:
                            if st.button("🗑️", key=f"del_hold_{code}"):
                                del st.session_state.holdings[code]
                                if save_holdings(st.session_state.holdings) is False:
                                    st.session_state["holdings_blocked_notice"] = True
                                st.rerun(scope="fragment")  # 이 섹션만 새로고침 (좌측 추천 목록은 다시 안 돌음)

    render_holdings_section()

# ── 최근 신호 이력 (목록에 안 뜬 신호까지) ──────────────────────
history = build_signal_history(scan_results, get_bull_days())
hidden_count = sum(1 for item in history if item["hidden"])
with st.expander(f"🕘 최근 {HISTORY_DAYS}영업일 신호 이력 — {len(history)}건 (기본 설정에서 안 보인 것 {hidden_count}건)"):
    st.caption(
        "신호 = 정배열 + 20일 신고가 돌파 (위 '돌파만' 토글과 무관). "
        "'기본 설정에서'는 시장 레짐 필터와 '최근 골드크로스 5영업일'을 켠 화면 기준입니다. "
        "지난 신호는 매수 추천이 아니며, 행을 선택하면 아래에 차트가 표시됩니다."
    )
    if not history:
        st.info(f"최근 {HISTORY_DAYS}영업일 동안 신호가 없었습니다.")
    else:
        st.dataframe(
            pd.DataFrame([{
                "신호일": item["date"].strftime("%m/%d"),
                "종목명": item["name"],
                "신호일 종가": item["price"],
                "현재가": item["current"],
                "지금 상태": item["state"],
                "크로스 후(일)": item["gc_ago"],
                "기본 설정에서": item["hidden"] or "✅ 목록에 표시",
            } for item in history]),
            hide_index=True,
            width="stretch",
            column_config={
                "신호일 종가": st.column_config.NumberColumn(format="localized"),
                "현재가": st.column_config.NumberColumn(format="localized"),
            },
            key="signal_history_table",
            selection_mode="single-row",
            on_select=partial(select_history_row,
                              [item["code"] for item in history], [item["name"] for item in history]),
        )

st.divider()

# ── 하단: 선택한 종목의 상세 차트 ───────────────────────────────
st.markdown("#### 📊 종목 상세 차트")

if st.session_state.selected_code is None:
    st.info("👆 위에서 추천 종목이나 보유 종목을 클릭하면 여기에 차트가 표시됩니다.")
else:
    code = st.session_state.selected_code
    name = st.session_state.selected_name

    df   = fetch_data(code)
    data = calc_signals(df)

    if data is None:
        st.error(f"{name} ({code}) 데이터가 부족합니다. (상장 후 120거래일 이상 필요)")
    else:
        buy_price = None
        if code in st.session_state.holdings:
            buy_price = st.session_state.holdings[code]["buy_price"]

        ret     = data["기대수익률"]
        days    = data["보유일수"]
        ret_str = f"{ret:+.2f}% ({days}일 보유)" if ret is not None else "골드크로스 없음"

        exit_status = None
        if buy_price is not None:
            rt = get_realtime_prices((code,)).get(code)
            is_realtime  = rt is not None and rt["현재가"] is not None
            cur_price    = rt["현재가"] if is_realtime else data["현재가"]
            price_label  = "현재가" if is_realtime else "현재가 (전일종가)"
            delta_val    = rt["전일대비"] if is_realtime else data["전일대비"]
            delta_rt     = rt["전일대비율"] if is_realtime else data["전일대비율"]

            my_profit    = (cur_price - buy_price) / buy_price * 100
            profit_color = "#c0392b" if my_profit < 0 else "#0a7d2c"
            delta_color  = "#c0392b" if (delta_val or 0) < 0 else "#0a7d2c"

            exit_status = calc_exit_status(data, buy_price, cur_price)

            cards = [
                metric_card(price_label, f"{cur_price:,.0f}원",
                            f"{delta_val:+,.0f} ({delta_rt:+.2f}%)" if delta_val is not None and delta_rt is not None else None,
                            delta_color),
                metric_card("내 매수가", f"{buy_price:,.0f}원"),
                metric_card("내 수익률", f"{my_profit:+.2f}%", sub_color=profit_color),
                metric_card("손절 기준가", f"{exit_status['고정손절가']:,.0f}원", sub="매수가 대비 -5%"),
                metric_card("손절 여부", stop_loss_badge(exit_status["청산신호"])),
                metric_card("매매신호", signal_badge(data["신호"])),
            ]
            st.markdown(metric_grid(cards), unsafe_allow_html=True)
        else:
            delta_color = "#c0392b" if data["전일대비"] < 0 else "#0a7d2c"
            cards = [
                metric_card("현재가", f"{data['현재가']:,.0f}원",
                            f"{data['전일대비']:+,.0f} ({data['전일대비율']:+.2f}%)", delta_color),
                metric_card("신호", signal_badge(data["신호"])),
                metric_card("추세", data["추세"]),
                metric_card("골드크로스 수익률", ret_str),
            ]
            st.markdown(metric_grid(cards), unsafe_allow_html=True)

        fig = make_chart(name, code, data, buy_price=buy_price, exit_status=exit_status)
        st.pyplot(fig)
        plt.close(fig)

        st.divider()
        if st.button("🤖 AI 애널리스트 의견 보기", key=f"ai_single_{code}", use_container_width=True,
                     disabled=not is_owner(), help=None if is_owner() else "소유자 로그인 후 사용할 수 있습니다"):
            with st.spinner(f"AI가 {name} 종목을 분석하고 있어요..."):
                prompt = build_single_stock_prompt(name, code, data, buy_price=buy_price, exit_status=exit_status)
                comment_text = call_gemini(prompt)
            st.session_state[f"ai_comment_{code}"] = comment_text

        if st.session_state.get(f"ai_comment_{code}"):
            st.info(st.session_state[f"ai_comment_{code}"])