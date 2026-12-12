"""
Staff-side half of the Community feature (see app/models.py's
CommunityPost/CommunityPostComment docstrings, app/routers/community.py
for the customer-facing half): composing/editing/deleting posts, and
deleting customer comments after the fact (comments publish immediately,
there's no approval queue - see CommunityPostComment's docstring). No
store scoping - posts are sitewide, same reasoning as admin_reviews.py.
"""

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.audit import log_audit
from app.blob_storage import upload_community_image
from app.database import get_db
from app.models import CommunityPost, CommunityPostComment, CommunityPostImage, StaffUser
from app.routers.community import _display_name, _to_post_public
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import (
    AdminCommunityPostCommentListResponse,
    AdminCommunityPostCommentPublic,
    CommunityPostPublic,
    CreateCommunityPostRequest,
    UploadCommunityImageResponse,
)

router = APIRouter(prefix="/admin/community", tags=["admin-community"])


@router.post("/upload-image", response_model=UploadCommunityImageResponse)
async def upload_image(
    file: UploadFile = File(...),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["community"])),
):
    file_bytes = await file.read()
    url = upload_community_image(file_bytes=file_bytes, content_type=file.content_type or "")
    return UploadCommunityImageResponse(url=url)


@router.post("/posts", response_model=CommunityPostPublic)
def create_post(
    body: CreateCommunityPostRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["community"])),
):
    post = CommunityPost(author_staff_id=staff.id, body=body.body)
    post.images = [CommunityPostImage(url=url) for url in body.image_urls]
    db.add(post)
    log_audit(db, staff.name, "Posted to Community", body.body[:80])
    db.commit()
    db.refresh(post)
    return _to_post_public(db, post, None)


@router.put("/posts/{post_id}", response_model=CommunityPostPublic)
def update_post(
    post_id: int,
    body: CreateCommunityPostRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["community"])),
):
    post = db.get(CommunityPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    post.body = body.body
    # Replace-all semantics, same as the create path - simpler and
    # sufficient than diffing which specific photos changed.
    post.images = [CommunityPostImage(url=url) for url in body.image_urls]
    log_audit(db, staff.name, "Edited Community post", f"post #{post.id}")
    db.commit()
    db.refresh(post)
    return _to_post_public(db, post, None)


@router.delete("/posts/{post_id}")
def delete_post(
    post_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["community"])),
):
    post = db.get(CommunityPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    log_audit(db, staff.name, "Deleted Community post", post.body[:80])
    db.delete(post)
    db.commit()
    return {"ok": True}


def _to_admin_comment_public(comment: CommunityPostComment) -> AdminCommunityPostCommentPublic:
    return AdminCommunityPostCommentPublic(
        id=comment.id,
        body=comment.body,
        commenter_name=_display_name(comment.user.name),
        post_id=comment.post_id,
        post_body=comment.post.body,
        created_at=comment.created_at,
    )


@router.get("/comments", response_model=AdminCommunityPostCommentListResponse)
def list_comments(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["community"])),
):
    """Every comment, newest first - there's no pending/approved split
    anymore, staff review after the fact and delete anything that needs
    removing (see delete_comment below)."""
    comments = db.scalars(
        select(CommunityPostComment)
        .options(joinedload(CommunityPostComment.user), joinedload(CommunityPostComment.post))
        .order_by(CommunityPostComment.created_at.desc())
    ).all()
    return AdminCommunityPostCommentListResponse(items=[_to_admin_comment_public(c) for c in comments])


@router.delete("/comments/{comment_id}")
def delete_comment(
    comment_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["community"])),
):
    comment = db.get(CommunityPostComment, comment_id)
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")
    log_audit(db, staff.name, "Deleted Community comment", f"comment #{comment.id}")
    db.delete(comment)
    db.commit()
    return {"ok": True}
