"""
Uploads a brand-submitted product photo, or a customer's claim supporting
photo, to Azure Blob Storage and returns its public URL - the only place
in this app that hosts a file itself, rather than only ever linking to
one (see app/config.py's azure_storage_connection_string comment: OCS's
own product photos are already hosted on OCS's own Azure Blob Storage/
CDN - this app has never needed to host anything until brand uploads).

Neither caller wires the upload directly into the record it belongs to -
see brand_products.py's upload_product_image and claims.py's
upload_claim_photo endpoints, which upload the file here and hand the
resulting URL back to the caller, who submits it through the normal
create/edit request afterward. Same two-step shape both times.
"""

import uuid

from azure.core.exceptions import AzureError
from azure.storage.blob import BlobServiceClient, ContentSettings
from fastapi import HTTPException

from app.config import settings

# Real image formats only - matches what a phone camera or a basic photo
# editor actually produces. Keyed by the browser-reported content-type
# (what FastAPI's UploadFile exposes), not the filename extension, which a
# browser doesn't reliably set correctly.
ALLOWED_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # 8MB - generous for a phone photo, small enough that one upload can't meaningfully strain the container


def _upload_image(*, file_bytes: bytes, content_type: str, prefix: str = "") -> str:
    """Shared upload path for both upload_brand_image and
    upload_claim_photo below - same container (one Azure Storage Account
    for this app, see config.py), `prefix` just namespaces the blob name
    so brand photos and claim photos don't visually mix together in the
    container listing. Raises HTTPException directly rather than a bare
    exception - always called from within a request handler. 503 if no
    Azure Storage Account has been configured yet (see config.py's
    comment - true until Addy provisions one), 400 if the file itself is
    invalid, 502 if Azure itself rejects or fails the upload."""
    if not settings.azure_storage_connection_string:
        raise HTTPException(
            status_code=503,
            detail="Image upload isn't set up yet - ask staff to finish configuring photo storage.",
        )

    extension = ALLOWED_CONTENT_TYPES.get(content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, or WEBP images are allowed.")

    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image must be smaller than 8MB.")

    # Random name, not the browser-supplied filename - keeps a path-
    # traversal/weird-character filename from ever reaching blob storage,
    # and two uploads from ever colliding on the same name.
    blob_name = f"{prefix}{uuid.uuid4().hex}{extension}"

    try:
        service_client = BlobServiceClient.from_connection_string(settings.azure_storage_connection_string)
        container_client = service_client.get_container_client(settings.azure_storage_container)
        container_client.upload_blob(
            name=blob_name,
            data=file_bytes,
            content_settings=ContentSettings(content_type=content_type),
        )
        return container_client.get_blob_client(blob_name).url
    except (AzureError, ValueError) as e:
        # ValueError alongside AzureError - a malformed/invalid connection
        # string (e.g. a typo'd AZURE_STORAGE_CONNECTION_STRING) raises a
        # plain ValueError from from_connection_string() itself, not an
        # AzureError subclass - confirmed live, this is not hypothetical.
        # Either way this should read as "upload failed", not an unhandled
        # 500 with a raw stack trace.
        raise HTTPException(status_code=502, detail=f"Upload to storage failed: {e}") from e


def upload_driver_document(*, file_bytes: bytes, content_type: str) -> str:
    """
    Driver App Stage 2 - a driver's licence/registration/insurance photo.
    Same validation/error behaviour as upload_brand_image above (503 if
    storage isn't configured, 400 for a bad file, 502 on an Azure
    failure); a separate function rather than a shared helper for now
    since this file doesn't have one yet - see the Stage 2 plan's own
    note on not preempting whatever refactor the (separate, unmerged)
    claims branch does to this file.
    """
    if not settings.azure_storage_connection_string:
        raise HTTPException(
            status_code=503,
            detail="Document upload isn't set up yet - ask staff to finish configuring photo storage.",
        )

    extension = ALLOWED_CONTENT_TYPES.get(content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, or WEBP images are allowed.")

    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image must be smaller than 8MB.")

    blob_name = f"driver-docs/{uuid.uuid4().hex}{extension}"

    try:
        service_client = BlobServiceClient.from_connection_string(settings.azure_storage_connection_string)
        container_client = service_client.get_container_client(settings.azure_storage_container)
        container_client.upload_blob(
            name=blob_name,
            data=file_bytes,
            content_settings=ContentSettings(content_type=content_type),
        )
        return container_client.get_blob_client(blob_name).url
    except (AzureError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Upload to storage failed: {e}") from e


def upload_proof_of_delivery_photo(*, file_bytes: bytes, content_type: str) -> str:
    """
    Driver App Stage 5 - the handoff photo a driver captures to close out
    a delivery (see ProofOfDelivery in models.py). Same validation/error
    behaviour as upload_brand_image/upload_driver_document above.
    """
    if not settings.azure_storage_connection_string:
        raise HTTPException(
            status_code=503,
            detail="Photo upload isn't set up yet - ask staff to finish configuring photo storage.",
        )

    extension = ALLOWED_CONTENT_TYPES.get(content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, or WEBP images are allowed.")

    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image must be smaller than 8MB.")

    blob_name = f"proof-of-delivery/{uuid.uuid4().hex}{extension}"

    try:
        service_client = BlobServiceClient.from_connection_string(settings.azure_storage_connection_string)
        container_client = service_client.get_container_client(settings.azure_storage_container)
        container_client.upload_blob(
            name=blob_name,
            data=file_bytes,
            content_settings=ContentSettings(content_type=content_type),
        )
        return container_client.get_blob_client(blob_name).url
    except (AzureError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Upload to storage failed: {e}") from e


def upload_driver_profile_photo(*, file_bytes: bytes, content_type: str) -> str:
    """
    A driver's own profile photo, shown to the customer on their order-
    tracking screen alongside the driver's name. Same validation/error
    behaviour as upload_brand_image/upload_driver_document above.
    """
    if not settings.azure_storage_connection_string:
        raise HTTPException(
            status_code=503,
            detail="Photo upload isn't set up yet - ask staff to finish configuring photo storage.",
        )

    extension = ALLOWED_CONTENT_TYPES.get(content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, or WEBP images are allowed.")

    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image must be smaller than 8MB.")

    blob_name = f"driver-profile/{uuid.uuid4().hex}{extension}"

    try:
        service_client = BlobServiceClient.from_connection_string(settings.azure_storage_connection_string)
        container_client = service_client.get_container_client(settings.azure_storage_container)
        container_client.upload_blob(
            name=blob_name,
            data=file_bytes,
            content_settings=ContentSettings(content_type=content_type),
        )
        return container_client.get_blob_client(blob_name).url
    except (AzureError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Upload to storage failed: {e}") from e


def upload_brand_image(*, file_bytes: bytes, content_type: str) -> str:
    return _upload_image(file_bytes=file_bytes, content_type=content_type)


def upload_claim_photo(*, file_bytes: bytes, content_type: str) -> str:
    """Product/packaging photos a customer attaches to a claim (see
    routers/claims.py) - same validation and failure modes as
    upload_brand_image, just a separate blob-name prefix."""
    return _upload_image(file_bytes=file_bytes, content_type=content_type, prefix="claims/")


def upload_community_image(*, file_bytes: bytes, content_type: str) -> str:
    """Optional photo a staff member attaches to a Community post (see
    routers/admin_community.py) - same validation and failure modes as
    upload_brand_image, just a separate blob-name prefix."""
    return _upload_image(file_bytes=file_bytes, content_type=content_type, prefix="community/")
