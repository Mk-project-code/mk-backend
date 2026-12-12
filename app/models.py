from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship

from app.database import Base


class Product(Base):
    """
    Public product catalogue, sourced from the OCS master/delisted catalogue
    (see scraper-service). Rare/category-specific attributes that don't
    warrant their own column live in `attributes` (JSONB).

    NOTE: `retail_price_cad` is MK's own storefront price, set by staff.
    It is NOT populated from the OCS catalogue import — see
    ProductInternalPricing for the OCS wholesale cost, which is internal-only
    and never exposed through the public API.
    """

    __tablename__ = "products"

    id = Column(Integer, primary_key=True)

    # Explicit lengths below (String(N), not bare String) on every
    # column that's indexed, unique, or part of a composite unique
    # constraint - MSSQL can't build a key/index on an unbounded
    # VARCHAR(max) column (confirmed live: "column ... is of a type
    # that is invalid for use as a key column in an index"), unlike
    # Postgres, which indexes an unbounded VARCHAR/TEXT column fine.
    # Non-indexed String columns are left bare (-> VARCHAR(max) on
    # mssql), matching Postgres's original unbounded-VARCHAR semantics
    # since there's no indexing constraint forcing a bound on those.
    ocs_item_number = Column(String(100), nullable=False, index=True)
    ocs_variant_number = Column(String(100), nullable=False, unique=True, index=True)
    gtin = Column(String(50), index=True)

    category = Column(String(255), index=True)
    sub_category = Column(String(255), index=True)
    sub_sub_category = Column(String)

    product_name = Column(String(500), nullable=False, index=True)
    brand = Column(String(255), index=True)
    supplier_name = Column(String)

    short_description = Column(Text)
    long_description = Column(Text)

    size = Column(String(100), index=True)
    unit_of_measure = Column(String)
    # Explicit precision/scale below (Numeric(P, S), not bare Numeric) on
    # every numeric column in this file - confirmed live that a bare
    # Numeric silently becomes NUMERIC(18, 0) on mssql (SQL Server's own
    # default when none is given), rounding every value to a whole number
    # with no error - a real "43.3577 -> 43" data-loss bug caught by
    # inspecting seeded store coordinates after a real create_all() run.
    # Postgres's bare NUMERIC is arbitrary-precision by contrast, so this
    # never surfaced there.
    pack_size = Column(Numeric(10, 3))

    image_url = Column(Text)
    additional_images = Column(Text)

    plant_type = Column(String(100), index=True)
    street_name = Column(String)
    terpenes = Column(Text)

    thc_min = Column(Numeric(7, 4), index=True)
    thc_max = Column(Numeric(7, 4), index=True)
    cbd_min = Column(Numeric(7, 4), index=True)
    cbd_max = Column(Numeric(7, 4), index=True)
    net_weight = Column(Numeric(10, 3))

    craft = Column(Boolean, default=False, index=True)
    ontario_grown = Column(Boolean, default=False, index=True)
    store_brand = Column(Boolean, default=False)

    # OCS's own "is this carried in the catalogue" flag - NOT live store
    # inventory. Real shelf/stock state lives in StoreInventory below.
    catalogue_stock_status = Column(String)
    # nullable=False here (added after the fact - see migrations.py's
    # backfill-then-constrain step for existing rows) because every schema
    # that serializes this (ProductPublic/ItemAdminPublic/VariantOption in
    # schemas.py) declares it as a required bool, not Optional - a NULL row
    # would otherwise raise a pydantic validation error (-> 500) on any
    # endpoint returning it.
    is_delisted = Column(Boolean, nullable=False, default=False, index=True)

    # MK's own customer-facing price. NULL until staff price the product.
    retail_price_cad = Column(Numeric(10, 2), index=True)

    # Everything else from the OCS catalogue that doesn't need its own
    # column (grow/extraction details, device specs, minor cannabinoids...).
    # Generic JSON type (was Postgres JSONB) - stored as NVARCHAR(MAX) on
    # MSSQL with automatic Python-side serialize/deserialize; never queried
    # with JSON operators/containment anywhere in this codebase, so the
    # swap is transparent.
    attributes = Column(JSON)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset()
    )

    internal_pricing = relationship(
        "ProductInternalPricing",
        back_populates="product",
        uselist=False,
        cascade="all, delete-orphan",
    )


class ProductInternalPricing(Base):
    """
    Internal-only OCS wholesale cost data. Deliberately kept in a separate
    table from `products` so a public-facing query can never accidentally
    `SELECT *` its way into leaking wholesale cost to customers.

    Not joined by any public API route.
    """

    __tablename__ = "product_internal_pricing"

    id = Column(Integer, primary_key=True)
    product_id = Column(
        Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    ocs_unit_price = Column(Numeric(10, 2), nullable=False)
    ocs_currency = Column(String, default="CAD")
    imported_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    product = relationship("Product", back_populates="internal_pricing")

    __table_args__ = (UniqueConstraint("product_id", name="uq_product_internal_pricing_product_id"),)


class Store(Base):
    """
    A physical MontKailash store. Selecting a store scopes prices/stock
    everywhere in the storefront (see the .dc.html prototype's store picker
    in the header and age-gate) — nothing silently switches stores.
    """

    __tablename__ = "stores"

    id = Column(Integer, primary_key=True)
    slug = Column(String(100), nullable=False, unique=True, index=True)
    name = Column(String, nullable=False)
    address = Column(String)
    hours = Column(String)

    # Real coordinates for the Market & Pricing desk map (see
    # app/migrations.py — existing deployments get these backfilled for the
    # two known stores; new deployments get them via seed_defaults.py).
    # Nullable rather than required, since a newly-added store won't have
    # them until someone looks the address up.
    latitude = Column(Numeric(12, 8))
    longitude = Column(Numeric(12, 8))

    # The real city this store is in (e.g. "Burlington") - backfilled
    # alongside latitude/longitude in app/migrations.py. Used by the admin
    # "top ordered items near a city" report (routers/admin.py) to resolve
    # a typed city name to the store(s) within a radius of it, rather than
    # parsing it out of the free-text `address` string.
    city = Column(String)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())


class StoreInventory(Base):
    """
    Real per-store shelf stock, keyed by (store, product). This is what the
    .dc.html prototype's mock CATALOG[].stock/updated fields represent —
    DO NOT confuse with Product.catalogue_stock_status, which is OCS's own
    catalogue-level "is this carried at all" flag and means something
    different (see the note on that column).
    """

    __tablename__ = "store_inventory"

    id = Column(Integer, primary_key=True)
    store_id = Column(Integer, ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)

    # in | low | out | unknown - matches stockMeta() in MontKailash.dc.html
    stock_status = Column(String, nullable=False, default="unknown")

    updated_at = Column(
        DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset()
    )

    store = relationship("Store")
    product = relationship("Product")

    __table_args__ = (
        UniqueConstraint("store_id", "product_id", name="uq_store_inventory_store_product"),
    )


class User(Base):
    """
    A customer account. Separate from `StaffUser` (see below) — the
    .dc.html prototype keeps `signedIn`/`staffSignedIn` as independent
    flags with entirely different directories, and this schema mirrors
    that: a customer account must never double as a staff login.
    """

    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    email = Column(String(320), nullable=False, unique=True, index=True)
    # Nullable - an account created via Google Sign-In (routers/auth.py's
    # POST /auth/google) never sets one, since there's no password to
    # verify. A pre-existing password account that later links Google
    # (same email, see that endpoint) keeps its password_hash untouched -
    # linking only adds google_sub, it never clears the password.
    password_hash = Column(String, nullable=True)
    # Google's stable, unique "sub" claim for this person - looked up
    # first (not email) in POST /auth/google, since a real account is
    # keyed by Google's own identifier, not whatever email they currently
    # have attached to it. Nullable: most rows won't have one (password
    # signup is still the default path). Real uniqueness for non-NULL
    # values is a filtered index (ux_users_google_sub) in migrations.py,
    # same mssql-NULL-handling reasoning as referral_code above.
    google_sub = Column(String(255), index=True, nullable=True)
    # active | disabled - set by staff via /admin/users, mirrors
    # StaffUser.status below. A disabled account can't sign in (see
    # routers/auth.py's get_current_user/signin) but its historical orders
    # stay intact.
    status = Column(String, nullable=False, default="active")

    # This user's own shareable code (routers/referrals.py) - generated
    # once, at signup, never reused. `referred_by_user_id` is set at signup
    # time if the signup carried a valid ?ref= code and is never changed
    # after - see routers/orders.py's create_order for where the referrer
    # actually gets credited (on the referred user's first order, not at
    # signup, to match the existing "earn 500 points" copy without paying
    # out on a signup that never converts to a real order).
    # Not unique=True here (deliberately, mssql-specific): SQLAlchemy's
    # own unique=True would create a plain, non-filtered unique index via
    # create_all() - fine on Postgres (a standard unique index there
    # already allows unlimited NULLs), but on mssql a plain unique index
    # allows at most ONE NULL, which broke here live (every referral_code
    # NULL row past the first failed to insert with a duplicate-key error
    # on ix_users_referral_code). Real uniqueness for the non-NULL values
    # is enforced by ux_users_referral_code instead (see
    # app/migrations.py's WHERE referral_code IS NOT NULL filtered index,
    # which runs on every startup - fresh DB or existing).
    referral_code = Column(String(50), index=True, nullable=True)
    referred_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    referred_by = relationship("User", remote_side=[id])


class UserSession(Base):
    """
    Server-side session backing the customer auth cookie (see routers/auth.py).
    Storing sessions in the DB (rather than a signed/stateless cookie) means
    signing out - or an admin revoking a session - actually invalidates it.
    """

    __tablename__ = "user_sessions"

    token = Column(String(255), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    expires_at = Column(DateTime(timezone=True), nullable=False)

    user = relationship("User")


class PasswordResetCode(Base):
    """
    A one-time OTP emailed to a customer who requested a password reset
    (routers/auth.py's request_password_reset/reset_password). `code_hash`
    is hashed with the same bcrypt context as a real password (see
    security.py's hash_password/verify_password) rather than stored in the
    clear - a leaked DB row shouldn't hand out live reset codes. Consumed
    (or expired) codes are left in place rather than deleted, same as
    LoginEvent below, so there's a real audit trail of reset attempts.
    """

    __tablename__ = "password_reset_codes"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash = Column(String, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    user = relationship("User")


class Cart(Base):
    """
    A store-bound cart (see the .dc.html prototype's store-scoped UX — the
    selected store is always visible and nothing silently switches stores,
    so a cart belongs to exactly one store). Owned either by a signed-in
    `user_id` or, for guests, by an opaque `guest_token` handed out as a
    cookie (see routers/cart.py) — never both at once.
    """

    __tablename__ = "carts"

    id = Column(Integer, primary_key=True)
    store_id = Column(Integer, ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    # Not unique=True here - same mssql-specific reasoning as
    # User.referral_code above (a plain unique index allows only one NULL
    # on mssql, and most carts belong to a signed-in user_id with
    # guest_token NULL - would break on literally the second logged-in
    # user's cart). Real uniqueness for the non-NULL values is enforced by
    # app/migrations.py's ux_carts_guest_token filtered index instead.
    guest_token = Column(String(255), index=True, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset()
    )

    store = relationship("Store")
    user = relationship("User")
    items = relationship("CartItem", back_populates="cart", cascade="all, delete-orphan")

    # A signed-in user has at most one cart per store; guest carts (user_id
    # NULL) are unlimited - deduped by guest_token instead, which is
    # already globally unique. NOT expressed as a UniqueConstraint here
    # (deliberately, mssql-specific): confirmed live that mssql's composite
    # unique index treats a full (store_id, NULL) tuple as an ordinary
    # value that must itself be unique - unlike Postgres, which treats any
    # NULL in a unique key as always-distinct - so a plain
    # UniqueConstraint("store_id", "user_id") broke on the very first
    # migration run, the moment a store had more than one guest cart (186
    # of them, in the real data). Real uniqueness for the non-NULL
    # (signed-in) case is enforced by app/migrations.py's
    # ux_cart_store_user filtered index instead - same fix as
    # ux_carts_guest_token/ux_users_referral_code elsewhere in this file.


class CartItem(Base):
    __tablename__ = "cart_items"

    id = Column(Integer, primary_key=True)
    cart_id = Column(Integer, ForeignKey("carts.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    qty = Column(Integer, nullable=False, default=1)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset()
    )

    cart = relationship("Cart", back_populates="items")
    product = relationship("Product")

    __table_args__ = (UniqueConstraint("cart_id", "product_id", name="uq_cart_item_cart_product"),)


class Order(Base):
    """
    A placed order. `status` is a single current-state string (`placed` |
    `preparing` | `out_for_delivery` | `ready_for_pickup` | `delivered` |
    `picked_up` | `cancelled`) - this mirrors the .dc.html prototype's own
    model exactly: it doesn't keep a timestamped history of status changes
    either, `timelineFor()` derives the whole 4-step tracking timeline
    (see OrderTrackingPage.dc.html) from this one field plus `fulfilment`
    (see order_timeline() in routers/orders.py, ported from that function).

    `user_id` is nullable: historically because "guest checkout is always
    available" per AuthPage.dc.html (online ordering has since dropped
    that - see routers/orders.py's create_order), and now also because a
    freshly-taken `channel="phone"` order starts with no account attached
    until a staff member links it via a scanned in-store QR code (see
    routers/instore.py's link_phone_order).
    """

    __tablename__ = "orders"

    id = Column(Integer, primary_key=True)
    order_number = Column(String(50), nullable=False, unique=True, index=True)

    store_id = Column(Integer, ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    fulfilment = Column(String, nullable=False)  # delivery | pickup
    fulfilment_slot = Column(String)  # e.g. "Today 3-4pm" - display text, not a real dispatch slot system yet

    # How the order was taken - online (customer self-checkout, the
    # original/default flow), phone (staff took it over the phone, starts
    # with user_id NULL until linked via a scanned in-store QR code - see
    # routers/instore.py), or in_store (a staff-rung walk-in sale, created
    # already linked since the QR is scanned before checkout in that flow).
    channel = Column(String, nullable=False, default="online")
    status = Column(String, nullable=False, default="preparing")

    contact_name = Column(String, nullable=False)
    contact_email = Column(String, nullable=False)
    contact_phone = Column(String)

    # Only meaningful when fulfilment == "delivery" - null for pickup
    # orders. Previously collected in the checkout UI and then silently
    # dropped (CreateOrderRequest never included it), so every delivery
    # order was recorded with no address anywhere - /admin/delivery had to
    # work off contact info alone.
    delivery_address = Column(String)
    delivery_postal = Column(String)
    # Same purpose as SavedAddress's own unit_number/buzzer_code (see that
    # model) - checkout also accepts a fresh one-off address, not just a
    # saved one, so these live on the order itself too rather than only
    # existing when a saved address was used.
    delivery_unit_number = Column(String(50))
    delivery_buzzer_code = Column(String(100))

    subtotal = Column(Numeric(10, 2), nullable=False)
    # TODO: not wired to a real rewards ledger yet - see the rewards
    # backend work in the conversion plan. Recorded here so the order
    # total is right once it is, without a schema change.
    points_applied = Column(Integer, nullable=False, default=0)
    points_discount = Column(Numeric(10, 2), nullable=False, default=0)
    tax = Column(Numeric(10, 2), nullable=False)
    total = Column(Numeric(10, 2), nullable=False)

    # Display-only, matching the prototype's mock data - not a real
    # dispatch/ETA system.
    delivery_eta = Column(String)
    delivery_driver = Column(String)

    # Uber-style handoff confirmation - generated once at order creation
    # (routers/orders.py's price_and_create_order) for delivery orders
    # only, null for pickup. Stored plaintext (not hashed like
    # PasswordResetCode): the customer must read it back verbatim, same
    # trust level as User.referral_code, just order-scoped and short-
    # lived instead of account-scoped. Never exposed to the driver via
    # any driver-facing schema - the driver only learns it by asking the
    # customer at the door.
    delivery_pin = Column(String(10), nullable=True)

    # Live tracking's destination pin - resolved once at order creation
    # from delivery_postal (see routers/orders.py), same nullable-on-
    # geocoding-failure pattern as DeliveryAssignment.distance_km. Null
    # for pickup orders and whenever the postal code couldn't be geocoded.
    delivery_lat = Column(Numeric(9, 6), nullable=True)
    delivery_lng = Column(Numeric(9, 6), nullable=True)

    placed_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset()
    )

    store = relationship("Store")
    user = relationship("User")
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")


class OrderItem(Base):
    """
    A line item, snapshotting `unit_price` at the moment of purchase so a
    later price change on the product doesn't rewrite order history.
    """

    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    qty = Column(Integer, nullable=False)
    unit_price = Column(Numeric(10, 2), nullable=False)

    order = relationship("Order", back_populates="items")
    product = relationship("Product")


class Claim(Base):
    """
    A customer-filed product claim (see routers/claims.py) - launch scope
    is Vapes only, within 48 hours of the order's placed_at (enforced
    server-side at creation, not just in the UI). Product fields are
    snapshotted at submission time, same reasoning as OrderItem.unit_price
    above: a later catalogue edit must never rewrite an already-filed
    claim. `reason_code` is a plain string, not a DB-enforced enum/lookup
    table - same convention Notification.type already uses - since the
    reason list is expected to grow informally over time; adding one is a
    one-line change in routers/claims.py, no migration.

    `resolved_by`/`resolved_at` mirror BrandProductEditRequest's own
    reviewed_by/reviewed_at pair - the closest existing approve/reject
    pattern in this codebase. There's no refund/credit side effect on
    approval yet (no real payment gateway exists in this app at all) -
    approving just records the decision; staff handle the actual
    resolution (replacement, in-store credit) outside the app for now.
    """

    __tablename__ = "claims"

    id = Column(Integer, primary_key=True)
    claim_number = Column(String(50), nullable=False, unique=True, index=True)

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # No ondelete here (plain reference, not CASCADE) - order_item_id below
    # already reaches claims from orders via order_items -> claims, and
    # MSSQL refuses to create two convergent CASCADE paths into the same
    # table ("may cause cycles or multiple cascade paths", confirmed live).
    # order_item_id is the one that actually cascades on an order delete.
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False, index=True)
    order_item_id = Column(Integer, ForeignKey("order_items.id", ondelete="CASCADE"), nullable=False, index=True)
    store_id = Column(Integer, ForeignKey("stores.id"), nullable=False, index=True)

    # Snapshot of the claimed product at submission time - see class
    # docstring for why these aren't just read live off Product.
    product_name = Column(String(500), nullable=False)
    brand = Column(String(255))
    category = Column(String(255), nullable=False)
    sku = Column(String(100))
    gtin = Column(String(50))
    size = Column(String(100))

    reason_code = Column(String(100), nullable=False)
    units = Column(Integer, nullable=False, default=1)
    lot_number = Column(String(100), nullable=False)
    additional_comments = Column(Text)

    # Explicit length since this is index=True - see Product's own comment
    # on this gotcha, models.py:35-43.
    status = Column(String(20), nullable=False, default="submitted", index=True)  # submitted | approved | denied

    resolution_notes = Column(Text)
    resolved_by = Column(Integer, ForeignKey("staff_users.id"), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)

    user = relationship("User")
    order = relationship("Order")
    order_item = relationship("OrderItem")
    store = relationship("Store")
    resolver = relationship("StaffUser")
    photos = relationship("ClaimPhoto", back_populates="claim", cascade="all, delete-orphan")


class ClaimPhoto(Base):
    """
    One of the two required supporting photos per claim (product, and
    packaging showing the lot code - see routers/claims.py's upload-photo
    endpoint). First "several photos per record" table in this codebase -
    structurally the same one-to-many shape as OrderItem is to Order.
    """

    __tablename__ = "claim_photos"

    id = Column(Integer, primary_key=True)
    claim_id = Column(Integer, ForeignKey("claims.id", ondelete="CASCADE"), nullable=False, index=True)
    photo_type = Column(String(20), nullable=False)  # product | packaging
    url = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    claim = relationship("Claim", back_populates="photos")


class ProductReview(Base):
    """
    A customer's review of a product they actually bought (see
    routers/products.py's get_product_reviews/create_product_review) -
    verified-purchase only, enforced server-side via a real OrderItem on a
    delivered/picked-up Order, never trusted from the client. One review
    per (user, product) ever - no edit/resubmit flow in this first pass.

    `order_item_id` isn't client-supplied - the backend picks the
    qualifying purchase itself at submission time, kept here purely so
    staff reviewing the moderation queue can see which real order backs
    the review. `status` starts "pending" and is pre-moderated like
    Claim.status, but unlike claims the submitting customer is shown their
    own review immediately as if it were already live (see the Community
    section plan) - approve/reject never fires a notification, since one
    would contradict what the customer already believes happened.
    """

    __tablename__ = "product_reviews"
    __table_args__ = (UniqueConstraint("user_id", "product_id", name="uq_product_reviews_user_product"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    order_item_id = Column(Integer, ForeignKey("order_items.id"), nullable=False)

    rating = Column(Integer, nullable=False)  # 1-5, validated in the request schema
    title = Column(String(150))
    body = Column(Text, nullable=False)

    status = Column(String(20), nullable=False, default="pending", index=True)  # pending | approved | rejected
    moderated_by = Column(Integer, ForeignKey("staff_users.id"), nullable=True)
    moderated_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)

    user = relationship("User")
    product = relationship("Product")
    order_item = relationship("OrderItem")
    moderator = relationship("StaffUser")


class CommunityPost(Base):
    """
    A staff-authored Community update (announcement, new arrival, promo -
    see routers/admin_community.py) - modeled on YouTube's Community tab:
    only staff create top-level posts, customers can only like/comment.
    No status field - staff are already trusted, a post is live the
    moment it's created, same as any other direct staff action here.
    """

    __tablename__ = "community_posts"

    id = Column(Integer, primary_key=True)
    author_staff_id = Column(Integer, ForeignKey("staff_users.id"), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)

    author = relationship("StaffUser")
    likes = relationship("CommunityPostLike", back_populates="post", cascade="all, delete-orphan")
    comments = relationship("CommunityPostComment", back_populates="post", cascade="all, delete-orphan")
    images = relationship(
        "CommunityPostImage", back_populates="post", cascade="all, delete-orphan", order_by="CommunityPostImage.id"
    )


class CommunityPostImage(Base):
    """One of a post's photos (Facebook-style multi-image posts, not just
    one) - structurally the same one-to-many shape as ClaimPhoto is to
    Claim. Order shown to customers follows insertion order (see
    CommunityPost.images' order_by)."""

    __tablename__ = "community_post_images"

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("community_posts.id", ondelete="CASCADE"), nullable=False, index=True)
    url = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    post = relationship("CommunityPost", back_populates="images")


class CommunityPostLike(Base):
    """One customer's like on a CommunityPost - a plain toggle, no
    moderation needed since liking isn't content creation."""

    __tablename__ = "community_post_likes"
    __table_args__ = (UniqueConstraint("post_id", "user_id", name="uq_community_post_likes_post_user"),)

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("community_posts.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    post = relationship("CommunityPost", back_populates="likes")
    user = relationship("User")


class CommunityPostComment(Base):
    """
    A customer's comment on a CommunityPost - publishes immediately, no
    pre-moderation queue (unlike ProductReview). Staff moderate after the
    fact instead: delete a comment outright if it needs removing (see
    routers/admin_community.py's delete_comment), there's no "pending" or
    "rejected" state to track.
    """

    __tablename__ = "community_post_comments"

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("community_posts.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    body = Column(Text, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)

    post = relationship("CommunityPost", back_populates="comments")
    user = relationship("User")


class RewardsAccount(Base):
    """
    One row per user. `points_balance` is a running total kept in sync by
    RewardsLedger entries (earn on order placed, spend on redemption) -
    see routers/rewards.py's tierFor()/redeem() ported from the .dc.html
    prototype's identically-named functions.
    """

    __tablename__ = "rewards_accounts"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    points_balance = Column(Integer, nullable=False, default=0)

    user = relationship("User")


class RewardsLedgerEntry(Base):
    __tablename__ = "rewards_ledger"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    points = Column(Integer, nullable=False)  # positive = earned, negative = redeemed
    reason = Column(String, nullable=False)  # e.g. "Order MK-10001", "Redeemed: $5 off your next order"
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    user = relationship("User")


class RewardsRedemption(Base):
    """
    Records a redemption from the static REDEMPTION_CATALOG (see
    routers/rewards.py) - the catalog itself isn't a DB table, same as
    TIERS/TIER_BENEFITS in the source, since it's fixed reference data.
    """

    __tablename__ = "rewards_redemptions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    catalog_id = Column(String, nullable=False)
    cost = Column(Integer, nullable=False)
    redeemed_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    user = relationship("User")


class WishlistItem(Base):
    __tablename__ = "wishlist_items"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    product = relationship("Product")

    __table_args__ = (UniqueConstraint("user_id", "product_id", name="uq_wishlist_user_product"),)


class PriceWatch(Base):
    """
    A price/stock alert on a product (see RewardsPage/account "Price
    alerts" and WishlistPage.dc.html's NewWatch dialog). `threshold` is
    the price the customer wants to be notified at or below; null means
    "notify on any restock" rather than a price target.
    """

    __tablename__ = "price_watches"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    threshold = Column(Numeric(10, 2), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    product = relationship("Product")

    __table_args__ = (UniqueConstraint("user_id", "product_id", name="uq_watch_user_product"),)


class Notification(Base):
    """
    A real, already-triggered event surfaced in the dashboard bell (see
    components/account/DashboardHeader.js) - never a fabricated/synthetic
    feed. `type` is a short machine tag ("order_placed" | "order_update" |
    "points_earned" | "points_redeemed" | "price_alert" | "restock") used
    for the icon shown; `title`/`body` are the already-rendered display
    text so the frontend never has to re-derive copy from `type`. Written
    by routers/notifications.py's `notify()` helper from the handful of
    real mutation points listed there - never a polling/background job.
    """

    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    type = Column(String, nullable=False)
    title = Column(String, nullable=False)
    body = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    read_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User")


class SavedAddress(Base):
    """
    A customer's saved delivery address (see account/delivery.js) - purely
    a reusable address book for prefilling checkout's own free-text
    delivery_address/delivery_postal fields (see Order above); doesn't
    replace those columns or require checkout to change.
    """

    __tablename__ = "saved_addresses"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    label = Column(String, nullable=False)  # e.g. "Home", "Work"
    address = Column(String, nullable=False)
    postal_code = Column(String, nullable=False)
    # Both optional free text - most houses need neither. Drivers never go
    # up to an individual unit (safety policy: the customer comes down to
    # the vehicle), so unit_number here is for the customer's own record/ID
    # matching only, not a delivery destination. buzzer_code covers either
    # a literal buzzer code or a name to page at an intercom, whichever the
    # building uses - one free-text field since that's inherently
    # building-specific, not a fixed enum.
    unit_number = Column(String(50), nullable=True)
    buzzer_code = Column(String(100), nullable=True)
    is_default = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    user = relationship("User")


class JournalEntry(Base):
    """
    A customer's own cannabis journal entry (see account/journal.js) -
    "log strains and effects to track what works for you". `product_id` is
    nullable so an entry can point at a real catalogue product (e.g. one
    they've actually ordered) or a free-text `strain_name` for anything
    bought elsewhere; at least one of the two is expected to be set by the
    API layer, not enforced at the DB level (same style as PriceWatch's
    nullable `threshold` meaning something rather than being invalid).
    """

    __tablename__ = "journal_entries"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)
    strain_name = Column(String, nullable=True)
    effects = Column(String, nullable=True)
    rating = Column(Integer, nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    product = relationship("Product")
    user = relationship("User")


class StaffUser(Base):
    """
    A MontKailash employee account for /admin - entirely separate from
    `User` (customers). See the .dc.html prototype's STAFF_DIRECTORY /
    staffSignedIn: a staff login must never double as a customer login,
    and vice versa.
    """

    __tablename__ = "staff_users"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    email = Column(String(320), nullable=False, unique=True, index=True)
    password_hash = Column(String, nullable=False)
    title = Column(String)
    role = Column(String, nullable=False)  # admin | manager | analyst | dispatcher
    store_id = Column(Integer, ForeignKey("stores.id"), nullable=True)
    status = Column(String, nullable=False, default="active")  # active | suspended

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    store = relationship("Store")


class StaffSession(Base):
    __tablename__ = "staff_sessions"

    token = Column(String(255), primary_key=True)
    staff_user_id = Column(Integer, ForeignKey("staff_users.id", ondelete="CASCADE"), nullable=False, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    expires_at = Column(DateTime(timezone=True), nullable=False)

    staff_user = relationship("StaffUser")


class BrandUser(Base):
    """
    A vendor/brand-side login (e.g. "BLK MKT", "Carmel") - entirely
    separate from both `User` (customers) and `StaffUser` (employees), same
    "never double as another login" rule as StaffUser above. Scoped to
    exactly one brand via `brand_name`, which must match Product.brand's
    stored string exactly (brand names are typed inconsistently elsewhere -
    e.g. "BlkMkt" vs the actually-stored "BLK MKT" - so this is deliberately
    a plain string set once at invite time by staff, not free text the
    brand user can change themselves).
    """

    __tablename__ = "brand_users"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    email = Column(String(320), nullable=False, unique=True, index=True)
    password_hash = Column(String, nullable=False)
    brand_name = Column(String(255), nullable=False, index=True)
    status = Column(String, nullable=False, default="active")  # active | suspended

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())


class Driver(Base):
    """
    A delivery driver login - a fourth account type alongside customer
    (User), staff (StaffUser), and brand (BrandUser), same "never double
    as another login" rule, same shared JWT/bcrypt machinery from
    app/security.py (only the "typ" claim differs: "driver"). Unlike
    BrandUser (staff-invited only), a driver self-signs-up like a customer
    (see routers/driver_auth.py).

    account_status mirrors BrandUser.status (active/suspended - can this
    login at all). verification_status is separate and real from day one:
    "a driver can't go online until staff approve their documents" is a
    hard rule in the Driver App proposal, even though the approval queue
    itself (DriverDocument + admin review) is later, separately-planned
    work - so this starts at "pending" and has no path to "approved" yet.
    is_online/store_id/vehicle_make_model are likewise real columns now
    (not added later) so that future work doesn't need a migration to add
    them - this codebase's Base.metadata.create_all() only creates
    brand-new tables, it doesn't alter existing ones (see Store.city's own
    migrations.py entry for that exact gap).
    """

    __tablename__ = "drivers"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    email = Column(String(320), nullable=False, unique=True, index=True)
    phone = Column(String(50))
    password_hash = Column(String, nullable=False)

    account_status = Column(String, nullable=False, default="active")  # active | suspended
    verification_status = Column(String, nullable=False, default="pending")  # pending | approved | rejected
    is_online = Column(Boolean, nullable=False, default=False)

    store_id = Column(Integer, ForeignKey("stores.id", ondelete="SET NULL"), nullable=True, index=True)
    vehicle_make_model = Column(String(255), nullable=True)

    # Stage 2 (Registration) - added after `drivers` already had real rows
    # from Stage 1, so these four need an app/migrations.py entry too (see
    # that file's own note on this exact gap). background_check_consent_at
    # is a plain consent timestamp, not an integration with any background-
    # check vendor - that's still an open question for the team, and
    # doesn't block this.
    background_check_consent_at = Column(DateTime(timezone=True), nullable=True)
    verified_by = Column(Integer, ForeignKey("staff_users.id"), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verification_notes = Column(Text, nullable=True)

    # Driver App Stage 4 (push notifications) - the current FCM
    # registration token for this driver's device, re-saved on every app
    # launch/token-refresh (see routers/driver_delivery.py's
    # register_push_token). Null until the driver app has ever registered
    # one - app/fcm.py's send_driver_push no-ops rather than erroring on a
    # null token, same "missing config visible, never crashes the action
    # it rides along with" rule as app/push.py's brand web push.
    fcm_token = Column(String, nullable=True)

    # Shown to the customer on their order-tracking screen alongside the
    # driver's name (app/routers/orders.py's _serialize_order) - purely
    # cosmetic, never used for ID verification (that's the driver-side
    # "I verified the recipient's ID" checkbox in ProofOfDelivery, a
    # completely separate concern). Null until the driver app has ever
    # uploaded one.
    profile_photo_url = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    store = relationship("Store")
    documents = relationship("DriverDocument", back_populates="driver", cascade="all, delete-orphan")
    assignments = relationship("DeliveryAssignment", back_populates="driver")


class DeliveryAssignment(Base):
    """
    Driver App Stage 3 (Backend Assignment Core) - a real offer/accept/
    decline loop, replacing the "write a staff name onto the order"
    illusion of assignment that existed before this. Order.status stays
    the single source of truth for delivery progress (preparing ->
    out_for_delivery -> delivered, driven by admin.py's advance_delivery)
    - this table only tracks whether a driver has agreed to carry a given
    order, not the delivery's own progress. Giving the driver their own
    status-advance controls is Stage 5, not this one.

    One order can have many of these over time (declined/expired offers,
    then a fresh one to the next driver) - there's no DB-level constraint
    limiting it to one active row per order, that's enforced in
    app/routers/driver_assignments.py / admin.py at creation time instead.
    """

    __tablename__ = "delivery_assignments"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(20), nullable=False, default="offered")  # offered | accepted | declined | expired
    offered_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    responded_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)

    # Computed once, at offer-creation time, from the store/delivery-postal
    # haversine distance (same geocoding pipeline app/delivery.py's
    # validate_delivery_radius already uses) and whatever DriverPayoutRate
    # was current at that moment - then never recalculated. This is what
    # makes a driver's payout immune to the rate being edited later, same
    # "a confirmed delivery fee never increases" discipline as the Fee
    # Engine. Both nullable: geocoding can fail (bad postal, store missing
    # coordinates), and payout math must never block offering a delivery.
    distance_km = Column(Numeric(10, 2), nullable=True)
    payout_amount = Column(Numeric(10, 2), nullable=True)

    # Live GPS position, updated by the driver app over the location
    # WebSocket (app/websockets.py) while this assignment is "accepted" -
    # not a route history, just "where is the driver right now." Persisted
    # (not just relayed in-memory) so a reconnecting customer socket, or a
    # REST fallback, always has a last-known position. All nullable: most
    # of this row's lifetime (before pickup, after delivery) has no live
    # position to show.
    current_lat = Column(Numeric(9, 6), nullable=True)
    current_lng = Column(Numeric(9, 6), nullable=True)
    location_updated_at = Column(DateTime(timezone=True), nullable=True)

    order = relationship("Order")
    driver = relationship("Driver", back_populates="assignments")
    proof_of_delivery = relationship("ProofOfDelivery", back_populates="assignment", uselist=False, cascade="all, delete-orphan")


class DriverPayoutRate(Base):
    """
    Single-row table holding the current driver payout rate ($/km) - the
    one setting this codebase makes genuinely admin-editable rather than a
    hard-coded Python constant (unlike rewards.py's TIERS, delivery.py's
    MAX_DELIVERY_RADIUS_KM, etc., all of which stay hard-coded pending a
    real settings system). Lazily created with the $0.70 default on first
    read - see app/routers/driver_assignments.py's _get_or_create_payout_rate,
    same "lazily creates one on first call" shape as RewardsAccount.
    """

    __tablename__ = "driver_payout_rates"

    id = Column(Integer, primary_key=True)
    rate_per_km = Column(Numeric(10, 2), nullable=False, default=0.70)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset()
    )
    updated_by = Column(Integer, ForeignKey("staff_users.id"), nullable=True)

    updater = relationship("StaffUser")


class ProofOfDelivery(Base):
    """
    Driver App Stage 5 (Active Delivery) - the handoff photo + driver-
    asserted ID/age confirmation that closes out a delivery. id_verified
    is a checkbox the driver ticks, not real ID-scanning/age-verification
    software - AGCO's actual requirement for this is still an open team
    question from the original proposal. One per DeliveryAssignment
    (accepted assignment -> at most one completed delivery).
    """

    __tablename__ = "proof_of_delivery"

    id = Column(Integer, primary_key=True)
    assignment_id = Column(Integer, ForeignKey("delivery_assignments.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    photo_url = Column(Text, nullable=False)
    id_verified = Column(Boolean, nullable=False, default=False)
    captured_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    assignment = relationship("DeliveryAssignment", back_populates="proof_of_delivery")


class DriverDocument(Base):
    """
    One document a driver has uploaded (licence, vehicle registration,
    insurance) - a plain upload record, no individual approve/reject
    state of its own. The review decision is made on the driver as a
    whole (see Driver.verification_status/verified_by/verified_at above),
    not per-document - "staff approve their documents" (the proposal's own
    phrasing) reads as reviewing the bundle, then approving the driver,
    not a per-document state machine nothing has asked for.
    """

    __tablename__ = "driver_documents"

    id = Column(Integer, primary_key=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    doc_type = Column(String(50), nullable=False)  # license | vehicle_registration | insurance
    url = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    driver = relationship("Driver", back_populates="documents")


class BrandProductEditRequest(Base):
    """
    A single field-level edit a brand user has proposed for one of their
    own products - held here in a pending state until a manager/analyst
    staff member approves or rejects it (see routers/admin_brand.py,
    ADMIN_TAB_ROLES["brandedits"] in routers/staff_auth.py). This is a
    genuine moderation queue, unlike ProductPriceChange above (a write-once
    log of edits that already happened) - the Product row itself is
    untouched until approval.

    One row per edited field rather than one row per submission (a JSON
    blob of several fields at once) - lets a reviewer approve/reject each
    field independently instead of all-or-nothing.

    `field`/`new_value` are re-applied to the matching Product row after
    every OCS catalogue import (see app/catalogue_corrections.py's
    reapply_brand_edits) - OCS's own import overwrites every mapped column,
    including the exact ones brands edit here (images, descriptions, THC/
    CBD, terpenes), so an approval has to survive that or it'll silently
    regress on the next re-import - the same class of bug already caught
    once for infused-pre-roll categories.
    """

    __tablename__ = "brand_product_edit_requests"

    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    brand_user_id = Column(Integer, ForeignKey("brand_users.id", ondelete="CASCADE"), nullable=False, index=True)
    field = Column(String(50), nullable=False)
    old_value = Column(Text)
    new_value = Column(Text)
    # Explicit length (String(20), not bare String) since this is
    # index=True - MSSQL can't build an index on an unbounded VARCHAR(max)
    # column (see Product's own comment on this same gotcha, models.py:35-43).
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending | approved | rejected

    reviewed_by = Column(Integer, ForeignKey("staff_users.id"), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)

    product = relationship("Product")
    brand_user = relationship("BrandUser")
    reviewer = relationship("StaffUser")


class BrandNotification(Base):
    """
    A real, already-triggered event surfaced in the brand portal's own
    notification bell - same "never synthetic" rule as the customer-facing
    Notification above (see that model's docstring), just scoped to
    BrandUser instead of User. Written by routers/brand_notifications.py's
    notify_brand() helper, called from exactly four places, each an
    already-existing mutation point in routers/admin_brand.py:
    approve_brand_edit ("edit_approved"), reject_brand_edit
    ("edit_rejected"), and toggle_suspend_brand in both directions
    ("account_suspended"/"account_reactivated"). Deliberately NOT written
    for standing states like an incomplete product listing - those already
    live on the dashboard (routers/brand_dashboard.py's incomplete_products)
    as a passive widget, not a one-time event, so turning them into
    notifications would mean either nagging on every check or needing
    separate dedup logic this table isn't built for.
    """

    __tablename__ = "brand_notifications"

    id = Column(Integer, primary_key=True)
    brand_user_id = Column(Integer, ForeignKey("brand_users.id", ondelete="CASCADE"), nullable=False, index=True)
    type = Column(String, nullable=False)
    title = Column(String, nullable=False)
    body = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    read_at = Column(DateTime(timezone=True), nullable=True)

    brand_user = relationship("BrandUser")


class BrandPushSubscription(Base):
    """
    One row per browser/device a brand user has opted into real Web Push
    for (routers/brand_push.py) - a brand can have more than one (phone +
    laptop), each with its own subscription. endpoint/p256dh/auth are the
    exact three fields the Push API's PushSubscription.toJSON() returns
    (https://developer.mozilla.org/docs/Web/API/PushSubscription) - kept
    as separate columns rather than one JSON blob since `endpoint` alone
    (unique per browser+origin) is what a resend/cleanup needs to look up
    or delete a specific subscription by.

    endpoint_hash, not endpoint itself, carries the unique index - real
    push endpoint URLs (FCM/Mozilla autopush) commonly run past MSSQL's
    ~900-byte practical index-key limit (the same class of bug already
    hit twice in this file - see Product's own comment above and
    BrandProductEditRequest.status's), so a fixed-length SHA-256 hex
    digest is indexed instead; the raw endpoint is kept unindexed
    (Text) purely for reference/debugging.

    Deliberately separate from BrandNotification above - not every
    BrandNotification necessarily gets pushed (see send_brand_push's own
    docstring on the "don't push everything" rule KS asked for), and a
    push send/failure here has nothing to do with the in-app bell's
    read/unread state.
    """

    __tablename__ = "brand_push_subscriptions"

    id = Column(Integer, primary_key=True)
    brand_user_id = Column(Integer, ForeignKey("brand_users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint = Column(Text, nullable=False)
    endpoint_hash = Column(String(64), nullable=False, unique=True)  # sha256 hexdigest of endpoint
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())

    brand_user = relationship("BrandUser")


class AuditLogEntry(Base):
    """
    One row per staff-mutating admin action - see logAudit() in
    MontKailash.dc.html, called from every role/staff/pricing/inventory/
    delivery mutation in the admin dashboard.
    """

    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True)
    actor = Column(String, nullable=False)
    action = Column(String, nullable=False)
    target = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())


class LoginEvent(Base):
    """
    One row per sign-in attempt (customer or staff), success or failure -
    the security/login-audit trail requested alongside the JWT auth
    overhaul. Deliberately separate from AuditLogEntry above, which only
    covers staff-mutating admin actions after sign-in, not the sign-in
    attempt itself. Surfaced read-only via GET /admin/login-events.
    """

    __tablename__ = "login_events"

    id = Column(Integer, primary_key=True)
    actor_type = Column(String(20), nullable=False, index=True)  # "customer" | "staff" | "brand" | "driver"
    email = Column(String(320), nullable=False, index=True)
    success = Column(Boolean, nullable=False)
    failure_reason = Column(String)
    ip_address = Column(String)
    user_agent = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)


class ScrapeJob(Base):
    """
    History/status of scraper-service runs triggered from the admin
    dashboard's Scraping controls tab (see app/scraping.py,
    routers/admin_scraping.py). scraper-service itself keeps no job
    tracking of its own - its entrypoint scripts just print a one-line
    summary to stdout (see scraper-service/run_import.py,
    run_competitor_pricing.py) - this table is what makes a run observable
    from the admin UI (queued/running/succeeded/failed, who triggered it,
    when) instead of purely CLI/terminal-log-based.
    """

    __tablename__ = "scrape_jobs"

    id = Column(Integer, primary_key=True)
    job_type = Column(String, nullable=False)  # "ocs_import" | "competitor_pricing" | "direct_site_pricing"
    status = Column(String, nullable=False, default="queued")  # queued | running | succeeded | failed
    triggered_by = Column(String, nullable=False)
    source_file = Column(String)  # uploaded .xlsx filename, ocs_import only (see admin_scraping.py's upload endpoint)

    started_at = Column(DateTime(timezone=True))
    finished_at = Column(DateTime(timezone=True))
    stdout = Column(Text)
    stderr = Column(Text)
    summary = Column(JSON)  # best-effort parse of the script's final print() - see app/scraping.py's _parse_summary

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())


class ScrapeSchedule(Base):
    """
    Per-job-type auto-run schedule, set from the admin Scraping controls
    tab's "Auto-run" panel alongside the existing manual "Run job now" /
    upload-triggered paths (see app/scrape_scheduler.py, which polls these
    rows and queues a ScrapeJob - triggered_by="scheduler" - once
    interval_hours have elapsed since that job_type's last run). One row
    per job_type, upserted in place rather than accumulating history -
    only the current setting matters.
    """

    __tablename__ = "scrape_schedules"

    job_type = Column(String(50), primary_key=True)  # "ocs_import" | "competitor_pricing" | "direct_site_pricing"
    enabled = Column(Boolean, nullable=False, default=False)
    interval_hours = Column(Numeric(6, 2), nullable=True)  # NULL while disabled

    updated_by = Column(String)
    updated_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset())


class CompetitorStore(Base):
    """
    A competitor cannabis retail store, populated by
    scraper-service/sources/competitor_pricing.py from two real sources:
    AGCO's public "Authorized to Open" retail registry (source="agco" -
    the regulator's own list, one row per licensed store) and
    bestbangforyourbud.com's store directory (source="bestbangforyourbud" -
    the store this service actually scrapes live prices from). A store can
    legitimately have rows from both sources; they're not deduped against
    each other because there's no reliable shared key across them (AGCO's
    registry has no BBFYB store-page URL, and vice versa) - `(source,
    external_id)` is unique per source instead.
    """

    __tablename__ = "competitor_stores"

    id = Column(Integer, primary_key=True)
    source = Column(String(50), nullable=False, index=True)  # "agco" | "bestbangforyourbud"
    # part of the composite uq_competitor_store_source_external_id
    # UniqueConstraint below - needs a bound for the same reason the
    # individually-index=True columns above do.
    external_id = Column(String(255), nullable=False)  # AGCO OBJECTID, or BBFYB store-page slug

    name = Column(String, nullable=False)
    address = Column(String)
    city = Column(String(255), index=True)
    province = Column(String)
    postal_code = Column(String)
    latitude = Column(Numeric(17, 13))
    longitude = Column(Numeric(17, 13))
    website = Column(String)
    source_url = Column(Text)  # the BBFYB store page, when source="bestbangforyourbud"

    updated_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset())

    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_competitor_store_source_external_id"),)


class CompetitorPrice(Base):
    """
    One row per (competitor store, distinct product listing) - the current
    scraped price, upserted in place each run rather than kept as a growing
    history table (see competitor_pricing.py). `product_id` links back to
    MK's own catalogue (`Product` above) once a confident match is found;
    it's nullable and starts NULL, because most competitor listings won't
    match on the first pass (BBFYB doesn't expose GTIN, so matching is
    name/brand-based - see `_match_products()`). A NULL product_id is a
    real, honest "not linked yet" state, not an error - the public API
    only ever surfaces rows where this is set, so an unmatched row simply
    doesn't show up as a comparison for any MK product.
    """

    __tablename__ = "competitor_prices"

    id = Column(Integer, primary_key=True)
    competitor_store_id = Column(Integer, ForeignKey("competitor_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)

    source = Column(String, nullable=False)  # "bestbangforyourbud" - the only live price source today

    # Raw scraped identity, kept even after a match is made - the match is
    # re-derived each run (see _match_products), and these are what a human
    # would check when auditing a wrong/missing match. product_name_raw and
    # brand_raw are part of the composite uniqueness enforced by
    # app/migrations.py's ux_competitor_price_store_product_brand (see this
    # class's __table_args__ comment below for why it's not a plain
    # UniqueConstraint), so both need a bound for the same reason
    # CompetitorStore.external_id does - size_raw isn't part of that and
    # stays unbounded.
    product_name_raw = Column(String(500), nullable=False)
    brand_raw = Column(String(255))
    size_raw = Column(String)

    price = Column(Numeric(10, 2), nullable=False)
    sale_price = Column(Numeric(10, 2))

    scraped_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset())

    store = relationship("CompetitorStore")
    product = relationship("Product")

    # NOT expressed as a UniqueConstraint here (deliberately, mssql-
    # specific) - brand_raw is nullable, same NULL-in-a-composite-key risk
    # as Cart.guest_token/store_id+user_id above (mssql treats a full
    # (store, name, NULL) tuple as an ordinary value needing its own
    # uniqueness, unlike Postgres). No NULL brand_raw rows exist in
    # production today (db.py's upsert helpers already coalesce None to ""
    # via _normalize_null_brand before every write), but
    # sources/competitor_common.py's _upsert_prices() writes brand_raw
    # as-is without that same normalization, so a future NULL is possible
    # via that path - filtered the same way as the other nullable
    # composite keys in this file rather than risk it. See
    # app/migrations.py's ux_competitor_price_store_product_brand.


class ProductPriceChange(Base):
    """
    One row per real retail_price_cad edit, logged from
    routers/admin_items.py's update_product - the only place that column is
    ever mutated. This is what makes the "Price Changes" nav item honest:
    without a history of what a price used to be, there's no way to tell a
    genuine drop from an unpriced product just getting its first price.
    """

    __tablename__ = "product_price_changes"

    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    old_price = Column(Numeric(10, 2))
    new_price = Column(Numeric(10, 2))
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), index=True)

    product = relationship("Product")


class ProductBadge(Base):
    """
    A manageable merchandising badge *type* (e.g. "New", "Featured", "Staff
    Pick", "Clearance") - staff create/edit these from the admin "Product
    badges" tab (routers/admin_badges.py); which products carry one is a
    separate many-to-many row in ProductBadgeAssignment below. Deliberately
    its own table (not Product.attributes, which is scraper-owned JSONB
    fully rebuilt on every OCS catalogue import - see ocs_catalogue.py's
    _upsert_products_chunk - so anything staff set there would be wiped on
    the next scrape). `is_active` is a soft-delete: deactivating a badge
    type hides it storefront-side without touching existing assignment
    rows, keeping audit/assignment history meaningful.
    """

    __tablename__ = "product_badges"

    id = Column(Integer, primary_key=True)
    key = Column(String(100), nullable=False, unique=True, index=True)
    label = Column(String, nullable=False)
    bg_color = Column(String, nullable=False, default="#E3F6F4")
    text_color = Column(String, nullable=False, default="#0F9B8E")
    sort_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())


class ProductBadgeAssignment(Base):
    """One product carrying one ProductBadge - the many-to-many join row."""

    __tablename__ = "product_badge_assignments"

    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    badge_id = Column(Integer, ForeignKey("product_badges.id", ondelete="CASCADE"), nullable=False, index=True)
    assigned_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    assigned_by = Column(String)  # staff name, matches audit.py's log_audit(actor=staff.name, ...)

    product = relationship("Product")
    badge = relationship("ProductBadge")

    __table_args__ = (UniqueConstraint("product_id", "badge_id", name="uq_product_badge_assignment"),)


class ValueAlias(Base):
    """
    Persisted reference-data mapping for one denormalized Product string
    field ("brand" | "category" | "sub_category") -> the canonical label it
    should display/group as. Exists because those columns are raw OCS
    spreadsheet strings with no lookup table behind them (see
    ocs_catalogue.py's CORE_COLUMNS) - real data has splits that are pure
    casing/whitespace noise (e.g. "Jays"/"JAYS", "Hotbox"/"HOTBOX"/"HotBox"
    - 45 real brands affected, verified), which used to only be patched by
    recomputing a live grouping on every single facets request
    (see products.py's _canonicalize_facet_counts, kept as the fallback for
    any (field, raw_value) not yet seeded here - see _resolve_canonical_labels).

    One generic table rather than a brand_aliases/category_aliases pair per
    field - same "one economical table beats several near-identical ones"
    choice as Product.attributes (JSONB catch-all) elsewhere in this file.

    `source` distinguishes how a row got here: "auto" rows come from
    value_alias_seed.py's casing/whitespace-only grouping (the same heuristic
    _canonicalize_facet_counts always used, now persisted instead of
    recomputed); "manual" rows are staff corrections via
    POST /admin/dataquality/aliases - the only way a genuinely different
    spelling (not just casing) gets merged, e.g. "Jay's" -> "Jays". Seeding
    never overwrites an existing row of either source - see
    value_alias_seed.py's docstring for why that matters.

    Reads are always an exact (field, raw_value) lookup, never re-lowered or
    fuzzy-matched at query time - what counts as "the same value" is decided
    once, at write time, not re-derived per request. Same "never guess"
    discipline as CompetitorPrice.product_id's match-confidence handling.
    """

    __tablename__ = "value_aliases"

    id = Column(Integer, primary_key=True)
    # field and raw_value are part of the composite
    # uq_value_alias_field_raw_value UniqueConstraint below, so both need a
    # bound for the same reason CompetitorStore.external_id does.
    field = Column(String(50), nullable=False)  # "brand" | "category" | "sub_category"
    raw_value = Column(String(255), nullable=False)  # exact Product.<field> string, verbatim
    canonical_value = Column(String, nullable=False)
    source = Column(String, nullable=False, default="auto")  # "auto" | "manual"

    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
    updated_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset(), onupdate=func.sysdatetimeoffset())

    __table_args__ = (UniqueConstraint("field", "raw_value", name="uq_value_alias_field_raw_value"),)


class PostalGeocode(Base):
    """
    Cache of postal-code -> lat/long lookups from GET /geocode (see
    routers/geocode.py), keyed on the normalized postal code so repeat
    visits from the same area don't re-hit the external geocoder
    (OpenStreetMap Nominatim) on every page load. A row here came from a
    real Nominatim address-level match, so GET /geocode prefers it over
    CanadaPostalCode below when both exist for the same code - see that
    router's docstring on the lookup order.
    """

    __tablename__ = "postal_geocodes"

    postal_code = Column(String(20), primary_key=True)
    latitude = Column(Numeric(12, 8), nullable=False)
    longitude = Column(Numeric(12, 8), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())


class CanadaPostalCode(Base):
    """
    Full Canada postal-code -> city/province/lat/long reference table,
    bulk-imported once from a CSV dropped into sftp/ (see
    app/postal_import.py, triggered from app/main.py's on_startup - same
    "drop a file, it gets picked up" pattern as the OCS catalogue import in
    app/scraping.py). Unlike PostalGeocode above, this isn't a lazily-
    filled cache of individual lookups - it's the whole reference dataset
    at once, which is what makes GET /geocode work offline/instantly for
    any real Canadian postal code instead of depending on reaching
    Nominatim (see routers/geocode.py's lookup order).
    """

    __tablename__ = "canada_postal_codes"

    postal_code = Column(String(20), primary_key=True)  # normalized, no space, e.g. "L7R2K3"
    city = Column(String, nullable=False)
    province = Column(String, nullable=False)  # 2-letter abbreviation, e.g. "ON"
    latitude = Column(Numeric(12, 8), nullable=False)
    longitude = Column(Numeric(12, 8), nullable=False)


class CityGeocode(Base):
    """
    Cache of city-name -> lat/long lookups, same reasoning as
    PostalGeocode above but keyed on a free-text place name instead of a
    postal code - used by the admin "top ordered items near a city" report
    (GET /admin/reports/top-items, routers/admin.py) so repeat lookups of
    the same city don't re-hit OpenStreetMap Nominatim. Kept as a separate
    table from PostalGeocode rather than a shared one since the two key
    spaces (postal codes vs. free-text city names) aren't interchangeable
    and conflating them risks a city name colliding with an unrelated
    postal code string.
    """

    __tablename__ = "city_geocodes"

    city = Column(String(255), primary_key=True)
    latitude = Column(Numeric(12, 8), nullable=False)
    longitude = Column(Numeric(12, 8), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.sysdatetimeoffset())
