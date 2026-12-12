"""
Customer-facing Community feed - admin-authored posts (see
app/routers/admin_community.py for post creation/moderation and
app/models.py's CommunityPost docstring). Customers can only like and
comment, never create a top-level post. Posts always display as
"MontKailash" (see _to_post_public) - the posting staff member's real
name is tracked internally (CommunityPost.author_staff_id, for audit) but
never exposed, same as a brand Page on social media rather than an
individual's account. Comments publish immediately, no moderation queue -
staff review after the fact and delete anything that needs removing (see
admin_community.py's delete_comment).
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import get_db
from app.models import CommunityPost, CommunityPostComment, CommunityPostLike, User
from app.routers.auth import get_current_user, require_user
from app.schemas import (
    CommunityPostCommentPublic,
    CommunityPostCommentsResponse,
    CommunityPostListResponse,
    CommunityPostPublic,
    CreateCommunityPostCommentRequest,
)

router = APIRouter(prefix="/community", tags=["community"])

BRAND_NAME = "MontKailash"


def _display_name(full_name: str) -> str:
    """Formats as "First L." - never the full name, same privacy rule as
    products.py's reviewer names."""
    parts = full_name.strip().split()
    if not parts:
        return "Customer"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def _to_post_public(db: Session, post: CommunityPost, user: Optional[User]) -> CommunityPostPublic:
    like_count = db.scalar(
        select(func.count()).select_from(CommunityPostLike).where(CommunityPostLike.post_id == post.id)
    ) or 0
    liked_by_me = False
    if user:
        liked_by_me = (
            db.scalar(
                select(CommunityPostLike.id).where(
                    CommunityPostLike.post_id == post.id, CommunityPostLike.user_id == user.id
                )
            )
            is not None
        )
    comment_count = db.scalar(
        select(func.count()).select_from(CommunityPostComment).where(CommunityPostComment.post_id == post.id)
    ) or 0
    return CommunityPostPublic(
        id=post.id,
        body=post.body,
        image_urls=[img.url for img in post.images],
        author_name=BRAND_NAME,
        like_count=like_count,
        liked_by_me=liked_by_me,
        comment_count=comment_count,
        created_at=post.created_at,
    )


@router.get("/posts", response_model=CommunityPostListResponse)
def list_posts(
    limit: int = Query(20, le=50),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
):
    total = db.scalar(select(func.count()).select_from(CommunityPost)) or 0
    posts = db.scalars(
        select(CommunityPost)
        .options(selectinload(CommunityPost.images))
        .order_by(CommunityPost.created_at.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return CommunityPostListResponse(total=total, items=[_to_post_public(db, p, user) for p in posts])


@router.get("/posts/{post_id}", response_model=CommunityPostPublic)
def get_post(post_id: int, db: Session = Depends(get_db), user: Optional[User] = Depends(get_current_user)):
    post = db.get(CommunityPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    return _to_post_public(db, post, user)


@router.post("/posts/{post_id}/like", response_model=CommunityPostPublic)
def like_post(post_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    post = db.get(CommunityPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    existing = db.scalar(
        select(CommunityPostLike).where(CommunityPostLike.post_id == post_id, CommunityPostLike.user_id == user.id)
    )
    if not existing:
        db.add(CommunityPostLike(post_id=post_id, user_id=user.id))
        db.commit()
    return _to_post_public(db, post, user)


@router.delete("/posts/{post_id}/like", response_model=CommunityPostPublic)
def unlike_post(post_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    post = db.get(CommunityPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    existing = db.scalar(
        select(CommunityPostLike).where(CommunityPostLike.post_id == post_id, CommunityPostLike.user_id == user.id)
    )
    if existing:
        db.delete(existing)
        db.commit()
    return _to_post_public(db, post, user)


@router.get("/posts/{post_id}/comments", response_model=CommunityPostCommentsResponse)
def list_comments(post_id: int, db: Session = Depends(get_db)):
    if not db.get(CommunityPost, post_id):
        raise HTTPException(status_code=404, detail="Post not found")
    comments = db.scalars(
        select(CommunityPostComment)
        .options(joinedload(CommunityPostComment.user))
        .where(CommunityPostComment.post_id == post_id)
        .order_by(CommunityPostComment.created_at.desc())
    ).all()
    return CommunityPostCommentsResponse(
        items=[
            CommunityPostCommentPublic(
                id=c.id,
                body=c.body,
                commenter_name=_display_name(c.user.name),
                created_at=c.created_at,
            )
            for c in comments
        ]
    )


@router.post("/posts/{post_id}/comments", response_model=CommunityPostCommentPublic, status_code=201)
def create_comment(
    post_id: int,
    body: CreateCommunityPostCommentRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    if not db.get(CommunityPost, post_id):
        raise HTTPException(status_code=404, detail="Post not found")
    comment = CommunityPostComment(post_id=post_id, user_id=user.id, body=body.body)
    db.add(comment)
    db.commit()
    db.refresh(comment)
    return CommunityPostCommentPublic(
        id=comment.id,
        body=comment.body,
        commenter_name=_display_name(user.name),
        created_at=comment.created_at,
    )
