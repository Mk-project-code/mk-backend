from sqlalchemy.orm import Session

from app.models import AuditLogEntry


def log_audit(db: Session, actor: str, action: str, target: str) -> None:
    """Ported from logAudit() in MontKailash.dc.html. Doesn't commit - caller does."""
    db.add(AuditLogEntry(actor=actor, action=action, target=target))
