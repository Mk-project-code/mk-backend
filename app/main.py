import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.migrations import run_startup_migrations
from app.postal_import import import_postal_codes_if_needed
from app.routers import (
    account,
    addresses,
    admin,
    admin_analytics,
    admin_badges,
    admin_claims,
    admin_community,
    admin_driver_verification,
    admin_items,
    admin_market,
    admin_brand,
    admin_reviews,
    admin_scraping,
    admin_users,
    auth,
    brand_auth,
    brand_dashboard,
    brand_inventory,
    brand_market,
    brand_notifications,
    brand_products,
    brand_push,
    cart,
    claims,
    community,
    driver_assignments,
    driver_auth,
    driver_delivery,
    driver_documents,
    geocode,
    instore,
    journal,
    notifications,
    orders,
    products,
    referrals,
    rewards,
    staff_auth,
    stores,
    watches,
    wishlist,
)
from app.assignment_scheduler import run_assignment_scheduler
from app.scrape_scheduler import run_scrape_scheduler
from app.seed_defaults import seed_badges, seed_customers, seed_staff, seed_stores
from app.value_alias_seed import seed_value_aliases

app = FastAPI(title="MontKailash API", version="1.0.0")

# Holds the running scheduler task so it isn't garbage-collected once
# on_startup() returns - asyncio only keeps a weak reference otherwise.
_background_tasks: set = set()

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(products.router)
app.include_router(geocode.router)
app.include_router(stores.router)
app.include_router(auth.router)
app.include_router(cart.router)
app.include_router(orders.router)
app.include_router(instore.router)
app.include_router(rewards.router)
app.include_router(referrals.router)
app.include_router(wishlist.router)
app.include_router(watches.router)
app.include_router(notifications.router)
app.include_router(addresses.router)
app.include_router(journal.router)
app.include_router(account.router)
app.include_router(claims.router)
app.include_router(community.router)
app.include_router(staff_auth.router)
app.include_router(admin.router)
app.include_router(admin_users.router)
app.include_router(admin_claims.router)
app.include_router(admin_reviews.router)
app.include_router(admin_community.router)
app.include_router(admin_items.router)
app.include_router(admin_badges.router)
app.include_router(admin_driver_verification.router)
app.include_router(admin_scraping.router)
app.include_router(admin_market.router)
app.include_router(admin_analytics.router)
app.include_router(brand_auth.router)
app.include_router(brand_dashboard.router)
app.include_router(brand_inventory.router)
app.include_router(brand_market.router)
app.include_router(brand_products.router)
app.include_router(brand_notifications.router)
app.include_router(driver_auth.router)
app.include_router(driver_assignments.router)
app.include_router(driver_delivery.router)
app.include_router(driver_documents.router)
app.include_router(brand_push.router)
app.include_router(admin_brand.router)


@app.on_event("startup")
async def on_startup():
    Base.metadata.create_all(bind=engine)
    # Must run after create_all: on a brand-new DB, `users`/`stores` don't
    # exist yet until the line above creates them (already with the new
    # columns, straight from models.py) - see migrations.py's docstring.
    run_startup_migrations(engine)
    db = SessionLocal()
    try:
        seed_stores(db)
        seed_staff(db)
        seed_customers(db)
        seed_badges(db)
    finally:
        db.close()

    # One-time reference-data import (see app/postal_import.py) - a no-op
    # after the first successful run, so this stays cheap on every later
    # startup. Own session/try-finally, same pattern as the seeds above.
    db = SessionLocal()
    try:
        import_postal_codes_if_needed(db)
    finally:
        db.close()

    # Brand/category/sub_category alias seeding (see app/value_alias_seed.py)
    # - unlike the postal import above, this is NOT a one-time no-op: it
    # re-runs every startup on purpose, to pick up any new casing variant a
    # later OCS catalogue re-import introduces, while never touching a
    # value that's already been seeded or staff-corrected.
    db = SessionLocal()
    try:
        seed_value_aliases(db)
    finally:
        db.close()

    # Auto-run scraper-service jobs on a staff-configured interval (see
    # app/scrape_scheduler.py) - fire-and-forget for the process lifetime,
    # alongside (not instead of) the manual "Run job now" / upload paths.
    task = asyncio.create_task(run_scrape_scheduler())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    # Expires unanswered driver job offers and auto-reassigns them (see
    # app/assignment_scheduler.py) - Driver App Stage 3, same fire-and-
    # forget pattern as the scraper scheduler above.
    assignment_task = asyncio.create_task(run_assignment_scheduler())
    _background_tasks.add(assignment_task)
    assignment_task.add_done_callback(_background_tasks.discard)


@app.get("/health")
def health():
    return {"status": "ok"}
