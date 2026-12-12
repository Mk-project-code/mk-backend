import secrets
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import get_db
from app.models import Cart, CartItem, Product, Store, StoreInventory, User
from app.routers.auth import get_current_user
from app.schemas import AddCartItemRequest, CartPublic, UpdateCartItemRequest

router = APIRouter(prefix="/cart", tags=["cart"])

CART_TOKEN_COOKIE = "mk_cart_token"

# A technical safety cap, not an attempt to encode any real cannabis
# possession limit - this app has no per-product unit-to-gram conversion to
# enforce an actual legal limit correctly. Just stops an obviously-wrong
# bulk-add (bug or abuse) from reaching checkout.
MAX_QTY_PER_LINE = 50


def _get_store_or_404(db: Session, slug: str) -> Store:
    store = db.scalar(select(Store).where(Store.slug == slug))
    if not store:
        raise HTTPException(status_code=404, detail=f"Unknown store '{slug}'")
    return store


def _get_or_create_cart(
    db: Session, store_slug: str, user: User | None, request: Request, response: Response
) -> Cart:
    store = _get_store_or_404(db, store_slug)
    guest_token = request.cookies.get(CART_TOKEN_COOKIE)

    if user:
        cart = db.scalar(select(Cart).where(Cart.store_id == store.id, Cart.user_id == user.id))
        if not cart:
            cart = Cart(store_id=store.id, user_id=user.id)
            db.add(cart)
            db.commit()
            db.refresh(cart)

        # A guest who added items before signing in shouldn't lose them -
        # fold their pre-signin cart (same store) into the account cart.
        if guest_token:
            guest_cart = db.scalar(
                select(Cart).where(Cart.store_id == store.id, Cart.guest_token == guest_token)
            )
            if guest_cart and guest_cart.id != cart.id:
                for item in list(guest_cart.items):
                    existing = db.scalar(
                        select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == item.product_id)
                    )
                    if existing:
                        existing.qty += item.qty
                    else:
                        db.add(CartItem(cart_id=cart.id, product_id=item.product_id, qty=item.qty))
                db.delete(guest_cart)
                db.commit()
                db.refresh(cart)
            response.delete_cookie(CART_TOKEN_COOKIE, path="/")
        return cart

    cart = None
    if guest_token:
        cart = db.scalar(select(Cart).where(Cart.store_id == store.id, Cart.guest_token == guest_token))
    if not cart:
        cart = Cart(store_id=store.id, guest_token=secrets.token_hex(16))
        db.add(cart)
        db.commit()
        db.refresh(cart)
        response.set_cookie(
            CART_TOKEN_COOKIE,
            cart.guest_token,
            httponly=True,
            samesite="lax",
            secure=settings.is_production,
            max_age=60 * 60 * 24 * 30,
            path="/",
        )
    return cart


def _serialize_cart(db: Session, cart: Cart) -> CartPublic:
    # One eager-loaded query for every line item's product, instead of
    # relying on cart.items -> item.product lazy-loading one query per
    # item (every mutation above ends with a bare db.refresh(cart), which
    # expires but doesn't eager-reload relationships - a cart with N items
    # cost N+1 queries here on every add/update/remove/get).
    #
    # order_by is load-bearing, not cosmetic: without it Postgres doesn't
    # guarantee scan order is stable across requests, and an UPDATE (e.g.
    # bumping one line's qty) can change that row's position in the next
    # scan. The frontend renders lines by array position, so an unordered
    # query made cart lines visibly swap places on every +/- click -
    # looking like the wrong item's quantity had changed. Order by id
    # (insertion order), which qty updates never touch, to keep it stable.
    items = db.scalars(
        select(CartItem)
        .options(joinedload(CartItem.product))
        .where(CartItem.cart_id == cart.id)
        .order_by(CartItem.id)
    ).all()

    item_publics = []
    subtotal = Decimal("0")
    item_count = 0
    for item in items:
        price = item.product.retail_price_cad
        line_total = (price * item.qty) if price is not None else None
        if line_total is not None:
            subtotal += line_total
        item_count += item.qty
        item_publics.append({"product": item.product, "qty": item.qty, "line_total": line_total})

    return CartPublic(
        id=cart.id,
        store=cart.store,
        items=item_publics,
        subtotal=subtotal,
        item_count=item_count,
    )


def _check_purchasable(db: Session, product: Product, store_id: int) -> None:
    """
    Shared re-validation for add_item/update_item below - re-checked here
    (the actual mutation boundary), not just relied on at display/quick-add
    time, same reasoning as create_order's re-validation in
    routers/orders.py. A product must not be delisted, must be priced, and
    must not be "out" of stock at the requested store.
    """
    if product.is_delisted:
        raise HTTPException(status_code=404, detail="Product not available")
    if product.retail_price_cad is None:
        # Belt-and-suspenders: ProductCard already disables quick-add for
        # unpriced products, but checkout math assumes every cart item has
        # a price, so this must hold no matter what called this endpoint.
        raise HTTPException(status_code=400, detail="Product is not yet priced")

    stock_status = db.scalar(
        select(StoreInventory.stock_status).where(
            StoreInventory.store_id == store_id, StoreInventory.product_id == product.id
        )
    )
    # No StoreInventory row / "unknown" / "low" are all purchasable - only
    # "out" blocks, same convention as products.py's hide_out_of_stock
    # filter (StoreInventory.stock_status.is_(None) or != "out").
    if stock_status == "out":
        raise HTTPException(status_code=400, detail="Out of stock at this store")


@router.get("", response_model=CartPublic)
def get_cart(
    response: Response,
    request: Request,
    store: str = Query(..., description="Store slug"),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    cart = _get_or_create_cart(db, store, user, request, response)
    return _serialize_cart(db, cart)


@router.post("/items", response_model=CartPublic)
def add_item(
    body: AddCartItemRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if body.qty < 1:
        raise HTTPException(status_code=400, detail="qty must be at least 1")

    product = db.get(Product, body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not available")

    cart = _get_or_create_cart(db, body.store, user, request, response)
    _check_purchasable(db, product, cart.store_id)

    item = db.scalar(
        select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == body.product_id)
    )
    # Checked against the resulting total, not just this call's body.qty -
    # otherwise the cap could be walked past with repeated small add_item
    # calls on the same line.
    new_qty = (item.qty if item else 0) + body.qty
    if new_qty > MAX_QTY_PER_LINE:
        raise HTTPException(status_code=400, detail=f"Quantity can't exceed {MAX_QTY_PER_LINE} per item")

    if item:
        item.qty = new_qty
    else:
        db.add(CartItem(cart_id=cart.id, product_id=body.product_id, qty=body.qty))
    db.commit()
    db.refresh(cart)
    return _serialize_cart(db, cart)


@router.patch("/items/{product_id}", response_model=CartPublic)
def update_item(
    product_id: int,
    body: UpdateCartItemRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    cart = _get_or_create_cart(db, body.store, user, request, response)
    item = db.scalar(select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product_id))

    if body.qty <= 0:
        if item:
            db.delete(item)
            db.commit()
    else:
        # PATCH sets an absolute quantity (not a delta like add_item), so
        # body.qty itself is the resulting total - check it directly.
        if body.qty > MAX_QTY_PER_LINE:
            raise HTTPException(status_code=400, detail=f"Quantity can't exceed {MAX_QTY_PER_LINE} per item")

        # Re-validate whenever this would set/increase a quantity - unlike
        # add_item above, this endpoint previously did zero product checks
        # at all, so the `else` branch below could insert a CartItem for
        # any product_id (delisted, unpriced, out of stock, even one that
        # doesn't exist) with nothing stopping it.
        product = db.get(Product, product_id)
        if not product:
            raise HTTPException(status_code=404, detail="Product not available")
        _check_purchasable(db, product, cart.store_id)

        if item:
            item.qty = body.qty
        else:
            db.add(CartItem(cart_id=cart.id, product_id=product_id, qty=body.qty))
        db.commit()

    db.refresh(cart)
    return _serialize_cart(db, cart)


@router.delete("/items/{product_id}", response_model=CartPublic)
def remove_item(
    product_id: int,
    response: Response,
    request: Request,
    store: str = Query(..., description="Store slug"),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    cart = _get_or_create_cart(db, store, user, request, response)
    item = db.scalar(select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product_id))
    if item:
        db.delete(item)
        db.commit()
    db.refresh(cart)
    return _serialize_cart(db, cart)
