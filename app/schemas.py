from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


def _coerce_none_to_false(value: Any) -> Any:
    """
    Defensive backstop for is_delisted, used below by every schema that
    serializes it (VariantOption/ProductPublic/ItemAdminPublic).
    Product.is_delisted is nullable=False at the DB level now (see
    models.py's comment + migrations.py's backfill), but that's a
    constraint added after the fact - a future manual INSERT or migration
    step that bypasses the ORM default could still slip a NULL row past it
    temporarily. Coercing None -> False here means that row still
    serializes (as "not delisted", the column's own intended default)
    instead of a pydantic validation error turning into a 500 on whatever
    endpoint happened to return it first.
    """
    return False if value is None else value


class VariantOption(BaseModel):
    """
    One sibling package of the same product (same ocs_item_number, a
    different ocs_variant_number) - e.g. the 3.5g/7g/14g of one flower
    strain. Attached to ProductPublic.variant_options by
    products.py's _attach_variants, same transient-attribute pattern as
    store_stock_status/store_stock_updated_at below.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    size: Optional[str] = None
    net_weight: Optional[Decimal] = None
    retail_price_cad: Optional[Decimal] = None
    thc_min: Optional[Decimal] = None
    thc_max: Optional[Decimal] = None
    cbd_min: Optional[Decimal] = None
    cbd_max: Optional[Decimal] = None
    is_delisted: bool

    _validate_is_delisted = field_validator("is_delisted", mode="before")(_coerce_none_to_false)


class BadgePublic(BaseModel):
    """One merchandising badge type ("New", "Featured", ...) - see
    ProductBadge/routers/admin_badges.py. Attached to ProductPublic.badges
    (and ItemAdminPublic.badges) the same way VariantOption above is, via
    products.py's _attach_badges - only active badges ever appear here."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    key: str
    label: str
    bg_color: str
    text_color: str


class ProductPublic(BaseModel):
    """
    Public-facing product shape. Deliberately excludes any OCS wholesale
    cost - that lives in ProductInternalPricing and is never wired into
    this schema. `retail_price_cad` (MK's own price) is included and may
    be null until staff price the product.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    ocs_item_number: str
    gtin: Optional[str] = None

    category: Optional[str] = None
    sub_category: Optional[str] = None
    sub_sub_category: Optional[str] = None

    product_name: str
    brand: Optional[str] = None
    supplier_name: Optional[str] = None

    short_description: Optional[str] = None
    long_description: Optional[str] = None

    size: Optional[str] = None
    unit_of_measure: Optional[str] = None
    pack_size: Optional[Decimal] = None

    image_url: Optional[str] = None
    additional_images: Optional[str] = None

    plant_type: Optional[str] = None
    street_name: Optional[str] = None
    terpenes: Optional[str] = None

    thc_min: Optional[Decimal] = None
    thc_max: Optional[Decimal] = None
    cbd_min: Optional[Decimal] = None
    cbd_max: Optional[Decimal] = None
    net_weight: Optional[Decimal] = None

    craft: Optional[bool] = None
    ontario_grown: Optional[bool] = None
    store_brand: Optional[bool] = None

    catalogue_stock_status: Optional[str] = None
    is_delisted: bool

    _validate_is_delisted = field_validator("is_delisted", mode="before")(_coerce_none_to_false)

    retail_price_cad: Optional[Decimal] = None

    attributes: Optional[dict[str, Any]] = None

    updated_at: Optional[datetime] = None

    # Real per-store shelf stock (see StoreInventory) - only populated when
    # the request includes a `store` filter; null otherwise. Distinct from
    # `catalogue_stock_status` above, which is OCS's catalogue-level flag.
    store_stock_status: Optional[str] = None
    store_stock_updated_at: Optional[datetime] = None

    # Sibling packages of the same product (same ocs_item_number) - e.g.
    # 3.5g/7g/14g of one flower strain - only populated by endpoints that
    # call _attach_variants (list_products, get_product); null otherwise.
    # Excludes itself from the list (see _attach_variants).
    variant_options: Optional[list[VariantOption]] = None

    # Merchandising badges ("New", "Featured", ...) currently assigned to
    # this product - populated by products.py's _attach_badges, always run
    # (unlike variant_options, which is opt-in via include_variants).
    # Defaults to [] rather than None so callers never have to null-check.
    badges: list[BadgePublic] = Field(default_factory=list)


class ProductListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ProductPublic]


class StorePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    slug: str
    name: str
    address: Optional[str] = None
    hours: Optional[str] = None
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None


class StoreListResponse(BaseModel):
    items: list[StorePublic]


class UserPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    created_at: Optional[datetime] = None


class UserAuthPublic(UserPublic):
    """UserPublic + the bearer token, returned only by signup/signin - never
    by /auth/me, which shouldn't hand out a fresh token on every check."""

    access_token: str


class SignupRequest(BaseModel):
    name: str
    email: EmailStr
    password: str
    # Whatever code was in the signup link's ?ref= param, if any - looked
    # up in routers/auth.py's signup and, if it resolves to a real account,
    # recorded as User.referred_by_user_id. Silently ignored if it doesn't
    # match anything, same "never fail signup over a bad referral code"
    # rule as the rest of this flow.
    referral_code: Optional[str] = None


class SigninRequest(BaseModel):
    email: EmailStr
    password: str


class GoogleSigninRequest(BaseModel):
    # The raw ID token from Google Identity Services (web) or the
    # google_sign_in plugin (mobile, once wired up) - routers/auth.py's
    # POST /auth/google verifies its signature/audience/expiry server-side
    # before trusting anything in it. Never a plain email/profile payload
    # from the client, which would let anyone claim to be any email.
    id_token: str
    # Same as SignupRequest.referral_code above - only applied if this
    # call ends up creating a brand-new account, never on an
    # already-existing account that's just linking Google to it.
    referral_code: Optional[str] = None


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetVerifyRequest(BaseModel):
    email: EmailStr
    otp: str
    new_password: str


class ReferralPublic(BaseModel):
    code: str
    referred_count: int


class CartItemPublic(BaseModel):
    product: ProductPublic
    qty: int
    line_total: Optional[Decimal] = None


class CartPublic(BaseModel):
    id: int
    store: StorePublic
    items: list[CartItemPublic]
    subtotal: Decimal
    item_count: int


class AddCartItemRequest(BaseModel):
    store: str
    product_id: int
    qty: int = 1


class UpdateCartItemRequest(BaseModel):
    store: str
    qty: int


class TimelineStepPublic(BaseModel):
    label: str
    icon: str
    state_label: str
    bg: str
    fg: str


class OrderItemPublic(BaseModel):
    product_id: int
    product_name: str
    # Passed through alongside product_name (which _serialize_order already
    # touches item.product for) so a customer's own order history can be
    # grouped by category client-side (e.g. account dashboard "Purchase
    # Insights") without a separate per-product lookup.
    product_category: Optional[str] = None
    image_url: Optional[str] = None
    qty: int
    unit_price: Decimal
    line_total: Decimal


class RoutePublic(BaseModel):
    """GET /orders/{id}/route's response - a real routed ETA + polyline
    from the Google Directions API (see app/directions.py), recalculated
    periodically by the client rather than on every location tick."""

    eta_seconds: int
    polyline: str


class OrderPublic(BaseModel):
    id: int
    order_number: str
    store: StorePublic
    channel: Literal["online", "phone", "in_store"] = "online"
    fulfilment: Literal["delivery", "pickup"]
    fulfilment_slot: Optional[str] = None
    status: str
    status_label: str
    contact_name: str
    contact_email: str
    contact_phone: Optional[str] = None
    delivery_address: Optional[str] = None
    delivery_postal: Optional[str] = None
    delivery_unit_number: Optional[str] = None
    delivery_buzzer_code: Optional[str] = None
    subtotal: Decimal
    points_applied: int
    points_discount: Decimal
    tax: Decimal
    total: Decimal
    delivery_eta: Optional[str] = None
    delivery_driver: Optional[str] = None
    delivery_driver_photo_url: Optional[str] = None
    # Uber-style handoff confirmation - customer-facing only, never sent
    # on any driver-facing schema (see Order.delivery_pin's docstring).
    delivery_pin: Optional[str] = None
    # Live tracking - destination pin for the map (see Order.delivery_lat's
    # docstring). Null for pickup orders and when geocoding failed.
    delivery_lat: Optional[Decimal] = None
    delivery_lng: Optional[Decimal] = None
    placed_at: datetime
    items: list[OrderItemPublic]
    timeline: list[TimelineStepPublic]


class OrderListResponse(BaseModel):
    items: list[OrderPublic]


class CreateOrderRequest(BaseModel):
    store: str
    fulfilment: Literal["delivery", "pickup"]
    fulfilment_slot: Optional[str] = None
    contact_name: str
    contact_email: str
    contact_phone: Optional[str] = None
    # Only meaningful (and required by the frontend) when
    # fulfilment == "delivery" - see checkout.js's step1Disabled.
    delivery_address: Optional[str] = None
    delivery_postal: Optional[str] = None
    delivery_unit_number: Optional[str] = None
    delivery_buzzer_code: Optional[str] = None
    # Points to redeem as a checkout discount - must be an exact multiple of
    # REDEMPTION_CATALOG's block cost (see routers/rewards.py); 0 means no
    # redemption. Validated against the caller's actual balance server-side.
    redeem_points: int = 0


class ReorderRequest(BaseModel):
    store: str


class InstoreTokenResponse(BaseModel):
    """Response for POST /auth/instore-token - a short-lived, purpose-scoped
    token (see app/security.py's create_purpose_token), not the customer's
    real session token. Encoded directly into the QR code shown on
    pages/account/qr.js."""

    token: str
    expires_in_seconds: int


class TierPublic(BaseModel):
    name: str
    icon: str
    pct: int
    to_next: int
    next_name: str
    is_max_tier: bool


class RedemptionOptionPublic(BaseModel):
    id: str
    label: str
    cost: int
    affordable: bool


class ResolveInstoreTokenRequest(BaseModel):
    token: str


class ResolveInstoreTokenResponse(BaseModel):
    """What staff see after scanning a customer's QR (routers/instore.py's
    resolve_instore_token) - just enough to confirm it's the right person
    and show their standing, nothing sensitive beyond a masked email."""

    user_id: int
    display_name: str
    masked_email: str
    points_balance: int
    tier: TierPublic


class StaffOrderItemInput(BaseModel):
    product_id: int
    qty: int


class CreateStaffOrderRequest(BaseModel):
    """Shared by both POST /admin/instore/create-order (channel=in_store,
    requires `token` - the QR is scanned before checkout) and
    POST /admin/instore/create-phone-order (channel=phone, no token yet -
    the customer isn't present; linked later via LinkPhoneOrderRequest)."""

    store: str
    channel: Literal["phone", "in_store"]
    token: Optional[str] = None
    fulfilment: Literal["delivery", "pickup"]
    fulfilment_slot: Optional[str] = None
    contact_name: str
    contact_email: str
    contact_phone: Optional[str] = None
    items: list[StaffOrderItemInput]


class LinkPhoneOrderRequest(BaseModel):
    token: str
    store: str
    order_id: int


class LinkResultResponse(BaseModel):
    order_id: int
    order_number: str
    points_awarded: int
    new_points_balance: int


class UnlinkedPhoneOrderPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_number: str
    contact_name: str
    contact_phone: Optional[str] = None
    contact_email: str
    total: Decimal
    placed_at: datetime


class UnlinkedPhoneOrdersResponse(BaseModel):
    items: list[UnlinkedPhoneOrderPublic]


class RewardsHistoryEntryPublic(BaseModel):
    id: int
    points: int
    reason: str
    created_at: datetime


class RewardsPublic(BaseModel):
    points_balance: int
    points_value: Decimal  # matches the source's "$X value" - 100 points = $1
    tier: TierPublic
    benefits: list[str]
    catalog: list[RedemptionOptionPublic]
    history: list[RewardsHistoryEntryPublic]


class RedeemRequest(BaseModel):
    catalog_id: str


class WishlistItemPublic(BaseModel):
    product: ProductPublic
    created_at: datetime


class WishlistResponse(BaseModel):
    items: list[WishlistItemPublic]


class AddWishlistItemRequest(BaseModel):
    product_id: int


class WatchPublic(BaseModel):
    id: int
    product: ProductPublic
    threshold: Optional[Decimal] = None
    created_at: datetime


class WatchListResponse(BaseModel):
    items: list[WatchPublic]


class AddWatchRequest(BaseModel):
    product_id: int
    threshold: Optional[Decimal] = None


class NotificationPublic(BaseModel):
    id: int
    type: str
    title: str
    body: str
    created_at: datetime
    read_at: Optional[datetime] = None


class NotificationListResponse(BaseModel):
    items: list[NotificationPublic]
    unread_count: int


class AddressPublic(BaseModel):
    id: int
    label: str
    address: str
    postal_code: str
    unit_number: Optional[str] = None
    buzzer_code: Optional[str] = None
    is_default: bool
    created_at: datetime


class AddressListResponse(BaseModel):
    items: list[AddressPublic]


class AddAddressRequest(BaseModel):
    label: str
    address: str
    postal_code: str
    unit_number: Optional[str] = None
    buzzer_code: Optional[str] = None
    is_default: bool = False


class UpdateAddressRequest(BaseModel):
    label: Optional[str] = None
    address: Optional[str] = None
    postal_code: Optional[str] = None
    unit_number: Optional[str] = None
    buzzer_code: Optional[str] = None
    is_default: Optional[bool] = None


class JournalEntryPublic(BaseModel):
    id: int
    product: Optional[ProductPublic] = None
    strain_name: Optional[str] = None
    effects: Optional[str] = None
    rating: Optional[int] = None
    notes: Optional[str] = None
    created_at: datetime


class JournalListResponse(BaseModel):
    items: list[JournalEntryPublic]


class AddJournalEntryRequest(BaseModel):
    product_id: Optional[int] = None
    strain_name: Optional[str] = None
    effects: Optional[str] = None
    rating: Optional[int] = None
    notes: Optional[str] = None


class UpdateProfileRequest(BaseModel):
    name: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class StaffPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    title: Optional[str] = None
    role: str
    status: str
    store: Optional[StorePublic] = None


class StaffAuthPublic(StaffPublic):
    """StaffPublic + the bearer token, returned only by staff signin."""

    access_token: str


class StaffSigninRequest(BaseModel):
    email: EmailStr
    password: str


class InviteStaffRequest(BaseModel):
    name: str
    email: EmailStr
    # "admin" is the super-admin role added alongside the JWT auth overhaul -
    # unrestricted access to every admin tab (see require_staff_role() in
    # routers/staff_auth.py), not tied to any one store/tab like the others.
    role: Literal["manager", "analyst", "dispatcher", "admin"]
    store: str  # store slug


class UpdateStaffRoleRequest(BaseModel):
    role: Literal["manager", "analyst", "dispatcher", "admin"]


class AssignDeliveryRequest(BaseModel):
    staff_id: int


class FailDeliveryRequest(BaseModel):
    reason: Optional[str] = None


class MatchCompetitorPriceRequest(BaseModel):
    product_id: int


class StaffListResponse(BaseModel):
    items: list[StaffPublic]
    total: int = 0


class BrandPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    brand_name: str
    status: str
    created_at: Optional[datetime] = None


class BrandAuthPublic(BrandPublic):
    """BrandPublic + the bearer token, returned only by brand signin."""

    access_token: str


class BrandSigninRequest(BaseModel):
    email: EmailStr
    password: str


class InviteBrandRequest(BaseModel):
    name: str
    email: EmailStr
    brand_name: str  # must match Product.brand's exact stored string - see BrandUser's model docstring


class BrandListResponse(BaseModel):
    items: list[BrandPublic]


class DriverPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    phone: Optional[str] = None
    account_status: str
    verification_status: str
    is_online: bool
    store: Optional[StorePublic] = None
    vehicle_make_model: Optional[str] = None
    background_check_consent_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    profile_photo_url: Optional[str] = None


class DriverAuthPublic(DriverPublic):
    """DriverPublic + the bearer token, returned only by driver signup/signin."""

    access_token: str


class DriverSignupRequest(BaseModel):
    name: str
    email: EmailStr
    phone: Optional[str] = None
    password: str
    # Which store this driver works out of - a real gap found while
    # building Stage 3 (assignment eligibility is same-store): nothing
    # before this let a driver's store_id ever be set at all. Optional
    # since a driver could sign up before staff finish setting up a
    # second store, same "don't block signup over this" stance the
    # referral_code field on customer signup already takes.
    store: Optional[str] = None


class DriverSigninRequest(BaseModel):
    email: EmailStr
    password: str


class DriverDocumentPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    doc_type: Literal["license", "vehicle_registration", "insurance"]
    url: str
    created_at: Optional[datetime] = None


class UploadDriverDocumentResponse(BaseModel):
    url: str


class CreateDriverDocumentRequest(BaseModel):
    doc_type: Literal["license", "vehicle_registration", "insurance"]
    url: str


class UpdateDriverProfileRequest(BaseModel):
    """All optional - a driver can update just one field without resending
    everything. Mirrors account.py's UpdateProfileRequest shape (name-only
    there, three fields here) - deliberately excludes email/password,
    which would need their own separate, more careful flow."""

    name: Optional[str] = None
    phone: Optional[str] = None
    vehicle_make_model: Optional[str] = None


class DeliveryHistoryRow(BaseModel):
    order_number: str
    store_name: str
    delivery_address: Optional[str] = None
    delivered_at: Optional[datetime] = None
    id_verified: bool = False
    # Null when the distance couldn't be computed (bad postal, store
    # missing coordinates) - not fabricated to a number.
    payout_amount: Optional[Decimal] = None


class DriverVerificationQueueRow(DriverPublic):
    """DriverPublic + their uploaded documents - the shape the admin
    verification queue (app/routers/admin_driver_verification.py) needs
    to show everything staff must review in one place."""

    documents: list[DriverDocumentPublic] = Field(default_factory=list)


class ApproveRejectDriverRequest(BaseModel):
    notes: Optional[str] = None


class SetOnlineRequest(BaseModel):
    is_online: bool


class OfferToDriverRequest(BaseModel):
    driver_id: int


class DriverPayoutRatePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rate_per_km: Decimal
    updated_at: Optional[datetime] = None


class UpdateDriverPayoutRateRequest(BaseModel):
    rate_per_km: Decimal = Field(gt=0)


class DeliveryAssignmentOrderSummary(BaseModel):
    order_number: str
    store_name: str
    delivery_address: Optional[str] = None
    delivery_postal: Optional[str] = None
    fulfilment_slot: Optional[str] = None
    # Driver-side live map (destination/origin pins) - null whenever the
    # customer's order itself has no delivery_lat/lng (bad postal, or a
    # delivery placed before this shipped) or the store has never been
    # geocoded - never a guessed coordinate.
    delivery_lat: Optional[Decimal] = None
    delivery_lng: Optional[Decimal] = None
    store_lat: Optional[Decimal] = None
    store_lng: Optional[Decimal] = None


class DeliveryAssignmentPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: str  # offered | accepted | declined | expired
    offered_at: Optional[datetime] = None
    expires_at: datetime
    # Null when the distance couldn't be computed (bad postal, store
    # missing coordinates) - never fabricated.
    payout_amount: Optional[Decimal] = None
    order: DeliveryAssignmentOrderSummary


class ActiveDeliveryPublic(BaseModel):
    """Driver App Stage 5 - GET /driver/deliveries/active's response shape.
    Built manually in the router (not a direct model_validate target),
    since it composes an accepted DeliveryAssignment with its Order's
    current progress status."""

    assignment_id: int
    order_status: str  # preparing | out_for_delivery | delivered
    payout_amount: Optional[Decimal] = None
    order: DeliveryAssignmentOrderSummary


class SubmitProofOfDeliveryRequest(BaseModel):
    photo_url: str
    id_verified: bool = False
    # Uber-style handoff confirmation - what the driver typed in after
    # asking the customer. Validated against Order.delivery_pin in
    # routers/driver_delivery.py's submit_proof_of_delivery.
    delivery_pin: str


class ProofOfDeliveryPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    photo_url: str
    id_verified: bool
    captured_at: Optional[datetime] = None


# The only fields a brand user may propose an edit for - matches KS's
# confirmed scope exactly (pictures/description/THC/CBD/terpenes), not the
# full set admin/items.py's UpdateProductRequest allows (price, category
# stay staff-only).
BRAND_EDITABLE_FIELDS = (
    "image_url",
    "additional_images",
    "short_description",
    "long_description",
    "terpenes",
    "thc_min",
    "thc_max",
    "cbd_min",
    "cbd_max",
)


def _validate_cannabinoid_pct(value: Optional[Decimal]) -> Optional[Decimal]:
    """
    THC/CBD are percentages by weight - 0-100 is the one bound that's
    *definitionally* true (can't have more than 100% of something by
    weight), not a tuned domain guess, so it can't reject a legitimate
    value no matter how potent a real product gets. Added after a brand
    account submitted thc_max=9999, cbd_min=888, cbd_max=9991 on a real
    live product with nothing stopping it - there was no validation on
    this endpoint at all before this.

    Also truncated (not rounded) to 2 decimal places - matches
    mk-frontend/lib/productDisplay.js's truncatePotency exactly, which
    already truncates every THC/CBD value shown to a customer for the same
    reason stated there: a batch that tested at 31.849% is legally read as
    31.84%, never rounded up to 31.85%. Applying the same truncation at
    submit time (instead of rejecting anything past 2 decimals) means a
    brand manager never has to retype a value - only the display's own
    established precision convention is being enforced earlier.
    """
    if value is None:
        return value
    if not (Decimal("0") <= value <= Decimal("100")):
        raise ValueError("must be between 0 and 100")
    return value.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


class SubmitBrandEditRequest(BaseModel):
    image_url: Optional[str] = None
    additional_images: Optional[str] = None
    short_description: Optional[str] = None
    long_description: Optional[str] = None
    terpenes: Optional[str] = None
    thc_min: Optional[Decimal] = None
    thc_max: Optional[Decimal] = None
    cbd_min: Optional[Decimal] = None
    cbd_max: Optional[Decimal] = None

    _validate_thc_min = field_validator("thc_min")(_validate_cannabinoid_pct)
    _validate_thc_max = field_validator("thc_max")(_validate_cannabinoid_pct)
    _validate_cbd_min = field_validator("cbd_min")(_validate_cannabinoid_pct)
    _validate_cbd_max = field_validator("cbd_max")(_validate_cannabinoid_pct)


class BrandProductEditPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    field: str
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    status: str
    created_at: datetime
    reviewed_at: Optional[datetime] = None


class BrandProductEditQueueRow(BrandProductEditPublic):
    """BrandProductEditPublic + the display context the marketing review
    queue needs that isn't on the edit row itself."""

    product_name: str
    brand_name: str


class UploadBrandImageResponse(BaseModel):
    url: str


class BrandNotificationPublic(BaseModel):
    id: int
    type: str
    title: str
    body: str
    created_at: datetime
    read_at: Optional[datetime] = None


class BrandNotificationListResponse(BaseModel):
    items: list[BrandNotificationPublic]
    unread_count: int


class PushSubscriptionKeys(BaseModel):
    """Matches PushSubscription.toJSON().keys exactly (see
    BrandPushSubscription's model docstring) - the frontend passes this
    object through unchanged from the browser's own Push API."""

    p256dh: str
    auth: str


class SubscribeBrandPushRequest(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys


class UnsubscribeBrandPushRequest(BaseModel):
    endpoint: str


class RegisterDriverPushTokenRequest(BaseModel):
    token: str


class VapidPublicKeyResponse(BaseModel):
    public_key: str


class AuditLogEntryPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor: str
    action: str
    target: str
    created_at: datetime


class AuditLogResponse(BaseModel):
    items: list[AuditLogEntryPublic]
    total: int = 0


class LoginEventPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_type: str
    email: str
    success: bool
    failure_reason: Optional[str] = None
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    created_at: datetime


class LoginEventResponse(BaseModel):
    items: list[LoginEventPublic]
    total: int = 0


# ── Customer (User) admin management ────────────────────────────────────
# Previously there was no admin visibility into customer accounts at all -
# only staff (see StaffPublic above). These back GET/PATCH /admin/users/*.


class UserAdminPublic(BaseModel):
    id: int
    name: str
    email: str
    status: str
    created_at: Optional[datetime] = None
    order_count: int
    points_balance: int
    wishlist_count: int
    # True once this account has ever linked Google Sign-In (User.google_sub
    # set - see routers/auth.py's POST /auth/google), regardless of whether
    # it also still has a password. Doesn't distinguish "Google-only" from
    # "password + Google linked" - staff just need to know Google is an
    # available sign-in path for this customer, not which one they used
    # most recently.
    signed_in_with_google: bool


class UserAdminListResponse(BaseModel):
    items: list[UserAdminPublic]
    total: int = 0


class OrderSummaryPublic(BaseModel):
    id: int
    order_number: str
    status: str
    total: Decimal
    placed_at: datetime


class UserAdminDetail(UserAdminPublic):
    recent_orders: list[OrderSummaryPublic]


class UpdateUserStatusRequest(BaseModel):
    status: Literal["active", "disabled"]


# ── Catalog ("Items") admin management ──────────────────────────────────
# Previously there was no write path for retail_price_cad/description/
# category/delist anywhere in the backend, despite the frontend seeming to
# imply one (see seed_defaults.py's "Set price" comment). Backs the new
# admin/items.js catalog browser and the pricing card on product360/[id].js.


class ItemAdminPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    product_name: str
    brand: Optional[str] = None
    category: Optional[str] = None
    sub_category: Optional[str] = None
    retail_price_cad: Optional[Decimal] = None
    is_delisted: bool
    has_image: bool
    badges: list[BadgePublic] = Field(default_factory=list)

    _validate_is_delisted = field_validator("is_delisted", mode="before")(_coerce_none_to_false)


class ItemAdminListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ItemAdminPublic]


class BrandProductPublic(BaseModel):
    """A brand's own view of one of their products - the editable fields
    (BRAND_EDITABLE_FIELDS above) plus enough identity to find it, not the
    full ProductPublic shape (no wholesale/competitor pricing, no other
    brands' data reachable from here at all - see brand_products.py's
    Product.brand == brand.brand_name filter)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_name: str
    category: Optional[str] = None
    sub_category: Optional[str] = None
    size: Optional[str] = None
    image_url: Optional[str] = None
    additional_images: Optional[str] = None
    short_description: Optional[str] = None
    long_description: Optional[str] = None
    terpenes: Optional[str] = None
    thc_min: Optional[Decimal] = None
    thc_max: Optional[Decimal] = None
    cbd_min: Optional[Decimal] = None
    cbd_max: Optional[Decimal] = None
    has_pending_edit: bool = False


class BrandProductListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[BrandProductPublic]


class BrandDashboardStat(BaseModel):
    """A single KPI's current-period value alongside the same metric for
    the immediately-preceding, same-length window - lets the frontend's
    existing TrendDelta component render the "vs. previous period" arrow
    without the backend having to pre-format a percentage string."""

    current: Decimal
    previous: Decimal


class BrandCategoryPerformance(BaseModel):
    category: str
    revenue: Decimal
    pct_of_total: Decimal


class BrandTopProduct(BaseModel):
    product_id: int
    product_name: str
    sku: Optional[str] = None
    image_url: Optional[str] = None
    qty: int
    previous_qty: int


class BrandRevenuePoint(BaseModel):
    week_start: str
    label: str
    brand_revenue: Decimal
    market_revenue: Decimal


class BrandIncompleteProduct(BaseModel):
    product_id: int
    product_name: str
    missing_fields: list[str]


class BrandDashboardResponse(BaseModel):
    range: str
    total_sales: BrandDashboardStat
    units_sold: BrandDashboardStat
    market_share_pct: BrandDashboardStat
    active_skus: BrandDashboardStat
    category_performance: list[BrandCategoryPerformance]
    top_products: list[BrandTopProduct]
    slowest_products: list[BrandTopProduct]
    sales_trend: list[BrandRevenuePoint]
    incomplete_products: list[BrandIncompleteProduct]


class BrandStoreStock(BaseModel):
    store_name: str
    stock_status: str


class BrandInventoryProduct(BaseModel):
    product_id: int
    product_name: str
    image_url: Optional[str] = None
    size: Optional[str] = None
    plant_type: Optional[str] = None
    thc_min: Optional[Decimal] = None
    thc_max: Optional[Decimal] = None
    cbd_min: Optional[Decimal] = None
    cbd_max: Optional[Decimal] = None
    stock_by_store: list[BrandStoreStock]


class BrandInventoryResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[BrandInventoryProduct]


class BrandMarketProduct(BaseModel):
    product_id: int
    product_name: str
    image_url: Optional[str] = None
    our_price: Optional[Decimal] = None
    competitor_low: Optional[Decimal] = None
    competitor_median: Optional[Decimal] = None
    competitor_high: Optional[Decimal] = None
    offer_count: int
    price_delta_pct: Optional[Decimal] = None


class BrandMarketInsightsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    matched_products: int
    unmatched_products: int
    avg_price_delta_pct: Optional[Decimal] = None
    items: list[BrandMarketProduct]


class UpdateProductRequest(BaseModel):
    """All fields optional - only what's provided gets updated (see
    admin_items.py's update_product using model_dump(exclude_unset=True))."""

    retail_price_cad: Optional[Decimal] = None
    short_description: Optional[str] = None
    long_description: Optional[str] = None
    category: Optional[str] = None
    sub_category: Optional[str] = None


# ── Product badges (merchandising tags) admin management ────────────────
# Backs the new admin/badges.js control panel (manage badge types) and
# admin/items.js's per-product badge assignment - see routers/admin_badges.py
# and models.py's ProductBadge/ProductBadgeAssignment.


class CreateBadgeRequest(BaseModel):
    key: str
    label: str
    bg_color: Optional[str] = None
    text_color: Optional[str] = None
    sort_order: Optional[int] = None


class UpdateBadgeRequest(BaseModel):
    """All fields optional - only what's provided gets updated, same
    exclude_unset=True pattern as UpdateProductRequest above."""

    label: Optional[str] = None
    bg_color: Optional[str] = None
    text_color: Optional[str] = None
    sort_order: Optional[int] = None
    is_active: Optional[bool] = None


class AssignBadgeRequest(BaseModel):
    badge_id: int


class BadgeListResponse(BaseModel):
    items: list[BadgePublic]


# ── Scraping controls ────────────────────────────────────────────────────
# Backs the new admin/scraping.js tab - job history/trigger/upload. See
# app/scraping.py's module docstring for how a job is actually run.


class ScrapeJobPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_type: str
    status: str
    triggered_by: str
    source_file: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    summary: Optional[dict[str, Any]] = None
    created_at: datetime


class ScrapeJobListResponse(BaseModel):
    items: list[ScrapeJobPublic]


class TriggerScrapeJobRequest(BaseModel):
    job_type: Literal["ocs_import", "competitor_pricing", "direct_site_pricing"]


class ScrapeSchedulePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_type: str
    enabled: bool
    interval_hours: Optional[Decimal] = None
    updated_by: Optional[str] = None
    updated_at: Optional[datetime] = None


class ScrapeScheduleListResponse(BaseModel):
    items: list[ScrapeSchedulePublic]


class UpdateScrapeScheduleRequest(BaseModel):
    enabled: bool
    # Required when enabling, ignored (stored as NULL) while disabled - see
    # admin_scraping.py's update_schedule.
    interval_hours: Optional[Decimal] = Field(default=None, gt=0, le=24 * 30)


class CompetitorStorePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    address: Optional[str] = None
    city: Optional[str] = None
    website: Optional[str] = None
    source: str
    # Real for AGCO-sourced rows (scraper-service geocodes them from the
    # regulator's own registry); null for bestbangforyourbud.com rows,
    # which don't expose coordinates - see CompetitorStore's docstring.
    # The map (components/CompetitorMap.js) plots only rows with both set,
    # and always lists every row (including these) in its accessible table.
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None


class CompetitorPricePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    store: CompetitorStorePublic
    price: Decimal
    sale_price: Optional[Decimal] = None
    scraped_at: datetime
    # Real haversine distance (km) from the `lat`/`lng` passed to
    # GET /products/{id}/market, rounded to 1 decimal - only set when the
    # caller supplied coordinates and this store has real lat/long on file
    # (see CompetitorStore.latitude/longitude). Never estimated.
    distance_km: Optional[float] = None


class MarketDeskSummary(BaseModel):
    matched_products: int
    unmatched_listings: int
    # None when no matched row has both a competitor price and an MK
    # retail_price_cad to compare against - an honest "not enough data",
    # never a fabricated 0.
    avg_price_delta_pct: Optional[float] = None


class MarketDeskResponse(BaseModel):
    mk_stores: list[StorePublic]
    competitor_stores: list[CompetitorStorePublic]
    summary: MarketDeskSummary


class ProductMarketPublic(BaseModel):
    """
    Real competitor prices for one MK product, scraped by
    scraper-service/sources/competitor_pricing.py and linked here by
    product_id (see CompetitorPrice.product_id) - never estimated/fabricated.
    `offers` is empty when nothing has matched yet, which is the honest
    common case (see CompetitorPrice's own docstring) - the frontend should
    render that as "no comparison available," not hide the section entirely
    in a way that reads as a bug.
    """

    product_id: int
    low: Optional[Decimal] = None
    median: Optional[Decimal] = None
    high: Optional[Decimal] = None
    offers: list[CompetitorPricePublic]


class MarketSavingsSummaryPublic(BaseModel):
    """
    Sitewide "how do our prices compare to nearby competitors" aggregate -
    see routers/products.py's get_market_savings_summary for exactly how
    this is computed (real per-product median comparisons only, never a
    fabricated/estimated figure). `avg_savings_pct` is null when
    compared_count is 0 - an honest "nothing to compare yet" rather than
    a fake 0%.
    """

    compared_count: int
    cheaper_count: int
    avg_savings_pct: Optional[float] = None


class GeocodeResponse(BaseModel):
    """
    Response for GET /geocode - real coordinates from PostalGeocode's cache
    of a prior Nominatim lookup, the bulk-imported CanadaPostalCode
    reference table, or a fresh Nominatim call, never a fabricated/
    estimated location. See routers/geocode.py's module docstring for the
    lookup order. city/province come from CanadaPostalCode when the postal
    code is in it (all of Canada, as of the current import) - None for a
    code that predates/falls outside that table.
    """

    postal_code: str
    latitude: Decimal
    longitude: Decimal
    city: Optional[str] = None
    province: Optional[str] = None


class AddressSuggestion(BaseModel):
    """One free-text address search result (GET /geocode/search) - see
    app/geocoding.py's nominatim_search_addresses."""

    address: str
    postal_code: Optional[str] = None
    latitude: Decimal
    longitude: Decimal


class AddressSearchResponse(BaseModel):
    items: list[AddressSuggestion]


class FacetCount(BaseModel):
    value: str
    count: int


class SubCategoryFacetCount(BaseModel):
    """One (category, sub_category) pair + count - e.g. ("Flower",
    "Pre-Rolls", 1283). Grouped by category so the filter sidebar can nest
    each category's sub-categories under it (see ProductFilters.js) rather
    than showing one flat list of sub-category names that says nothing
    about which top-level category they belong to."""

    category: str
    value: str
    count: int


class FacetBounds(BaseModel):
    min: Optional[float] = None
    max: Optional[float] = None


class ProductFacetsResponse(BaseModel):
    """
    Distinct filter values + counts for the Shop/Search sidebar (see
    GET /products/facets, components/ProductFilters.js). Mostly computed
    unscoped by other active filters (e.g. brand counts don't re-narrow
    when a category is also selected) - a deliberate simplification over a
    full per-combination facet-count system, which would be a much bigger
    feature for this catalogue's needs. `sizes` and `plant_types` are the
    exceptions - both are scoped by every other active filter (see
    product_facets()'s docstring), since the mobile Shop screen's funnel
    needs to hide a plant-type/size option with zero matching products for
    the category/sub-category already picked, not just list every value
    that exists anywhere in the catalogue.
    """

    brands: list[FacetCount]
    sizes: list[FacetCount]
    plant_types: list[FacetCount]
    sub_categories: list[SubCategoryFacetCount]
    thc_bounds: FacetBounds
    cbd_bounds: FacetBounds


class TopOrderedItemRow(BaseModel):
    rank: int
    product_id: int
    product_name: str
    brand: Optional[str] = None
    category: Optional[str] = None
    size: Optional[str] = None
    total_qty: int
    order_count: int
    revenue: Decimal


class TopOrderedItemsResponse(BaseModel):
    scope: str
    range: str
    resolved_stores: list[str]  # store names actually included in this result - empty for an honest "no stores matched"
    rows: list[TopOrderedItemRow]


class ValueAliasPublic(BaseModel):
    """See models.ValueAlias - one persisted (field, raw_value) -> canonical_value mapping."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    field: str
    raw_value: str
    canonical_value: str
    source: str
    updated_at: datetime


class UpsertValueAliasRequest(BaseModel):
    field: str
    raw_value: str
    canonical_value: str


# ── Claims (routers/claims.py, routers/admin_claims.py) ───────────────────


class ClaimEligibleItemPublic(BaseModel):
    """One of the customer's own order items currently eligible to file a
    claim against - Vapes category, purchased within the last 48 hours,
    no active claim already filed on it (see claims.py's eligible_items)."""

    order_item_id: int
    order_id: int
    order_number: str
    placed_at: datetime
    product_id: int
    product_name: str
    brand: Optional[str] = None
    image_url: Optional[str] = None
    sku: Optional[str] = None
    gtin: Optional[str] = None
    size: Optional[str] = None
    qty: int


class ClaimEligibleItemsResponse(BaseModel):
    items: list[ClaimEligibleItemPublic]


class ClaimPhotoPublic(BaseModel):
    id: int
    photo_type: str
    url: str


class UploadClaimPhotoResponse(BaseModel):
    url: str


class ClaimPhotoInput(BaseModel):
    photo_type: str
    url: str


class CreateClaimRequest(BaseModel):
    order_item_id: int
    reason_code: str
    units: int = 1
    lot_number: str
    additional_comments: Optional[str] = None
    photos: list[ClaimPhotoInput]


class ClaimPublic(BaseModel):
    id: int
    claim_number: str
    status: str
    product_name: str
    brand: Optional[str] = None
    category: str
    sku: Optional[str] = None
    gtin: Optional[str] = None
    size: Optional[str] = None
    reason_code: str
    units: int
    lot_number: str
    additional_comments: Optional[str] = None
    order_id: int
    order_number: str
    store_name: str
    store_address: Optional[str] = None
    resolution_notes: Optional[str] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime
    photos: list[ClaimPhotoPublic]


class ClaimListItemPublic(BaseModel):
    """Lighter shape for the "My claims" list - no photos, matches the
    equivalent *ListResponse items elsewhere in this file."""

    id: int
    claim_number: str
    status: str
    product_name: str
    reason_code: str
    created_at: datetime


class ClaimListResponse(BaseModel):
    items: list[ClaimListItemPublic]


class AdminClaimPublic(ClaimPublic):
    """Same as ClaimPublic plus the customer contact info staff need -
    matches how admin.py's _delivery_order_out exposes contact fields a
    customer-facing OrderPublic doesn't need to see about itself."""

    customer_name: str
    customer_email: str


class AdminClaimListResponse(BaseModel):
    items: list[AdminClaimPublic]


class ResolveClaimRequest(BaseModel):
    resolution_notes: Optional[str] = None


class ProductReviewPublic(BaseModel):
    """One review in a product's review list - `reviewer_name` is always
    "First L." (see products.py's _display_name), never the account's
    full name. `is_mine` lets the frontend render the caller's own
    pending review with no visual difference from an approved one - see
    the Community section plan's "feels instant" rule."""

    id: int
    rating: int
    title: Optional[str] = None
    body: str
    reviewer_name: str
    created_at: datetime
    is_mine: bool = False


class ProductReviewsResponse(BaseModel):
    average_rating: Optional[float] = None
    review_count: int
    can_review: bool
    reviews: list[ProductReviewPublic]


class CreateProductReviewRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    title: Optional[str] = None
    body: str


class AdminProductReviewPublic(BaseModel):
    id: int
    status: str
    rating: int
    title: Optional[str] = None
    body: str
    product_id: int
    product_name: str
    customer_name: str
    order_id: int
    order_number: str
    created_at: datetime


class AdminProductReviewListResponse(BaseModel):
    items: list[AdminProductReviewPublic]


class CommunityPostPublic(BaseModel):
    id: int
    body: str
    image_urls: list[str] = []
    author_name: str
    like_count: int
    liked_by_me: bool = False
    comment_count: int
    created_at: datetime


class CommunityPostListResponse(BaseModel):
    total: int
    items: list[CommunityPostPublic]


class CreateCommunityPostRequest(BaseModel):
    body: str
    image_urls: list[str] = []


class UploadCommunityImageResponse(BaseModel):
    url: str


class CommunityPostCommentPublic(BaseModel):
    id: int
    body: str
    commenter_name: str
    created_at: datetime


class CommunityPostCommentsResponse(BaseModel):
    items: list[CommunityPostCommentPublic]


class CreateCommunityPostCommentRequest(BaseModel):
    body: str


class AdminCommunityPostCommentPublic(BaseModel):
    id: int
    body: str
    commenter_name: str
    post_id: int
    post_body: str
    created_at: datetime


class AdminCommunityPostCommentListResponse(BaseModel):
    items: list[AdminCommunityPostCommentPublic]
