from apps.account.models import AdminAuditLog


def record(admin, target_user, action, detail=""):
    """Log one staff action so the admin panel can show who did what."""
    return AdminAuditLog.objects.create(
        admin=admin, target_user=target_user, action=action, detail=detail,
    )
