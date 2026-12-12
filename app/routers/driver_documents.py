"""
Driver App Stage 2 (Registration) - a driver uploads their licence,
vehicle registration, and insurance, and gives background-check consent.
Upload-then-reference, same two-step pattern every other upload in this
codebase uses (see routers/brand_products.py's upload_product_image):
the photo goes to blob storage first and hands back a URL, which the
driver's own client then references when creating the DriverDocument row.

Review happens on the driver as a whole, not per-document - see
app/routers/admin_driver_verification.py.
"""

from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.blob_storage import upload_driver_document
from app.database import get_db
from app.models import Driver, DriverDocument
from app.routers.driver_auth import require_driver
from app.schemas import CreateDriverDocumentRequest, DriverDocumentPublic, DriverPublic, UploadDriverDocumentResponse
from app.security import utcnow

router = APIRouter(prefix="/driver", tags=["driver"])


@router.post("/documents/upload-photo", response_model=UploadDriverDocumentResponse)
async def upload_document_photo(file: UploadFile = File(...), driver: Driver = Depends(require_driver)):
    file_bytes = await file.read()
    url = upload_driver_document(file_bytes=file_bytes, content_type=file.content_type or "")
    return UploadDriverDocumentResponse(url=url)


@router.post("/documents", response_model=DriverDocumentPublic)
def create_document(
    body: CreateDriverDocumentRequest,
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    document = DriverDocument(driver_id=driver.id, doc_type=body.doc_type, url=body.url)
    db.add(document)
    db.commit()
    db.refresh(document)
    return document


@router.get("/documents", response_model=list[DriverDocumentPublic])
def list_documents(db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    return db.scalars(
        select(DriverDocument).where(DriverDocument.driver_id == driver.id).order_by(DriverDocument.created_at)
    ).all()


@router.post("/consent", response_model=DriverPublic)
def submit_consent(db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    driver.background_check_consent_at = utcnow()
    db.commit()
    db.refresh(driver)
    return driver
