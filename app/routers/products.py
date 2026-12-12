import re
import statistics
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, aliased, joinedload

from app.database import get_db
from app.geocoding import haversine_km
from app.models import (
    CompetitorPrice,
    Order,
    OrderItem,
    Product,
    ProductBadge,
    ProductBadgeAssignment,
    ProductPriceChange,
    ProductReview,
    Store,
    StoreInventory,
    User,
    ValueAlias,
)
from app.routers.auth import get_current_user, require_user
from app.schemas import (
    CreateProductReviewRequest,
    FacetBounds,
    FacetCount,
    MarketSavingsSummaryPublic,
    ProductFacetsResponse,
    ProductListResponse,
    ProductMarketPublic,
    ProductPublic,
    ProductReviewPublic,
    ProductReviewsResponse,
    SubCategoryFacetCount,
)
from app.search_utils import escape_like, rank_fuzzy_matches

router = APIRouter(prefix="/products", tags=["products"])

PRICE_DROP_WINDOW_DAYS = 30  # how far back a "Price Changes" drop still counts as recent
TRENDING_WINDOW_DAYS = 7  # how far back an order still counts toward "trending this week"

# A review only counts as verified-purchase once the order has actually
# reached the customer - "placed"/"preparing"/etc. don't count, matching
# Order.status's own docstring for what those values mean.
REVIEW_ELIGIBLE_ORDER_STATUSES = ("delivered", "picked_up")


def _display_name(full_name: str) -> str:
    """Formats as "First L." - never the full name, for reviewer privacy
    on a public product page. Falls back to the first token alone if
    there's no last name to abbreviate."""
    parts = full_name.strip().split()
    if not parts:
        return "Customer"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def _eligible_order_item_for_review(db: Session, user_id: int, product_id: int) -> Optional[OrderItem]:
    """The customer's own most recent qualifying purchase of this product,
    or None - re-derived server-side on every submit, never trusted from
    the client (same reasoning as claims.py's eligible-items check)."""
    return db.scalar(
        select(OrderItem)
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.user_id == user_id,
            Order.status.in_(REVIEW_ELIGIBLE_ORDER_STATUSES),
            OrderItem.product_id == product_id,
        )
        .order_by(Order.placed_at.desc())
        .limit(1)
    )


def _total_sold_subquery():
    """
    Units sold per product, from real order history (OrderItem.qty) -
    used to rank search results by popularity ("Pink Kush" should surface
    the best-selling Pink Kush product first), not fabricated from
    anything else. A product with no OrderItem rows simply has no row
    here - callers outerjoin and coalesce to 0, same pattern as
    _attach_store_stock's "no row yet" handling elsewhere in this file.
    """
    return select(OrderItem.product_id, func.sum(OrderItem.qty).label("total_sold")).group_by(OrderItem.product_id).subquery()


def _attach_store_stock(db: Session, products: list[Product], store_slug: Optional[str]) -> list[Product]:
    """
    Populates the transient `store_stock_status`/`store_stock_updated_at`
    attributes (see ProductPublic) from StoreInventory for the given store,
    when one was requested. SQLAlchemy ORM instances are plain Python
    objects, so setting extra attributes here is picked up by
    ProductPublic's `from_attributes=True` without changing the query shape
    products.py already used.
    """
    if not store_slug or not products:
        return products

    store = db.scalar(select(Store).where(Store.slug == store_slug))
    if not store:
        raise HTTPException(status_code=404, detail=f"Unknown store '{store_slug}'")

    product_ids = [p.id for p in products]
    rows = db.execute(
        select(StoreInventory.product_id, StoreInventory.stock_status, StoreInventory.updated_at).where(
            StoreInventory.store_id == store.id,
            StoreInventory.product_id.in_(product_ids),
        )
    ).all()
    stock_by_product = {row.product_id: row for row in rows}

    for p in products:
        row = stock_by_product.get(p.id)
        p.store_stock_status = row.stock_status if row else "unknown"
        p.store_stock_updated_at = row.updated_at if row else None

    return products


_SIZE_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")
_SIZE_COMPOUND_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)")


def _size_sort_value(size: Optional[str]) -> float:
    """
    Mirrors mk-frontend/lib/productDisplay.js's sizeSortValue - net_weight is
    null for essentially every product in the OCS import, so sorting sibling
    variants by it alone is a no-op that leaves them in DB order (e.g. Pink
    Kush's 14g/28g/3.5g/7g id order instead of small-to-large). Parses the
    `size` string instead - "3.5g" -> 3.5, "20x0.5g" -> 10 (count x per-unit,
    so pre-roll/capsule packs still rank by total quantity).
    """
    if not size:
        return float("inf")
    s = size.strip().lower()
    compound = _SIZE_COMPOUND_RE.match(s)
    if compound:
        return float(compound.group(1)) * float(compound.group(2))
    single = _SIZE_NUMBER_RE.search(s)
    return float(single.group(1)) if single else float("inf")


def _variant_sort_value(p: Product) -> float:
    return float(p.net_weight) if p.net_weight is not None else _size_sort_value(p.size)


def _attach_variants(db: Session, products: list[Product]) -> list[Product]:
    """
    Populates the transient `variant_options` attribute (see ProductPublic/
    VariantOption) with every *other* product sharing the same
    ocs_item_number - the real "same product, different size/pack" key
    confirmed against the OCS catalogue (ocs_variant_number is unique per
    package; ocs_item_number is not - see Product's docstring). One extra
    grouped query for the whole page, same cost class as
    _attach_store_stock above.
    """
    if not products:
        return products

    item_numbers = {p.ocs_item_number for p in products}
    siblings = db.scalars(select(Product).where(Product.ocs_item_number.in_(item_numbers))).all()

    by_item_number: dict[str, list[Product]] = {}
    for s in siblings:
        by_item_number.setdefault(s.ocs_item_number, []).append(s)

    for p in products:
        group = [s for s in by_item_number.get(p.ocs_item_number, []) if s.id != p.id]
        group.sort(key=_variant_sort_value)
        p.variant_options = group

    return products


def _attach_badges(db: Session, products: list[Product]) -> list[Product]:
    """
    Populates the transient `badges` attribute (see ProductPublic/
    BadgePublic) from ProductBadgeAssignment/ProductBadge - the merchandising
    badges ("New", "Featured", ...) staff assign from the admin "Product
    badges" tab (routers/admin_badges.py). One batched query for the whole
    page/detail call, same cost class as _attach_store_stock/_attach_variants
    above - never N+1. Deactivated badge types (is_active=False) are filtered
    out here so deactivating a badge type hides it storefront-side
    immediately without touching individual assignment rows.
    """
    if not products:
        return products

    product_ids = [p.id for p in products]
    rows = db.execute(
        select(ProductBadgeAssignment.product_id, ProductBadge)
        .join(ProductBadge, ProductBadgeAssignment.badge_id == ProductBadge.id)
        .where(ProductBadgeAssignment.product_id.in_(product_ids), ProductBadge.is_active == True)
        .order_by(ProductBadge.sort_order)
    ).all()

    badges_by_product: dict[int, list[ProductBadge]] = {}
    for product_id, badge in rows:
        badges_by_product.setdefault(product_id, []).append(badge)

    for p in products:
        p.badges = badges_by_product.get(p.id, [])

    return products


def _canonicalize_facet_counts(rows: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """
    Groups facet rows that differ only by case/surrounding whitespace into
    one entry (summed count, displayed under whichever exact casing was
    most common) - verified against real data that this matters: 45 real
    brands are currently split into 2-3 separate sidebar checkboxes purely
    by casing (e.g. "Jays"(13) / "JAYS"(5), "Hotbox"/"HOTBOX"/"HotBox"
    three ways), silently undercounting whichever variant a shopper
    happens to check. The actual filter WHERE clause already matches
    case-insensitively (see _apply_filters' func.lower(...).in_(...)) -
    only this facet *display* was wrong. Still sorted by count desc,
    same as every other facet.
    """
    grouped: dict[str, dict] = {}
    for value, count in rows:
        key = value.strip().lower()
        g = grouped.setdefault(key, {"label": value, "label_count": -1, "total": 0})
        g["total"] += count
        if count > g["label_count"]:
            g["label"] = value
            g["label_count"] = count
    return sorted(((g["label"], g["total"]) for g in grouped.values()), key=lambda pair: pair[1], reverse=True)


def _resolve_canonical_labels(db: Session, field: str, rows: list[tuple[str, int]]) -> dict[str, str]:
    """
    {raw_value: display_label} for every distinct raw value in `rows`.
    Prefers a persisted ValueAlias(field, raw_value) row (see models.py,
    app/value_alias_seed.py) where one exists; falls back to the exact same
    live "most-common-casing within this result set" heuristic
    _canonicalize_facet_counts above always used, for any raw value not yet
    seeded - so day-one (and any not-yet-seeded) behavior is unchanged, not
    worse. `field` must be one of value_alias_seed.ALIASED_FIELDS for the
    persisted lookup to ever hit.
    """
    raw_values = {v for v, _ in rows if v is not None}
    if not raw_values:
        return {}
    alias_map = dict(
        db.execute(
            select(ValueAlias.raw_value, ValueAlias.canonical_value).where(
                ValueAlias.field == field, ValueAlias.raw_value.in_(raw_values)
            )
        ).all()
    )
    unresolved = [(v, c) for v, c in rows if v not in alias_map]
    fallback_grouped = _canonicalize_facet_counts(unresolved) if unresolved else []
    fallback_label_by_key = {label.strip().lower(): label for label, _ in fallback_grouped}

    labels = dict(alias_map)
    for v, _ in unresolved:
        labels[v] = fallback_label_by_key[v.strip().lower()]
    return labels


def _apply_canonical_labels(rows: list[tuple[str, int]], labels: dict[str, str]) -> list[tuple[str, int]]:
    """
    Sums counts by resolved display label (from _resolve_canonical_labels)
    and sorts desc - the "merge and sum" half of what
    _canonicalize_facet_counts used to do in one step, now reusable for
    both persisted (ValueAlias) and purely-live labels.
    """
    totals: dict[str, int] = {}
    for v, c in rows:
        label = labels.get(v, v)
        totals[label] = totals.get(label, 0) + c
    return sorted(totals.items(), key=lambda pair: pair[1], reverse=True)


def _apply_filters(
    stmt,
    *,
    category: Optional[str] = None,
    sub_category: Optional[str] = None,
    brand: Optional[str] = None,
    plant_type: Optional[str] = None,
    craft: Optional[bool] = None,
    ontario_grown: Optional[bool] = None,
    q: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    thc_min: Optional[float] = None,
    thc_max: Optional[float] = None,
    cbd_min: Optional[float] = None,
    cbd_max: Optional[float] = None,
    hide_unpriced: bool = False,
):
    """
    Every list_products filter *except* size/store/hide_out_of_stock/
    is_delisted/sort - shared with product_facets() below so the size
    facet can be scoped by "everything else currently selected" (see that
    function) without a second hand-copy of this WHERE-clause logic to
    keep in sync. size itself is deliberately excluded: scoping the size
    facet by size would just echo back whichever sizes are already
    checked, instead of showing every size still reachable given the
    *other* active filters.
    """
    if category:
        cats = [c.strip() for c in category.split(",") if c.strip()]
        if cats:
            stmt = stmt.where(func.lower(Product.category).in_([c.lower() for c in cats]))
    if sub_category:
        subs = [s.strip() for s in sub_category.split(",") if s.strip()]
        if subs:
            stmt = stmt.where(func.lower(Product.sub_category).in_([s.lower() for s in subs]))
    if brand:
        brands = [b.strip() for b in brand.split(",") if b.strip()]
        if brands:
            stmt = stmt.where(func.lower(Product.brand).in_([b.lower() for b in brands]))
    if plant_type:
        types = [t.strip() for t in plant_type.split(",") if t.strip()]
        if types:
            stmt = stmt.where(func.lower(Product.plant_type).in_([t.lower() for t in types]))
    if craft is not None:
        stmt = stmt.where(Product.craft.is_(craft))
    if ontario_grown is not None:
        stmt = stmt.where(Product.ontario_grown.is_(ontario_grown))
    if q:
        like = f"%{escape_like(q)}%"
        stmt = stmt.where(
            (Product.product_name.ilike(like, escape="\\")) | (Product.brand.ilike(like, escape="\\"))
        )
    # Unpriced products always stay visible for a min/max filter rather than
    # vanishing - most of the current catalogue has no retail_price_cad set
    # yet (see mk-backend/README.md), so hiding them would empty most pages.
    # (hide_unpriced below is the explicit, opt-in way to actually exclude them.)
    if min_price is not None:
        stmt = stmt.where((Product.retail_price_cad.is_(None)) | (Product.retail_price_cad >= min_price))
    if max_price is not None:
        stmt = stmt.where((Product.retail_price_cad.is_(None)) | (Product.retail_price_cad <= max_price))
    if thc_min is not None:
        stmt = stmt.where((Product.thc_max.is_(None)) | (Product.thc_max >= thc_min))
    if thc_max is not None:
        stmt = stmt.where((Product.thc_min.is_(None)) | (Product.thc_min <= thc_max))
    if cbd_min is not None:
        stmt = stmt.where((Product.cbd_max.is_(None)) | (Product.cbd_max >= cbd_min))
    if cbd_max is not None:
        stmt = stmt.where((Product.cbd_min.is_(None)) | (Product.cbd_min <= cbd_max))
    if hide_unpriced:
        stmt = stmt.where(Product.retail_price_cad.isnot(None))
    return stmt


@router.get("", response_model=ProductListResponse)
def list_products(
    db: Session = Depends(get_db),
    q: Optional[str] = Query(None, description="Search product name/brand"),
    category: Optional[str] = Query(None, description="Comma-separated for multi-select, e.g. 'Flower,Vapes'"),
    sub_category: Optional[str] = Query(
        None, description="Comma-separated for multi-select, e.g. 'Pre-Rolls,Dried Flower' - a single value also works, e.g. for similar-products matching"
    ),
    brand: Optional[str] = Query(None, description="Comma-separated for multi-select"),
    size: Optional[str] = Query(None, description="Comma-separated for multi-select, e.g. '3.5g,7g' - matches Product.size verbatim"),
    plant_type: Optional[str] = Query(None, description="Comma-separated for multi-select, e.g. 'Indica,Hybrid'"),
    craft: Optional[bool] = Query(None, description="True = craft-grown only; omit for no filter"),
    ontario_grown: Optional[bool] = Query(None, description="True = Ontario-grown only; omit for no filter"),
    store: Optional[str] = Query(None, description="Store slug - adds per-store stock to each item"),
    min_price: Optional[float] = Query(None, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    thc_min: Optional[float] = Query(None, ge=0, description="Only products whose thc_max is at least this"),
    thc_max: Optional[float] = Query(None, ge=0, description="Only products whose thc_min is at most this"),
    cbd_min: Optional[float] = Query(None, ge=0, description="Only products whose cbd_max is at least this"),
    cbd_max: Optional[float] = Query(None, ge=0, description="Only products whose cbd_min is at most this"),
    hide_out_of_stock: bool = Query(False, description="Exclude confirmed out-of-stock products"),
    hide_unpriced: bool = Query(False, description="Exclude products with no retail_price_cad yet"),
    sort: str = Query("relevance", pattern="^(relevance|price_asc|price_desc|new|price_drop|trending)$"),
    include_delisted: bool = False,
    include_variants: bool = True,
    limit: int = Query(24, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    stmt = select(Product)

    if not include_delisted:
        stmt = stmt.where(Product.is_delisted == False)
    # q=None here deliberately - this stmt (every filter except free-text
    # search) is reused below as the base for both the exact ILIKE match
    # and, if that comes up empty, the typo-tolerant fuzzy fallback.
    stmt = _apply_filters(
        stmt,
        category=category,
        sub_category=sub_category,
        brand=brand,
        plant_type=plant_type,
        craft=craft,
        ontario_grown=ontario_grown,
        q=None,
        min_price=min_price,
        max_price=max_price,
        thc_min=thc_min,
        thc_max=thc_max,
        cbd_min=cbd_min,
        cbd_max=cbd_max,
        hide_unpriced=hide_unpriced,
    )
    if size:
        sizes = [s.strip() for s in size.split(",") if s.strip()]
        if sizes:
            stmt = stmt.where(func.lower(Product.size).in_([s.lower() for s in sizes]))

    # Typo-tolerant fallback: try the exact ILIKE match first (cheap, runs
    # in SQL); only fall back to Python-side fuzzy ranking - see
    # rank_fuzzy_matches() - when that comes up empty, so a correctly
    # spelled search never pays the extra cost and fuzzy matching never
    # pushes out a result the user's literal query already found.
    fuzzy_ids: Optional[list[int]] = None
    if q:
        like = f"%{escape_like(q)}%"
        exact_stmt = stmt.where((Product.product_name.ilike(like, escape="\\")) | (Product.brand.ilike(like, escape="\\")))
        exact_total = db.scalar(select(func.count()).select_from(exact_stmt.subquery())) or 0
        if exact_total > 0:
            stmt = exact_stmt
        else:
            candidates = db.execute(stmt.with_only_columns(Product.id, Product.product_name, Product.brand)).all()
            fuzzy_ids = rank_fuzzy_matches(q, [(row.id, row.product_name, row.brand) for row in candidates])[:100]
            stmt = stmt.where(Product.id.in_(fuzzy_ids or [-1]))
    if hide_out_of_stock:
        if store:
            store_row = db.scalar(select(Store).where(Store.slug == store))
            if not store_row:
                raise HTTPException(status_code=404, detail=f"Unknown store '{store}'")
            # Outer join so products with no StoreInventory row at all
            # ("unknown"/not yet stock-taken) stay visible - only a
            # confirmed 'out' status is excluded.
            stmt = stmt.outerjoin(
                StoreInventory,
                and_(StoreInventory.product_id == Product.id, StoreInventory.store_id == store_row.id),
            ).where(or_(StoreInventory.stock_status.is_(None), StoreInventory.stock_status != "out"))
        else:
            # No store scope requested - fall back to OCS's catalogue-level
            # flag, the only stock signal available without one. NULL
            # ("not confirmed either way") stays visible, same as the
            # outer-join branch above - only a confirmed "NO" is excluded.
            stmt = stmt.where(or_(Product.catalogue_stock_status.is_(None), Product.catalogue_stock_status != "NO"))

    price_drop_ids: Optional[list[int]] = None
    if sort == "price_drop":
        # Cutoff computed in Python as a timezone-aware datetime, not in SQL
        # as `sysdatetimeoffset() - <interval>` - SQL Server rejects
        # subtracting a duration from a datetimeoffset ("Operand data type
        # datetimeoffset is invalid for subtract operator"). A tz-aware
        # Python datetime binds and compares correctly against the
        # DATETIMEOFFSET created_at column (see models.py), and being
        # tz-aware (unlike mssql's offset-naive now()) keeps the comparison
        # unambiguous.
        cutoff = datetime.now(timezone.utc) - timedelta(days=PRICE_DROP_WINDOW_DAYS)
        drop_rows = db.execute(
            select(ProductPriceChange.product_id, func.max(ProductPriceChange.created_at).label("dropped_at"))
            .where(ProductPriceChange.created_at >= cutoff, ProductPriceChange.new_price < ProductPriceChange.old_price)
            .group_by(ProductPriceChange.product_id)
            .order_by(func.max(ProductPriceChange.created_at).desc())
        ).all()
        price_drop_ids = [row.product_id for row in drop_rows]
        # No fabricated ordering when there's nothing to show - an empty
        # catalogue of real drops is an honest "no price drops right now",
        # matching the empty competitor-offers state elsewhere.
        stmt = stmt.where(Product.id.in_(price_drop_ids or [-1]))

    trending_ids: Optional[list[int]] = None
    if sort == "trending":
        # Real units sold in the last TRENDING_WINDOW_DAYS (OrderItem.qty,
        # joined through Order for placed_at) - same "never fabricated"
        # rule as price_drop above, and the same reason this is computed
        # in Python/SQL against real rows rather than any kind of
        # synthetic "trending score".
        cutoff = datetime.now(timezone.utc) - timedelta(days=TRENDING_WINDOW_DAYS)
        trending_rows = db.execute(
            select(OrderItem.product_id, func.sum(OrderItem.qty).label("units_sold"))
            .join(Order, OrderItem.order_id == Order.id)
            .where(Order.placed_at >= cutoff)
            .group_by(OrderItem.product_id)
            .order_by(func.sum(OrderItem.qty).desc())
        ).all()
        trending_ids = [row.product_id for row in trending_rows]
        stmt = stmt.where(Product.id.in_(trending_ids or [-1]))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0

    # In-stock (or stock-unknown) products sort before confirmed
    # out-of-stock ones, regardless of which `sort` branch runs below -
    # .order_by() is additive across calls (each branch only appends its
    # own tiebreaker), so this becomes the primary key and the chosen
    # sort stays the secondary one. Matters even with hide_out_of_stock
    # (the Shop screen's default - see that param's docstring): a
    # customer can still reveal out-of-stock items, and when they do,
    # in-stock ones should still lead. Store-scoped only - with no store
    # there's no per-location stock signal to prioritize by.
    if store:
        store_row = db.scalar(select(Store).where(Store.slug == store))
        if not store_row:
            raise HTTPException(status_code=404, detail=f"Unknown store '{store}'")
        # Aliased, not the bare StoreInventory - hide_out_of_stock above
        # may already outer-join the unaliased table into this same
        # statement for a different purpose, and joining the same table
        # twice needs two distinct references. Confirmed live: a plain
        # correlated subquery on StoreInventory here hit SQLAlchemy
        # auto-correlation ("returned no FROM clauses") once that other
        # join was also present - a real join sidesteps it entirely.
        stock_inv = aliased(StoreInventory)
        stmt = stmt.outerjoin(stock_inv, and_(stock_inv.product_id == Product.id, stock_inv.store_id == store_row.id))
        # Mirrors the client's own stock-badge precedence exactly (see
        # mk-client-app's product_display.dart / mk-frontend's stock
        # badge logic): real per-store StoreInventory first, falling back
        # to the OCS catalogue-wide flag only when no StoreInventory row
        # exists yet (true for every product right now - no POS/receiving
        # integration has populated StoreInventory at all). Sorting by
        # StoreInventory alone, like an earlier version of this did,
        # silently had no effect - every row tied at "unknown" - while
        # the badge customers actually saw kept using catalogue_stock_status.
        stock_priority = case(
            (stock_inv.stock_status == "out", 1),
            (stock_inv.stock_status.isnot(None), 0),
            (Product.catalogue_stock_status == "NO", 1),
            else_=0,
        )
        stmt = stmt.order_by(stock_priority)

    # SQL Server rejects a bare `col IS NULL` boolean expression in ORDER BY
    # (unlike Postgres/MySQL) - "Incorrect syntax near the keyword 'IS'". A
    # CASE is the portable equivalent and keeps unpriced products (NULL
    # price) sorted last in both directions rather than first.
    price_nulls_last = case((Product.retail_price_cad.is_(None), 1), else_=0)
    if sort == "price_asc":
        stmt = stmt.order_by(price_nulls_last, Product.retail_price_cad.asc())
    elif sort == "price_desc":
        stmt = stmt.order_by(price_nulls_last, Product.retail_price_cad.desc())
    elif sort == "new":
        stmt = stmt.order_by(Product.created_at.desc())
    elif sort == "price_drop" and price_drop_ids:
        # Preserve the most-recent-drop-first ordering computed above rather
        # than re-sorting alphabetically. Only reachable with a non-empty
        # price_drop_ids - a CASE with zero WHENs is invalid SQL, and when
        # there are no real drops the WHERE above already excludes every
        # row, so ordering is moot.
        order_case = case({pid: i for i, pid in enumerate(price_drop_ids)}, value=Product.id)
        stmt = stmt.order_by(order_case)
    elif sort == "trending" and trending_ids:
        # Preserve the most-units-sold-first ordering computed above -
        # same reasoning as price_drop's order_case just above.
        order_case = case({pid: i for i, pid in enumerate(trending_ids)}, value=Product.id)
        stmt = stmt.order_by(order_case)
    elif q and fuzzy_ids:
        # Best-seller first (see total_sold below), then preserve
        # rank_fuzzy_matches()'s best-match-first order as the tiebreaker
        # for equally (un)popular products, rather than alphabetical.
        total_sold = _total_sold_subquery()
        stmt = stmt.outerjoin(total_sold, total_sold.c.product_id == Product.id)
        order_case = case({pid: i for i, pid in enumerate(fuzzy_ids)}, value=Product.id)
        stmt = stmt.order_by(func.coalesce(total_sold.c.total_sold, 0).desc(), order_case)
    elif q:
        # Best-seller first - "Pink Kush" should surface the most-ordered
        # Pink Kush product, not just whichever name happens to sort first
        # - then rank prefix matches ("q%") above mid-string matches
        # ("%q%") as the tiebreaker, so autosuggest-style callers (a
        # handful of results for a few typed characters) still get the
        # most relevant name first among equally (un)popular products.
        total_sold = _total_sold_subquery()
        stmt = stmt.outerjoin(total_sold, total_sold.c.product_id == Product.id)
        prefix_like = f"{escape_like(q)}%"
        is_prefix_match = case(
            (Product.product_name.ilike(prefix_like, escape="\\"), 0),
            (Product.brand.ilike(prefix_like, escape="\\"), 1),
            else_=2,
        )
        stmt = stmt.order_by(func.coalesce(total_sold.c.total_sold, 0).desc(), is_prefix_match, Product.product_name)
    else:
        stmt = stmt.order_by(Product.product_name)

    items = db.scalars(stmt.limit(limit).offset(offset)).all()
    items = _attach_store_stock(db, list(items), store)
    if include_variants:
        items = _attach_variants(db, items)
    items = _attach_badges(db, items)

    return ProductListResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/facets", response_model=ProductFacetsResponse)
def product_facets(
    db: Session = Depends(get_db),
    category: Optional[str] = Query(None, description="Same comma-separated filter as GET /products - scopes the sizes facet only, see below"),
    sub_category: Optional[str] = Query(None),
    brand: Optional[str] = Query(None),
    plant_type: Optional[str] = Query(None),
    craft: Optional[bool] = Query(None),
    ontario_grown: Optional[bool] = Query(None),
    q: Optional[str] = Query(None),
    min_price: Optional[float] = Query(None, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    thc_min: Optional[float] = Query(None, ge=0),
    thc_max: Optional[float] = Query(None, ge=0),
    cbd_min: Optional[float] = Query(None, ge=0),
    cbd_max: Optional[float] = Query(None, ge=0),
    hide_unpriced: bool = Query(False),
):
    """
    Distinct brand/plant-type values (with counts) and THC/CBD bounds
    across the live (non-delisted) catalogue, for the Shop/Search filter
    sidebar. See ProductFacetsResponse's docstring for why most of these
    are unscoped by other active filters.

    `sizes` and `plant_types` are the exceptions: both are recomputed
    against whatever other filters the caller currently has active (same
    params as GET /products, minus the facet's own field - see
    _apply_filters' docstring for why), so "available sizes"/"available
    plant types" narrow to what's actually reachable instead of always
    listing the full catalogue regardless of, say, the Flower/Extracts
    category already selected. Brand/THC/CBD stay global for now -
    narrowing just these two facets is what was asked for, not a full
    per-combination facet-count system.
    """
    raw_brand_rows = db.execute(
        select(Product.brand, func.count())
        .where(Product.is_delisted == False, Product.brand.isnot(None))
        .group_by(Product.brand)
    ).all()
    brand_rows = _apply_canonical_labels(raw_brand_rows, _resolve_canonical_labels(db, "brand", raw_brand_rows))
    size_stmt = _apply_filters(
        select(Product.size, func.count())
        .where(Product.is_delisted == False, Product.size.isnot(None))
        .group_by(Product.size),
        category=category,
        sub_category=sub_category,
        brand=brand,
        plant_type=plant_type,
        craft=craft,
        ontario_grown=ontario_grown,
        q=q,
        min_price=min_price,
        max_price=max_price,
        thc_min=thc_min,
        thc_max=thc_max,
        cbd_min=cbd_min,
        cbd_max=cbd_max,
        hide_unpriced=hide_unpriced,
    ).order_by(func.count().desc())
    # Same casing-canonicalization as brand_rows above - same bug class
    # (verified no live duplicates for these two today, but nothing stops
    # OCS shipping inconsistent casing for size/plant_type the way it did
    # for 45 brands).
    size_rows = _canonicalize_facet_counts(db.execute(size_stmt).all())
    # Scoped the same way `sizes` above already is (see its comment) -
    # added for the mobile Shop screen's step-by-step funnel (category ->
    # sub-category -> plant type -> size), which needs "what plant types
    # actually exist for Flower > Non Infused Pre-Rolls" to hide a
    # dead-end option, not "what plant types exist catalogue-wide"
    # regardless of category/sub_category already picked.
    plant_type_stmt = _apply_filters(
        select(Product.plant_type, func.count())
        .where(Product.is_delisted == False, Product.plant_type.isnot(None))
        .group_by(Product.plant_type),
        category=category,
        sub_category=sub_category,
        brand=brand,
        craft=craft,
        ontario_grown=ontario_grown,
        q=q,
        min_price=min_price,
        max_price=max_price,
        thc_min=thc_min,
        thc_max=thc_max,
        cbd_min=cbd_min,
        cbd_max=cbd_max,
        hide_unpriced=hide_unpriced,
    ).order_by(func.count().desc())
    plant_type_rows = _canonicalize_facet_counts(db.execute(plant_type_stmt).all())
    # Grouped by (category, sub_category) so the sidebar can nest each
    # category's sub-categories under it (e.g. Flower -> Dried Flower/
    # Pre-Rolls/Seeds) rather than one flat, ambiguous list - this is what
    # lets "Flower" and "Pre-Rolls" be filtered independently even though
    # Pre-Rolls is a sub_category of the Flower category, not a category of
    # its own, in the underlying OCS catalogue data.
    raw_sub_category_rows = db.execute(
        select(Product.category, Product.sub_category, func.count())
        .where(Product.is_delisted == False, Product.category.isnot(None), Product.sub_category.isnot(None))
        .group_by(Product.category, Product.sub_category)
    ).all()
    # Same casing-canonicalization as brand_rows above, applied to both
    # columns independently then re-grouped by the resolved (category,
    # sub_category) pair - a category/sub_category value can be split by
    # casing exactly the same way a brand can (see ValueAlias's docstring).
    category_labels = _resolve_canonical_labels(db, "category", [(c, n) for c, _s, n in raw_sub_category_rows])
    sub_category_labels = _resolve_canonical_labels(db, "sub_category", [(s, n) for _c, s, n in raw_sub_category_rows])
    sub_category_totals: dict[tuple[str, str], int] = {}
    for cat, sub, count in raw_sub_category_rows:
        key = (category_labels.get(cat, cat), sub_category_labels.get(sub, sub))
        sub_category_totals[key] = sub_category_totals.get(key, 0) + count
    sub_category_rows = sorted(
        ((cat, sub, count) for (cat, sub), count in sub_category_totals.items()),
        key=lambda row: (row[0], -row[2]),
    )
    # Plain WHERE, not a select_from(subquery) - the previous version built
    # the bounds query against a *separate* Product-selecting subquery
    # while still referencing the outer Product.thc_min/thc_max columns in
    # the SELECT list, which Postgres has to satisfy as a cartesian product
    # of the two (products × products, ~18k² rows) before aggregating -
    # ~5s each, ~9.4s combined, on every single GET /products/facets call.
    # That's what made every filter checkbox in ProductFilters.js feel
    # broken: each click's getServerSideProps waits on this endpoint.
    #
    # thc_max <= 100 / cbd_max <= 100 below: a real, verified data-quality
    # issue, not a style choice - 4313 of 5321 live products (81%,
    # including 2376 of 2444 Flower listings) carry thc_max values up to
    # 900 for Flower and 7400 catalogue-wide, which is impossible for a
    # percentage. It isn't a clean, reversible unit conversion either: two
    # otherwise-identical "OG Kush" listings (same 28g size) show 34% and
    # 390% respectively, so there's no single divisor that recovers a true
    # reading - this needs fixing in the scraper/import pipeline against
    # the original OCS source fields, not guessed at here. Excluding
    # anything over the one bound a percentage can never legitimately
    # exceed keeps the slider's range meaningful (a real ~0-100 spread)
    # instead of ~0-7400; it does not touch how individual products are
    # matched by a thc_min/thc_max filter above, only this displayed range.
    thc_min, thc_max = db.execute(
        select(func.min(Product.thc_min), func.max(Product.thc_max)).where(
            Product.is_delisted == False, Product.thc_max <= 100
        )
    ).one()
    cbd_min, cbd_max = db.execute(
        select(func.min(Product.cbd_min), func.max(Product.cbd_max)).where(
            Product.is_delisted == False, Product.cbd_max <= 100
        )
    ).one()

    return ProductFacetsResponse(
        brands=[FacetCount(value=b, count=c) for b, c in brand_rows],
        sizes=[FacetCount(value=s, count=c) for s, c in size_rows],
        plant_types=[FacetCount(value=t, count=c) for t, c in plant_type_rows],
        sub_categories=[SubCategoryFacetCount(category=cat, value=sub, count=c) for cat, sub, c in sub_category_rows],
        thc_bounds=FacetBounds(min=thc_min, max=thc_max),
        cbd_bounds=FacetBounds(min=cbd_min, max=cbd_max),
    )


@router.get("/market-savings-summary", response_model=MarketSavingsSummaryPublic)
def get_market_savings_summary(db: Session = Depends(get_db)):
    """
    Sitewide "how do our prices compare to nearby competitors" aggregate,
    for a homepage teaser - same real, matched CompetitorPrice data
    GET /{product_id}/market uses for a single product, just averaged
    across every product that has at least one real competitor match.
    Per-product comparison is against the median competitor price (same
    methodology as that endpoint), not just the lowest, so one outlier
    listing can't skew a product's own figure.

    Registered before /{product_id} below so "market-savings-summary"
    is never mistaken for a product id - though FastAPI's int path
    converter would already reject it as a non-numeric segment either way.
    """
    rows = db.execute(
        select(CompetitorPrice.product_id, CompetitorPrice.price, Product.retail_price_cad)
        .join(Product, Product.id == CompetitorPrice.product_id)
        .where(Product.retail_price_cad.isnot(None))
    ).all()

    competitor_prices_by_product: dict[int, list[float]] = {}
    mk_price_by_product: dict[int, float] = {}
    for product_id, competitor_price, mk_price in rows:
        competitor_prices_by_product.setdefault(product_id, []).append(float(competitor_price))
        mk_price_by_product[product_id] = float(mk_price)

    savings_pcts: list[float] = []
    cheaper_count = 0
    for product_id, competitor_prices in competitor_prices_by_product.items():
        median_competitor_price = statistics.median(competitor_prices)
        if median_competitor_price <= 0:
            continue
        mk_price = mk_price_by_product[product_id]
        savings_pcts.append((median_competitor_price - mk_price) / median_competitor_price * 100)
        if mk_price < median_competitor_price:
            cheaper_count += 1

    compared_count = len(savings_pcts)
    return MarketSavingsSummaryPublic(
        compared_count=compared_count,
        cheaper_count=cheaper_count,
        avg_savings_pct=round(sum(savings_pcts) / compared_count, 1) if compared_count else None,
    )


@router.get("/{product_id}", response_model=ProductPublic)
def get_product(
    product_id: int,
    db: Session = Depends(get_db),
    store: Optional[str] = Query(None, description="Store slug - adds per-store stock"),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    _attach_store_stock(db, [product], store)
    _attach_variants(db, [product])
    _attach_badges(db, [product])
    return product


@router.get("/{product_id}/market", response_model=ProductMarketPublic)
def get_product_market(
    product_id: int,
    db: Session = Depends(get_db),
    lat: Optional[float] = Query(None, description="Customer latitude, from GET /geocode - limits offers to radius_km"),
    lng: Optional[float] = Query(None, description="Customer longitude, from GET /geocode"),
    radius_km: Optional[float] = Query(None, gt=0, description="Only offers within this distance of lat/lng"),
):
    """
    Real competitor prices for this product, scraped by
    scraper-service/sources/competitor_pricing.py and linked to this
    product via product_id. `offers` is genuinely empty (with low/median/
    high all null) for most products today, since most competitor listings
    haven't matched anything in MK's catalogue yet - that's an honest "no
    comparison available" result, not an error.

    When `lat`/`lng` (and optionally `radius_km`) are supplied - see
    GET /geocode - each offer gets a real haversine `distance_km` from
    those coordinates to the store's own real latitude/longitude
    (CompetitorStore.latitude/longitude, populated by the scraper), and
    offers beyond `radius_km` are dropped. Offers whose store has no
    coordinates on file (most bestbangforyourbud.com rows - see
    CompetitorStore's docstring) are left out of a radius-filtered result,
    since "is this within X km" can't be answered honestly without one.
    """
    if not db.get(Product, product_id):
        raise HTTPException(status_code=404, detail="Product not found")

    rows = db.scalars(
        select(CompetitorPrice)
        .options(joinedload(CompetitorPrice.store))
        .where(CompetitorPrice.product_id == product_id)
        .order_by(CompetitorPrice.price)
    ).all()

    want_distance = lat is not None and lng is not None
    if want_distance:
        kept = []
        for r in rows:
            store_lat, store_lng = r.store.latitude, r.store.longitude
            if store_lat is None or store_lng is None:
                if radius_km is not None:
                    continue  # can't confirm it's in range without coordinates - drop it, don't guess
                r.distance_km = None
                kept.append(r)
                continue
            dist = round(haversine_km(lat, lng, float(store_lat), float(store_lng)), 1)
            if radius_km is not None and dist > radius_km:
                continue
            r.distance_km = dist
            kept.append(r)
        rows = kept

    prices = [float(r.price) for r in rows]
    return ProductMarketPublic(
        product_id=product_id,
        low=min(prices) if prices else None,
        median=statistics.median(prices) if prices else None,
        high=max(prices) if prices else None,
        offers=rows,
    )


@router.get("/{product_id}/reviews", response_model=ProductReviewsResponse)
def get_product_reviews(
    product_id: int,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
):
    """
    `average_rating`/`review_count` only ever count approved reviews -
    never skewed by an unmoderated one, same "never fabricate a number"
    rule the market-savings teaser follows. The caller's own review (any
    status) is always included in `reviews` with `is_mine=True` so it
    reads as published immediately - see the Community section plan for
    why: the customer is never shown a "pending" state.
    """
    if not db.get(Product, product_id):
        raise HTTPException(status_code=404, detail="Product not found")

    approved = db.scalars(
        select(ProductReview)
        .options(joinedload(ProductReview.user))
        .where(ProductReview.product_id == product_id, ProductReview.status == "approved")
        .order_by(ProductReview.created_at.desc())
    ).all()

    mine = None
    if user:
        mine = db.scalar(
            select(ProductReview)
            .options(joinedload(ProductReview.user))
            .where(ProductReview.product_id == product_id, ProductReview.user_id == user.id)
        )

    reviews = [
        ProductReviewPublic(
            id=r.id,
            rating=r.rating,
            title=r.title,
            body=r.body,
            reviewer_name=_display_name(r.user.name),
            created_at=r.created_at,
            is_mine=False,
        )
        for r in approved
        if mine is None or r.id != mine.id
    ]
    if mine is not None:
        reviews.insert(
            0,
            ProductReviewPublic(
                id=mine.id,
                rating=mine.rating,
                title=mine.title,
                body=mine.body,
                reviewer_name=_display_name(mine.user.name),
                created_at=mine.created_at,
                is_mine=True,
            ),
        )

    ratings = [r.rating for r in approved]
    can_review = bool(
        user and mine is None and _eligible_order_item_for_review(db, user.id, product_id) is not None
    )

    return ProductReviewsResponse(
        average_rating=round(sum(ratings) / len(ratings), 1) if ratings else None,
        review_count=len(ratings),
        can_review=can_review,
        reviews=reviews,
    )


@router.post("/{product_id}/reviews", response_model=ProductReviewPublic, status_code=201)
def create_product_review(
    product_id: int,
    body: CreateProductReviewRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    if not db.get(Product, product_id):
        raise HTTPException(status_code=404, detail="Product not found")

    existing = db.scalar(
        select(ProductReview).where(ProductReview.product_id == product_id, ProductReview.user_id == user.id)
    )
    if existing:
        raise HTTPException(status_code=409, detail="You've already reviewed this product")

    order_item = _eligible_order_item_for_review(db, user.id, product_id)
    if not order_item:
        raise HTTPException(status_code=403, detail="You can only review products you've purchased from us")

    review = ProductReview(
        user_id=user.id,
        product_id=product_id,
        order_item_id=order_item.id,
        rating=body.rating,
        title=body.title,
        body=body.body,
    )
    db.add(review)
    db.commit()
    db.refresh(review)

    return ProductReviewPublic(
        id=review.id,
        rating=review.rating,
        title=review.title,
        body=review.body,
        reviewer_name=_display_name(user.name),
        created_at=review.created_at,
        is_mine=True,
    )
