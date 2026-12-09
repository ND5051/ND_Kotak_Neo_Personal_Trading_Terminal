"""
Market Watch REST Blueprint & Controller.
Phase 5: Market Watch Foundation.
Provides REST endpoints for scrip search, multi-watchlist CRUD, pinned item management,
and real-time touchline quote snapshots.
"""

from typing import Any, Dict, List, Tuple
from flask import Blueprint, g, request

from app.auth.decorators import login_required
from app.core.exceptions import ValidationException
from app.core.response import api_error, api_response
from app.logging.logger import get_logger
from app.market_watch.services.instrument_service import instrument_service
from app.market_watch.services.price_engine import price_engine
from app.market_watch.services.watchlist_service import (
    WatchlistQuotaExceededException,
    watchlist_service,
)

logger = get_logger("app.market_watch.routes")

market_watch_bp = Blueprint("market_watch", __name__, url_prefix="/api/market-watch")


@market_watch_bp.route("/status", methods=["GET"])
def market_watch_status():
    """Retrieve market watch operational status and total indexed instruments."""
    return api_response(
        data={
            "status": "active_phase_5",
            "indexed_instruments_count": instrument_service.repository.count(),
        }
    )


@market_watch_bp.route("/search", methods=["GET"])
def search_instruments():
    """
    Search Scrip Master instruments by symbol, name, or token.
    Query parameters:
      q: Search query string (min 2 chars)
      segment: Exchange segment filter (e.g. nse_cm, bse_cm, nse_fo)
      limit: Maximum results (default 20, max 50)
    """
    query = request.args.get("q", "").strip()
    if not query or len(query) < 2:
        return api_error(
            error_code="INVALID_QUERY",
            message="Search query 'q' must be at least 2 characters",
            status_code=400,
        )

    segment = request.args.get("segment")
    try:
        limit = min(50, max(1, int(request.args.get("limit", 20))))
    except ValueError:
        limit = 20

    results = instrument_service.search_instruments(
        query=query, segment=segment, limit=limit
    )
    return api_response(data={"count": len(results), "instruments": results})


@market_watch_bp.route("/sync-scrips", methods=["POST"])
def sync_scrip_master_endpoint():
    """
    Trigger download and indexing of official Kotak Neo Scrip Master files.
    Payload (optional): {"segments": ["nse_cm", "bse_cm"], "async": true}
    """
    payload = request.get_json(silent=True) or {}
    segments = payload.get("segments", ["nse_cm", "bse_cm", "nse_fo", "mcx_fo"])
    run_async = payload.get("async", True)

    if run_async:
        instrument_service.sync_scrip_master_async(segments=segments)
        return api_response(
            message="Scrip master synchronization started in background.",
            data={"status": "IN_PROGRESS", "segments": segments},
        )
    else:
        res = instrument_service.download_and_sync_scrip_master(segments=segments)
        return api_response(
            message="Scrip master synchronized successfully.",
            data=res,
        )


@market_watch_bp.route("/watchlists", methods=["GET"])
@login_required
def get_user_watchlists():
    """Retrieve all watchlists for authenticated user with real-time quotes attached."""
    user_id = g.current_user.id
    watchlists_data = watchlist_service.get_watchlists_with_quotes(user_id)
    return api_response(data={"watchlists": watchlists_data})


@market_watch_bp.route("/watchlists", methods=["POST"])
@login_required
def create_watchlist():
    """Create a new custom user watchlist."""
    payload = request.get_json(silent=True) or {}
    name = payload.get("name", "").strip()
    is_default = bool(payload.get("is_default", False))

    if not name:
        return api_error(
            error_code="VALIDATION_ERROR",
            message="Watchlist 'name' is required",
            status_code=400,
        )

    try:
        user_id = g.current_user.id
        created = watchlist_service.create_watchlist(
            user_id=user_id, name=name, is_default=is_default
        )
        return api_response(
            data={"watchlist": created.to_dict(include_items=True)},
            status_code=201,
        )
    except (ValidationException, WatchlistQuotaExceededException) as e:
        return api_error(
            error_code=e.error_code, message=str(e), status_code=e.status_code
        )


@market_watch_bp.route("/watchlists/<int:watchlist_id>", methods=["DELETE"])
@login_required
def delete_watchlist(watchlist_id: int):
    """Delete a user watchlist with cascading cleanup and wire unsubscription."""
    user_id = g.current_user.id
    try:
        watchlist_service.delete_watchlist(user_id=user_id, watchlist_id=watchlist_id)
        return api_response(
            data={"deleted": True, "watchlist_id": watchlist_id}
        )
    except ValidationException as e:
        return api_error(
            error_code=e.error_code, message=str(e), status_code=e.status_code
        )


@market_watch_bp.route("/watchlists/<int:watchlist_id>/items", methods=["POST"])
@login_required
def add_watchlist_item(watchlist_id: int):
    """Add an instrument to a watchlist, triggering dynamic streaming subscription."""
    payload = request.get_json(silent=True) or {}
    token = str(payload.get("instrument_token", "")).strip()
    segment = str(payload.get("exchange_segment", "")).strip().lower()
    symbol = str(payload.get("trading_symbol", "")).strip()
    display_name = payload.get("display_name")

    if not token or not segment or not symbol:
        return api_error(
            error_code="VALIDATION_ERROR",
            message="Fields 'instrument_token', 'exchange_segment', and 'trading_symbol' are required",
            status_code=400,
        )

    user_id = g.current_user.id
    try:
        item = watchlist_service.add_item(
            user_id=user_id,
            watchlist_id=watchlist_id,
            instrument_token=token,
            exchange_segment=segment,
            trading_symbol=symbol,
            display_name=display_name,
        )
        item_dict = item.to_dict()
        quote = price_engine.get_quote(token, segment)
        item_dict["quote"] = quote.to_dict() if quote else None
        return api_response(data={"item": item_dict}, status_code=201)
    except (ValidationException, WatchlistQuotaExceededException) as e:
        return api_error(
            error_code=e.error_code, message=str(e), status_code=e.status_code
        )


@market_watch_bp.route(
    "/watchlists/<int:watchlist_id>/items/<int:item_id>", methods=["DELETE"]
)
@login_required
def remove_watchlist_item(watchlist_id: int, item_id: int):
    """Remove an instrument from a watchlist and decrement wire subscription."""
    user_id = g.current_user.id
    try:
        watchlist_service.remove_item(
            user_id=user_id, watchlist_id=watchlist_id, item_id=item_id
        )
        return api_response(
            data={"removed": True, "watchlist_id": watchlist_id, "item_id": item_id}
        )
    except ValidationException as e:
        return api_error(
            error_code=e.error_code, message=str(e), status_code=e.status_code
        )


@market_watch_bp.route("/watchlists/<int:watchlist_id>/reorder", methods=["PUT"])
@login_required
def reorder_watchlist_items(watchlist_id: int):
    """Reorder items within a watchlist."""
    payload = request.get_json(silent=True) or {}
    item_ids = payload.get("item_ids", [])
    if not isinstance(item_ids, list):
        return api_error(
            error_code="VALIDATION_ERROR",
            message="'item_ids' must be a list of integer IDs",
            status_code=400,
        )

    user_id = g.current_user.id
    try:
        watchlist_service.reorder_items(
            user_id=user_id, watchlist_id=watchlist_id, ordered_item_ids=item_ids
        )
        return api_response(data={"reordered": True, "watchlist_id": watchlist_id})
    except ValidationException as e:
        return api_error(
            error_code=e.error_code, message=str(e), status_code=e.status_code
        )


@market_watch_bp.route("/quotes", methods=["GET"])
def get_quotes_batch():
    """
    Fetch live touchline quote snapshots.
    Query param (optional):
      tokens: Comma-separated list of 'segment:token', e.g. 'nse_cm:26000,nse_cm:11536'.
      If omitted, returns all cached quotes.
    """
    raw_tokens = request.args.get("tokens", "").strip()
    if not raw_tokens:
        quotes = price_engine.get_all_quotes()
        return api_response(data={"quotes": quotes})

    parsed_tokens: List[Tuple[str, str]] = []
    for pair in raw_tokens.split(","):
        parts = pair.strip().split(":")
        if len(parts) == 2:
            seg, tok = parts[0].strip().lower(), parts[1].strip()
            parsed_tokens.append((tok, seg))

    quotes = price_engine.get_quotes_batch(parsed_tokens)

    # Background REST warm-up for any tokens with no cached quote yet
    missing = [
        {"instrument_token": tok, "exchange_segment": seg}
        for tok, seg in parsed_tokens
        if tok not in quotes or float(quotes[tok].get("ltp") or 0) <= 0
    ]
    if missing:
        _trigger_rest_quote_warmup(missing)

    return api_response(data={"quotes": quotes})


_WARMUP_LOCK = __import__("threading").Lock()
_WARMUP_LAST_TS: dict = {}


def _trigger_rest_quote_warmup(missing_tokens: List[dict]) -> None:
    import threading
    import time as _time

    now = _time.time()
    to_fetch = []
    with _WARMUP_LOCK:
        for item in missing_tokens:
            tok = item["instrument_token"]
            if now - _WARMUP_LAST_TS.get(tok, 0.0) > 30.0:
                _WARMUP_LAST_TS[tok] = now
                to_fetch.append(item)
    if not to_fetch:
        return

    def _run():
        try:
            from app.broker.adapters.kotak_adapter import kotak_adapter
            client = kotak_adapter.client
            if not client:
                return
            resp = client.quotes(instrument_tokens=to_fetch, quote_type="ltp")
            rows = resp if isinstance(resp, list) else (resp.get("data", []) if isinstance(resp, dict) else [])
            if not rows:
                rows = []
                for single in to_fetch:
                    try:
                        sr = client.quotes(instrument_tokens=[single], quote_type="ltp")
                        if isinstance(sr, list):
                            rows.extend(sr)
                        elif isinstance(sr, dict) and isinstance(sr.get("data"), list):
                            rows.extend(sr["data"])
                    except Exception:
                        pass
            for r in rows:
                tok = str(r.get("exchange_token") or r.get("instrument_token") or r.get("tk") or "").strip()
                seg = str(r.get("exchange") or r.get("exchange_segment") or r.get("e") or "").strip().lower()
                ltp = float(r.get("ltp") or r.get("lp") or 0.0)
                if tok and ltp > 0:
                    price_engine.ingest_tick({
                        "instrument_token": tok,
                        "exchange_segment": seg,
                        "ltp": ltp,
                        "close": float((r.get("ohlc") or {}).get("close") or r.get("c") or ltp),
                    })
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


@market_watch_bp.route("/stream-status", methods=["GET"])
def stream_status():
    """Retrieve market watch streaming and price engine diagnostic status."""
    from app.broker.services.websocket_supervisor import ws_supervisor
    from app.broker.services.subscription_manager import subscription_manager

    return api_response(
        data={
            "websocket_connected": ws_supervisor.is_connected(),
            "subscriptions_count": subscription_manager.get_token_count(),
            "quotes_cached": price_engine.get_quotes_count(),
            "last_tick_timestamp": price_engine.get_last_tick_timestamp(),
            "last_tick_symbol": price_engine.get_last_tick_symbol(),
        }
    )


@market_watch_bp.route("/tick/simulate", methods=["POST"])
def simulate_tick():
    """Simulation helper endpoint for tests to inject real-time ticks into PriceEngine."""
    payload = request.get_json(silent=True) or {}
    quote = price_engine.ingest_tick(payload)
    if not quote:
        return api_error(
            error_code="INVALID_TICK",
            message="Failed to parse tick payload",
            status_code=400,
        )
    return api_response(data={"quote": quote.to_dict()})
