"""
Staff-side moderation queue for customer product reviews (see
app/models.py's ProductReview docstring, app/routers/products.py for the
customer-facing half). No store scoping - products/reviews are sitewide
in this codebase, same reasoning as admin_community.py.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import Order, OrderItem, Product, ProductReview, StaffUser, User
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import AdminProductReviewListResponse, AdminProductReviewPublic
from app.security import utcnow

router = APIRouter(prefix="/admin", tags=["admin-reviews"])


def _to_admin_review_public(review: ProductReview, product: Product, customer: User, order: Order) -> AdminProductReviewPublic:
    return AdminProductReviewPublic(
        id=review.id,
        status=review.status,
        rating=review.rating,
        title=review.title,
        body=review.body,
        product_id=product.id,
        product_name=product.product_name,
        customer_name=customer.name,
        order_id=order.id,
        order_number=order.order_number,
        created_at=review.created_at,
    )


@router.get("/reviews", response_model=AdminProductReviewListResponse)
def list_reviews(
    status: str = "pending",
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reviews"])),
):
    rows = db.execute(
        select(ProductReview, Product, User, Order)
        .join(Product, ProductReview.product_id == Product.id)
        .join(User, ProductReview.user_id == User.id)
        .join(OrderItem, ProductReview.order_item_id == OrderItem.id)
        .join(Order, OrderItem.order_id == Order.id)
        .where(ProductReview.status == status)
        .order_by(ProductReview.created_at.desc())
    ).all()
    return AdminProductReviewListResponse(
        items=[_to_admin_review_public(review, product, customer, order) for review, product, customer, order in rows]
    )


def _get_pending_review(db: Session, review_id: int, staff: StaffUser) -> ProductReview:
    review = db.get(ProductReview, review_id)
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    if review.status != "pending":
        raise HTTPException(status_code=409, detail=f"Review is already {review.status}")
    return review


@router.post("/reviews/{review_id}/approve", response_model=AdminProductReviewPublic)
def approve_review(
    review_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reviews"])),
):
    review = _get_pending_review(db, review_id, staff)
    review.status = "approved"
    review.moderated_by = staff.id
    review.moderated_at = utcnow()
    log_audit(db, staff.name, "Approved review", f"review #{review.id}")
    db.commit()
    db.refresh(review)
    product = db.get(Product, review.product_id)
    customer = db.get(User, review.user_id)
    order = db.get(Order, review.order_item.order_id)
    return _to_admin_review_public(review, product, customer, order)


@router.post("/reviews/{review_id}/reject", response_model=AdminProductReviewPublic)
def reject_review(
    review_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reviews"])),
):
    review = _get_pending_review(db, review_id, staff)
    review.status = "rejected"
    review.moderated_by = staff.id
    review.moderated_at = utcnow()
    log_audit(db, staff.name, "Rejected review", f"review #{review.id}")
    db.commit()
    db.refresh(review)
    product = db.get(Product, review.product_id)
    customer = db.get(User, review.user_id)
    order = db.get(Order, review.order_item.order_id)
    return _to_admin_review_public(review, product, customer, order)
