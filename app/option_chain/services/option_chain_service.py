"""
Option Chain Engine Service (Rebuilt on Scrip Master + SFeedWebSocket Depth).
Supports all NSE F&O (OPTIDX/OPTSTK), BSE F&O (IO), and MCX F&O (OPTFUT) underlyings
and all active contract expiries with live SFeedWebSocket depth (ltp, bid, ask, vol, oi).
"""

from datetime import datetime, timezone
import csv
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from app.broker.services.subscription_manager import subscription_manager
from app.broker.services.websocket_supervisor import ws_supervisor
from app.core.exceptions import ApplicationException
from app.logging.logger import get_logger
from app.market_watch.services.price_engine import price_engine
from app.option_chain.models.chain import (
    ExpiryInfo,
    OptionChainSnapshot,
    OptionContractQuote,
    OptionStrikeRow,
)
from app.option_chain.models.underlying import StrikeFilterPreset, UnderlyingSpecification
from app.option_chain.services.underlying_service import UnderlyingService, underlying_service

logger = get_logger(__name__)

_MON_STR = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_MONTH_MAP = {
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6,
    "7": 7, "8": 8, "9": 9, "O": 10, "N": 11, "D": 12,
}


class OptionChainService:
    """
    Coordinates Scrip Master contract lookup, ATM/window slicing, PCR analytics,
    and live SFeedWebSocket depth streaming (ltp, best_bid, best_ask, volume, oi).
    """

    def __init__(
        self,
        underlying_svc: Optional[UnderlyingService] = None,
        pe: Any = None,
        sub_mgr: Any = None,
    ) -> None:
        self.underlying_svc = underlying_svc or underlying_service
        self.price_engine = pe or price_engine
        self.sub_manager = sub_mgr or subscription_manager
        self._neo_client = None
        self._lock = threading.Lock()

        # symbol -> {segment, is_index, lot_size, expiries: [YYYY-MM-DD], map: {exp_str: {strike: {CE:{}, PE:{}}}}, nearest_fut}
        self._contracts: Dict[str, Dict[str, Any]] = {}
        self._loaded_scrip_dir: Optional[str] = None

        # Track active SFeed depth subscriptions to cleanly unsubscribe stale tokens
        self._active_depth_tokens: Set[Tuple[str, str]] = set()
        self._rest_warmup_ts: Dict[str, float] = {}

    def _get_neo_client(self):
        """Return authenticated Kotak Neo API client if available."""
        if self._neo_client is not None:
            return self._neo_client
        try:
            from app.broker.adapters.kotak_adapter import kotak_adapter
            if kotak_adapter.client is not None and kotak_adapter.is_authenticated():
                self._neo_client = kotak_adapter.client
                return self._neo_client
        except Exception:
            pass
        return None

    def _find_latest_scrip_dir(self) -> Optional[Path]:
        """Locate the most recent scrip_master date folder containing nse_fo.csv, bse_fo.csv, or mcx_fo.csv."""
        base = Path(os.getenv("DATA_DIR", "data")) / "scrip_master"
        if not base.exists():
            return None
        dirs = sorted([d for d in base.iterdir() if d.is_dir()], key=lambda p: p.name, reverse=True)
        for d in dirs:
            if (d / "nse_fo.csv").exists() or (d / "mcx_fo.csv").exists() or (d / "bse_fo.csv").exists():
                return d
        return None

    def _ensure_contracts_loaded(self) -> None:
        """Load all NSE F&O, BSE F&O, and MCX F&O option contracts & expiries from latest Scrip Master CSVs."""
        scrip_dir = self._find_latest_scrip_dir()
        if scrip_dir is None:
            return
        dir_str = str(scrip_dir)
        with self._lock:
            if self._loaded_scrip_dir == dir_str and self._contracts:
                return

        today = datetime.now().date()
        contracts: Dict[str, Dict[str, Any]] = {}

        # 1. NSE F&O (nse_fo.csv): OPTIDX & OPTSTK
        nse_fo = scrip_dir / "nse_fo.csv"
        if nse_fo.exists():
            with open(nse_fo, mode="r", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    inst_type = (row.get("pInstType") or "").strip()
                    if inst_type not in ("OPTIDX", "OPTSTK"):
                        continue
                    sym_name = (row.get("pSymbolName") or "").strip().upper()
                    opt_type = (row.get("pOptionType") or "").strip().upper()
                    if not sym_name or opt_type not in ("CE", "PE"):
                        continue
                    stk_raw = (row.get("dStrikePrice;") or "").strip()
                    trd_sym = (row.get("pTrdSymbol") or "").strip()
                    tok = (row.get("pSymbol") or "").strip()
                    if not stk_raw or not trd_sym or not tok:
                        continue

                    try:
                        strike = round(float(stk_raw) / 100.0, 2)
                        lot_raw = (row.get("lLotSize") or "1").strip()
                        lot = int(float(lot_raw)) if lot_raw and int(float(lot_raw)) > 0 else 1
                        oi_raw = (row.get("dOpenInterest ") or "0").strip()
                        oi = int(float(oi_raw)) if oi_raw else 0
                    except (ValueError, TypeError):
                        continue

                    exp_date = None
                    if sym_name == "NIFTY":
                        m1 = re.match(r"^NIFTY(\d{2})([1-9OND])(\d{2})", trd_sym)
                        if m1:
                            yr = int(m1.group(1)) + 2000
                            mo = _MONTH_MAP.get(m1.group(2))
                            dy = int(m1.group(3))
                            if mo:
                                try:
                                    exp_date = datetime(yr, mo, dy).date()
                                except ValueError:
                                    exp_date = None
                    if exp_date is None:
                        m2 = re.match(r"^[A-Z0-9_\-&]+?(\d{2})([A-Z]{3})", trd_sym)
                        exp_ts = (row.get("pExpiryDate") or "").strip()
                        if m2 and exp_ts:
                            yr = int(m2.group(1)) + 2000
                            mo = _MON_STR.get(m2.group(2))
                            if mo:
                                try:
                                    dt = datetime.fromtimestamp(float(exp_ts))
                                    exp_date = datetime(yr, mo, dt.day).date()
                                except Exception:
                                    exp_date = None

                    if exp_date and exp_date >= today:
                        entry = contracts.setdefault(
                            sym_name,
                            {
                                "segment": "nse_fo",
                                "is_index": (inst_type == "OPTIDX"),
                                "lot_size": lot,
                                "by_date": {},
                                "futures": [],
                            },
                        )
                        exp_map = entry["by_date"].setdefault(exp_date, {})
                        stk_map = exp_map.setdefault(strike, {})
                        stk_map[opt_type] = {"token": tok, "symbol": trd_sym, "lot_size": lot, "oi": oi}

        # 2. BSE F&O (bse_fo.csv): SENSEX / BANKEX (IO options + IF futures)
        bse_fo = scrip_dir / "bse_fo.csv"
        if bse_fo.exists():
            with open(bse_fo, mode="r", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    inst_type = (row.get("pInstType") or "").strip()
                    sym_name = (row.get("pSymbolName") or "").strip().upper()
                    trd_sym = (row.get("pTrdSymbol") or "").strip()
                    tok = (row.get("pSymbol") or "").strip()
                    exp_ts = (row.get("pExpiryDate") or row.get("lExpiryDate ") or "").strip()
                    if not sym_name or not trd_sym or not tok or not exp_ts:
                        continue

                    try:
                        exp_date = datetime.fromtimestamp(float(exp_ts), tz=timezone.utc).date()
                    except Exception:
                        continue
                    if exp_date < today:
                        continue

                    if inst_type == "IF":
                        entry = contracts.setdefault(
                            sym_name,
                            {"segment": "bse_fo", "is_index": True, "lot_size": 20, "by_date": {}, "futures": []},
                        )
                        entry["futures"].append((exp_date, tok, trd_sym))
                        continue

                    if inst_type != "IO":
                        continue
                    opt_type = (row.get("pOptionType") or "").strip().upper()
                    if opt_type not in ("CE", "PE"):
                        continue
                    stk_raw = (row.get("dStrikePrice;") or "").strip()
                    if not stk_raw:
                        continue
                    try:
                        strike = round(float(stk_raw) / 100.0, 2)
                        lot_raw = (row.get("lLotSize") or "20").strip()
                        lot = int(float(lot_raw)) if lot_raw and int(float(lot_raw)) > 0 else 20
                        oi_raw = (row.get("dOpenInterest ") or "0").strip()
                        oi = int(float(oi_raw)) if oi_raw else 0
                    except (ValueError, TypeError):
                        continue

                    entry = contracts.setdefault(
                        sym_name,
                        {"segment": "bse_fo", "is_index": True, "lot_size": lot, "by_date": {}, "futures": []},
                    )
                    entry["lot_size"] = lot
                    exp_map = entry["by_date"].setdefault(exp_date, {})
                    stk_map = exp_map.setdefault(strike, {})
                    stk_map[opt_type] = {"token": tok, "symbol": trd_sym, "lot_size": lot, "oi": oi}

        # 3. MCX F&O (mcx_fo.csv): OPTFUT options + FUTCOM futures
        mcx_fo = scrip_dir / "mcx_fo.csv"
        if mcx_fo.exists():
            with open(mcx_fo, mode="r", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    inst_type = (row.get("pInstType") or "").strip()
                    if inst_type not in ("OPTFUT", "FUTCOM"):
                        continue
                    sym_name = (row.get("pSymbolName") or "").strip().upper()
                    trd_sym = (row.get("pTrdSymbol") or "").strip()
                    tok = (row.get("pSymbol") or "").strip()
                    exp_ts = (row.get("pExpiryDate") or "").strip()
                    if not sym_name or not trd_sym or not tok or not exp_ts:
                        continue

                    try:
                        exp_date = datetime.fromtimestamp(float(exp_ts), tz=timezone.utc).date()
                    except Exception:
                        continue
                    if exp_date < today:
                        continue

                    if inst_type == "FUTCOM":
                        entry = contracts.setdefault(
                            sym_name,
                            {"segment": "mcx_fo", "is_index": False, "lot_size": 1, "by_date": {}, "futures": []},
                        )
                        entry["futures"].append((exp_date, tok, trd_sym))
                        continue

                    opt_type = (row.get("pOptionType") or "").strip().upper()
                    if opt_type not in ("CE", "PE"):
                        continue
                    stk_raw = (row.get("dStrikePrice;") or "").strip()
                    if not stk_raw:
                        continue
                    try:
                        strike = round(float(stk_raw) / 100.0, 2)
                        lot_raw = (row.get("lLotSize") or "1").strip()
                        lot = int(float(lot_raw)) if lot_raw and int(float(lot_raw)) > 0 else 1
                        oi_raw = (row.get("dOpenInterest ") or "0").strip()
                        oi = int(float(oi_raw)) if oi_raw else 0
                    except (ValueError, TypeError):
                        continue

                    entry = contracts.setdefault(
                        sym_name,
                        {"segment": "mcx_fo", "is_index": False, "lot_size": lot, "by_date": {}, "futures": []},
                    )
                    entry["lot_size"] = lot
                    exp_map = entry["by_date"].setdefault(exp_date, {})
                    stk_map = exp_map.setdefault(strike, {})
                    stk_map[opt_type] = {"token": tok, "symbol": trd_sym, "lot_size": lot, "oi": oi}

        # Normalize ALL active expiries chronologically (drop symbols with zero option expiries)
        final_contracts: Dict[str, Dict[str, Any]] = {}
        for sym, entry in contracts.items():
            dates = sorted(entry["by_date"].keys())
            if not dates:
                continue
            entry["expiries"] = [d.strftime("%Y-%m-%d") for d in dates]
            entry["map"] = {d.strftime("%Y-%m-%d"): entry["by_date"][d] for d in dates}
            del entry["by_date"]
            futs = sorted(entry["futures"], key=lambda x: x[0])
            entry["nearest_fut"] = {"token": futs[0][1], "symbol": futs[0][2]} if futs else None
            del entry["futures"]
            final_contracts[sym] = entry

        with self._lock:
            self._contracts = final_contracts
            self._loaded_scrip_dir = dir_str

        logger.info(
            f"Loaded Option Chain Scrip Master for {len(final_contracts)} underlyings from {dir_str}",
            event="OC_SCRIPS_LOADED",
        )

    def get_expiries(self, symbol: str) -> List[ExpiryInfo]:
        """Return all active contract expiries for the requested symbol."""
        sym = symbol.upper().strip()
        self._ensure_contracts_loaded()
        entry = self._contracts.get(sym)
        if not entry or not entry.get("expiries"):
            raise ApplicationException(
                message=f"No active expiries found in Scrip Master for {sym}.",
                error_code="NO_EXPIRIES_FOUND",
                status_code=404,
            )

        now = datetime.now(timezone.utc)
        expiries: List[ExpiryInfo] = []
        for idx, exp_str in enumerate(entry["expiries"]):
            dt = datetime.strptime(exp_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            delta_days = max(0, math.ceil((dt - now).total_seconds() / 86400.0))
            is_monthly = (entry["segment"] == "mcx_fo") or (idx == len(entry["expiries"]) - 1)
            label_tag = "Weekly" if (entry["is_index"] and idx < len(entry["expiries"]) - 1) else "Monthly"
            expiries.append(
                ExpiryInfo(
                    expiry_date=exp_str,
                    display_label=f"{dt.strftime('%d-%b-%Y')} ({label_tag})",
                    days_to_expiry=delta_days,
                    is_current_weekly=(idx == 0),
                    is_monthly=is_monthly,
                    trading_symbol_token=dt.strftime("%d%b").upper(),
                )
            )
        return expiries

    def _resolve_spot_price(
        self, sym: str, entry: Dict[str, Any], spec: UnderlyingSpecification
    ) -> Tuple[float, float, float]:
        """Resolve live Spot / Future reference LTP, change, and % change."""
        seg = entry["segment"]

        # 1. MCX Commodities: use nearest active Futures contract
        if seg == "mcx_fo":
            fut = entry.get("nearest_fut")
            if fut:
                tok = fut["token"]
                tl = self.price_engine.get_touchline("mcx_fo", tok)
                if not tl or tl.ltp <= 0:
                    ws_supervisor.subscribe_live_tokens(
                        [{"instrument_token": tok, "exchange_segment": "mcx_fo"}], is_depth=False
                    )
                    self._warmup_rest_quotes([{"instrument_token": tok, "exchange_segment": "mcx_fo"}], "mcx_fo")
                    tl = self.price_engine.get_touchline("mcx_fo", tok)
                if tl and tl.ltp > 0:
                    return float(tl.ltp), float(tl.net_change), float(tl.percent_change)
            return 0.0, 0.0, 0.0

        # 2. NSE / BSE Indices or Cash Equities
        spot_seg = spec.exchange_segment or ("bse_cm" if seg == "bse_fo" else "nse_cm")
        spot_tok = spec.spot_instrument_token
        if spot_tok:
            tl = self.price_engine.get_touchline(spot_seg, spot_tok)
            if tl and tl.ltp > 0:
                return float(tl.ltp), float(tl.net_change), float(tl.percent_change)
            if not spec.is_index:
                ws_supervisor.subscribe_live_tokens(
                    [{"instrument_token": spot_tok, "exchange_segment": spot_seg}], is_depth=False
                )
                self._warmup_rest_quotes([{"instrument_token": spot_tok, "exchange_segment": spot_seg}], spot_seg)
                tl = self.price_engine.get_touchline(spot_seg, spot_tok)
                if tl and tl.ltp > 0:
                    return float(tl.ltp), float(tl.net_change), float(tl.percent_change)

        spot_ltp = self.underlying_svc.get_spot_ltp(sym)
        if spot_ltp > 0:
            return float(spot_ltp), 0.0, 0.0

        # 3. Fallback to nearest future (e.g. BANKEX / index if cash tick missing)
        fut = entry.get("nearest_fut")
        if fut:
            tok = fut["token"]
            tl = self.price_engine.get_touchline(seg, tok)
            if not tl or tl.ltp <= 0:
                self._warmup_rest_quotes([{"instrument_token": tok, "exchange_segment": seg}], seg)
                tl = self.price_engine.get_touchline(seg, tok)
            if tl and tl.ltp > 0:
                return float(tl.ltp), float(tl.net_change), float(tl.percent_change)
        return 0.0, 0.0, 0.0

    def _warmup_rest_quotes(self, items: List[Dict[str, str]], seg: str) -> None:
        """One-time REST client.quotes() fallback for tokens without WebSocket ticks yet (throttled 15s)."""
        client = self._get_neo_client()
        if not client or not items:
            return

        now = time.time()
        to_fetch = []
        for it in items:
            tok = it["instrument_token"]
            if now - self._rest_warmup_ts.get(tok, 0.0) > 15.0:
                self._rest_warmup_ts[tok] = now
                to_fetch.append(it)
        if not to_fetch:
            return

        try:
            for i in range(0, len(to_fetch), 25):
                batch = to_fetch[i: i + 25]
                resp = client.quotes(instrument_tokens=batch, quote_type="all")
                rows = resp if isinstance(resp, list) else (resp.get("data", []) if isinstance(resp, dict) else [])
                for r in rows:
                    tok = str(r.get("exchange_token") or r.get("instrument_token") or r.get("tk") or "").strip()
                    ltp = float(r.get("ltp") or r.get("lp") or 0.0)
                    ohlc = r.get("ohlc") or {}
                    close_px = float(ohlc.get("close") or r.get("c") or ltp)
                    vol = int(float(r.get("last_volume") or r.get("v") or r.get("volume") or 0))
                    oi = int(float(r.get("open_interest") or r.get("oi") or 0))
                    depth = r.get("depth") or {}
                    buys = depth.get("buy") or []
                    sells = depth.get("sell") or []
                    bp = float(buys[0].get("price") or 0.0) if buys else 0.0
                    bq = int(float(buys[0].get("quantity") or 0)) if buys else 0
                    ap = float(sells[0].get("price") or 0.0) if sells else 0.0
                    aq = int(float(sells[0].get("quantity") or 0)) if sells else 0
                    if tok and (ltp > 0 or bp > 0 or ap > 0):
                        self.price_engine.ingest_tick({
                            "instrument_token": tok,
                            "exchange_segment": seg,
                            "ltp": ltp,
                            "close": close_px,
                            "volume": vol,
                            "open_interest": oi,
                            "bid": bp,
                            "bid_qty": bq,
                            "ask": ap,
                            "ask_qty": aq,
                        })
        except Exception as e:
            logger.debug(f"REST option warmup failed: {e}")

    def _get_or_build_spec(self, sym: str, entry: Dict[str, Any], strikes: List[float]) -> UnderlyingSpecification:
        """Return UnderlyingSpecification from UnderlyingService or synthesize dynamically from Scrip Master."""
        spec = self.underlying_svc.get_underlying(sym)
        if spec:
            return spec
        step = 50.0
        if len(strikes) >= 2:
            diffs = [round(strikes[i + 1] - strikes[i], 2) for i in range(len(strikes) - 1) if strikes[i + 1] > strikes[i]]
            if diffs:
                step = min(diffs)
        seg = entry["segment"]
        return UnderlyingSpecification(
            symbol=sym,
            display_name=sym,
            exchange_segment="bse_cm" if seg == "bse_fo" else ("mcx_fo" if seg == "mcx_fo" else "nse_cm"),
            derivatives_segment=seg,
            spot_instrument_token="",
            spot_index_name=sym if entry["is_index"] else None,
            strike_step=step,
            lot_size=entry.get("lot_size", 1),
            tick_size=0.05,
            is_index=entry["is_index"],
        )

    def get_option_chain(
        self,
        symbol: str,
        expiry: Optional[str] = None,
        preset: Any = StrikeFilterPreset.ATM_10,
    ) -> OptionChainSnapshot:
        """Build symmetrical Call & Put strike matrix using Scrip Master contracts and live SFeedWebSocket depth."""
        sym = symbol.upper().strip()
        filter_preset = (
            preset if isinstance(preset, StrikeFilterPreset) else StrikeFilterPreset.from_value(preset)
        )
        window = filter_preset.window_size

        expiries = self.get_expiries(sym)
        active_expiry = expiry if expiry else expiries[0].expiry_date
        expiry_info = next((e for e in expiries if e.expiry_date == active_expiry), expiries[0])
        active_expiry = expiry_info.expiry_date

        entry = self._contracts[sym]
        seg = entry["segment"]
        stk_map: Dict[float, Dict[str, Any]] = entry["map"].get(active_expiry, {})
        all_strikes = sorted(stk_map.keys())
        if not all_strikes:
            raise ApplicationException(
                message=f"No strikes found for {sym} {active_expiry}",
                error_code="NO_STRIKES_FOUND",
                status_code=404,
            )

        spec = self._get_or_build_spec(sym, entry, all_strikes)
        live_spot, spot_chg, spot_chg_pct = self._resolve_spot_price(sym, entry, spec)
        atm_strike = (
            min(all_strikes, key=lambda k: abs(k - live_spot))
            if live_spot > 0
            else all_strikes[len(all_strikes) // 2]
        )

        if filter_preset == StrikeFilterPreset.ALL:
            selected_ks = all_strikes
        else:
            idx = all_strikes.index(atm_strike)
            selected_ks = all_strikes[max(0, idx - window): min(len(all_strikes), idx + window + 1)]

        # Optional one-time REST warm-up for visible tokens missing cached ticks
        missing_rest = []
        for k in selected_ks:
            pair = stk_map.get(k, {})
            for side in ("CE", "PE"):
                meta = pair.get(side)
                if meta:
                    tl = self.price_engine.get_touchline(seg, meta["token"])
                    if tl is None or (tl.ltp <= 0 and tl.bid <= 0 and tl.ask <= 0):
                        missing_rest.append({"instrument_token": meta["token"], "exchange_segment": seg})
        if missing_rest and len(missing_rest) <= 100:
            self._warmup_rest_quotes(missing_rest, seg)

        oi_broadcast_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        strike_rows: List[OptionStrikeRow] = []
        total_call_oi = 0
        total_put_oi = 0
        total_call_vol = 0
        total_put_vol = 0
        parsed_calls: List[OptionContractQuote] = []
        parsed_puts: List[OptionContractQuote] = []

        for k in selected_ks:
            is_atm = (k == atm_strike)
            dist = k - live_spot if live_spot > 0 else 0.0
            pair = stk_map.get(k, {})
            call_quote = None
            put_quote = None

            c_meta = pair.get("CE")
            if c_meta:
                tl = self.price_engine.get_touchline(seg, c_meta["token"])
                c_ltp = float(tl.ltp) if tl else 0.0
                c_chg = float(tl.net_change) if tl else 0.0
                c_pct = float(tl.percent_change) if tl else 0.0
                c_bid = float(tl.bid) if tl else 0.0
                c_bq = int(tl.bid_qty) if tl else 0
                c_ask = float(tl.ask) if tl else 0.0
                c_aq = int(tl.ask_qty) if tl else 0
                c_vol = int(tl.volume) if tl else 0
                c_oi = int(tl.open_interest) if (tl and tl.open_interest > 0) else int(c_meta["oi"])
                lot_sz = int(c_meta["lot_size"])

                call_quote = OptionContractQuote(
                    trading_symbol=c_meta["symbol"],
                    instrument_token=c_meta["token"],
                    exchange_segment=seg,
                    option_type="CE",
                    strike_price=k,
                    expiry_date=active_expiry,
                    ltp=c_ltp,
                    price_change=round(c_chg, 2),
                    percent_change=round(c_pct, 2),
                    bid_price=c_bid,
                    bid_quantity=c_bq,
                    ask_price=c_ask,
                    ask_quantity=c_aq,
                    open_interest=c_oi,
                    change_in_oi=0,
                    percent_change_in_oi=0.0,
                    volume=c_vol,
                    total_traded_value=round(c_vol * c_ltp * lot_sz, 2),
                    oi_source_timestamp=oi_broadcast_time,
                    moneyness="ATM" if is_atm else ("ITM" if (live_spot > 0 and k < live_spot) else "OTM"),
                    intrinsic_value=max(0.0, live_spot - k) if live_spot > 0 else 0.0,
                )
                total_call_oi += c_oi
                total_call_vol += c_vol
                parsed_calls.append(call_quote)

            p_meta = pair.get("PE")
            if p_meta:
                tl = self.price_engine.get_touchline(seg, p_meta["token"])
                p_ltp = float(tl.ltp) if tl else 0.0
                p_chg = float(tl.net_change) if tl else 0.0
                p_pct = float(tl.percent_change) if tl else 0.0
                p_bid = float(tl.bid) if tl else 0.0
                p_bq = int(tl.bid_qty) if tl else 0
                p_ask = float(tl.ask) if tl else 0.0
                p_aq = int(tl.ask_qty) if tl else 0
                p_vol = int(tl.volume) if tl else 0
                p_oi = int(tl.open_interest) if (tl and tl.open_interest > 0) else int(p_meta["oi"])
                lot_sz = int(p_meta["lot_size"])

                put_quote = OptionContractQuote(
                    trading_symbol=p_meta["symbol"],
                    instrument_token=p_meta["token"],
                    exchange_segment=seg,
                    option_type="PE",
                    strike_price=k,
                    expiry_date=active_expiry,
                    ltp=p_ltp,
                    price_change=round(p_chg, 2),
                    percent_change=round(p_pct, 2),
                    bid_price=p_bid,
                    bid_quantity=p_bq,
                    ask_price=p_ask,
                    ask_quantity=p_aq,
                    open_interest=p_oi,
                    change_in_oi=0,
                    percent_change_in_oi=0.0,
                    volume=p_vol,
                    total_traded_value=round(p_vol * p_ltp * lot_sz, 2),
                    oi_source_timestamp=oi_broadcast_time,
                    moneyness="ATM" if is_atm else ("ITM" if (live_spot > 0 and k > live_spot) else "OTM"),
                    intrinsic_value=max(0.0, k - live_spot) if live_spot > 0 else 0.0,
                )
                total_put_oi += p_oi
                total_put_vol += p_vol
                parsed_puts.append(put_quote)

            strike_rows.append(
                OptionStrikeRow(
                    strike_price=k,
                    is_atm=is_atm,
                    distance_from_spot=round(dist, 2),
                    call_quote=call_quote,
                    put_quote=put_quote,
                )
            )

        max_call_oi_strike = None
        max_put_oi_strike = None
        if parsed_calls:
            mc_oi = max(parsed_calls, key=lambda c: c.open_interest)
            if mc_oi.open_interest > 0:
                mc_oi.is_max_oi = True
                max_call_oi_strike = mc_oi.strike_price
            mc_vol = max(parsed_calls, key=lambda c: c.volume)
            if mc_vol.volume > 0:
                mc_vol.is_max_volume = True

        if parsed_puts:
            mp_oi = max(parsed_puts, key=lambda p: p.open_interest)
            if mp_oi.open_interest > 0:
                mp_oi.is_max_oi = True
                max_put_oi_strike = mp_oi.strike_price
            mp_vol = max(parsed_puts, key=lambda p: p.volume)
            if mp_vol.volume > 0:
                mp_vol.is_max_volume = True

        pcr_oi = round(min(10.0, total_put_oi / max(1, total_call_oi)), 2) if total_call_oi > 0 else 1.0
        pcr_volume = round(min(10.0, total_put_vol / max(1, total_call_vol)), 2) if total_call_vol > 0 else 1.0
        max_pain = self._calculate_max_pain(strike_rows) or atm_strike

        return OptionChainSnapshot(
            underlying_symbol=sym,
            spot_price=round(live_spot, 2),
            spot_price_change=round(spot_chg, 2),
            spot_percent_change=round(spot_chg_pct, 2),
            expiry_date=active_expiry,
            atm_strike=atm_strike,
            strike_step=spec.strike_step,
            lot_size=spec.lot_size,
            preset=filter_preset,
            total_call_oi=total_call_oi,
            total_put_oi=total_put_oi,
            total_call_volume=total_call_vol,
            total_put_volume=total_put_vol,
            pcr_oi=pcr_oi,
            pcr_volume=pcr_volume,
            max_pain_strike=max_pain,
            max_call_oi_strike=max_call_oi_strike,
            max_put_oi_strike=max_put_oi_strike,
            strikes=strike_rows,
            source_timestamp=oi_broadcast_time,
            oi_source_timestamp=oi_broadcast_time,
        )

    def _calculate_max_pain(self, rows: List[OptionStrikeRow]) -> Optional[float]:
        """Compute strike where option writers experience minimum cumulative intrinsic payout."""
        if not rows:
            return None
        strikes = [r.strike_price for r in rows]
        best_strike = None
        min_pain = float("inf")
        for candidate in strikes:
            pain = 0.0
            for r in rows:
                if r.call_quote and candidate > r.strike_price:
                    pain += (candidate - r.strike_price) * r.call_quote.open_interest
                if r.put_quote and candidate < r.strike_price:
                    pain += (r.strike_price - candidate) * r.put_quote.open_interest
            if pain < min_pain:
                min_pain = pain
                best_strike = candidate
        return best_strike

    def subscribe_chain_tokens(self, snapshot: OptionChainSnapshot) -> int:
        """
        Sync SFeedWebSocket depth subscriptions cleanly:
        unsubscribe stale tokens and subscribe newly visible strikes with is_depth=True.
        """
        desired: Set[Tuple[str, str]] = set()
        for row in snapshot.strikes:
            if row.call_quote and row.call_quote.instrument_token:
                desired.add((row.call_quote.exchange_segment or "nse_fo", row.call_quote.instrument_token))
            if row.put_quote and row.put_quote.instrument_token:
                desired.add((row.put_quote.exchange_segment or "nse_fo", row.put_quote.instrument_token))

        with self._lock:
            if desired == self._active_depth_tokens:
                return 0
            old_tokens = self._active_depth_tokens - desired
            new_tokens = desired - self._active_depth_tokens
            self._active_depth_tokens = set(desired)

        if old_tokens:
            unsub_payload = [{"instrument_token": tok, "exchange_segment": seg} for seg, tok in old_tokens]
            ws_supervisor.unsubscribe_live_tokens(unsub_payload, is_depth=True)

        if new_tokens:
            sub_payload = [{"instrument_token": tok, "exchange_segment": seg} for seg, tok in new_tokens]
            ok = ws_supervisor.subscribe_live_tokens(sub_payload, is_depth=True)
            logger.info(
                f"OptionChain depth subscribe: +{len(sub_payload)} -{len(old_tokens)} tokens, ok={ok}",
                event="OC_DEPTH_SUB",
            )
        return len(new_tokens)

    def unsubscribe_chain_tokens(self, snapshot: OptionChainSnapshot) -> int:
        """Unsubscribe chain strikes when closing or switching away."""
        tokens = []
        for row in snapshot.strikes:
            if row.call_quote and row.call_quote.instrument_token:
                tokens.append({"instrument_token": row.call_quote.instrument_token, "exchange_segment": row.call_quote.exchange_segment or "nse_fo"})
            if row.put_quote and row.put_quote.instrument_token:
                tokens.append({"instrument_token": row.put_quote.instrument_token, "exchange_segment": row.put_quote.exchange_segment or "nse_fo"})
        if tokens:
            ws_supervisor.unsubscribe_live_tokens(tokens, is_depth=True)
        return len(tokens)


option_chain_service = OptionChainService()
