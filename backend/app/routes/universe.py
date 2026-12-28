from flask import Blueprint, request, jsonify
from backend.app.models import Company, Price

bp = Blueprint("universe", __name__)

# The risk engine needs at least 60 daily returns, so 61 prices
MIN_PRICES = 61

@bp.get("")
def search_universe():
    q = (request.args.get("q") or "").strip()

    # Very new stocks stay out of the list until they have enough prices
    enough_prices = (
        Price.query.with_entities(Price.id)
        .filter(Price.symbol == Company.symbol)
        .correlate(Company)
        .limit(1)
        .offset(MIN_PRICES - 1)
        .exists()
    )

    query = Company.query.filter_by(is_active=True).filter(enough_prices)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Company.symbol.ilike(like)) | (Company.shortname.ilike(like))
        )

    rows = query.order_by(Company.symbol).limit(50).all()

    return jsonify([
        {
            "symbol": r.symbol,
            "shortname": r.shortname,
            "longname": r.longname,
            "sector": r.sector,
            "industry": r.industry,
        }
        for r in rows
    ])
