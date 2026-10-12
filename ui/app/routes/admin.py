import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, require_roles
from shared.database.session import get_session
from shared.models.auth import ROLE_ZONE_ADMIN, Role, User, UserRole
from shared.models.zones import DnsZone, ZoneAdmin

from ui.app.schemas.admin import ZoneAdminAssignmentIn, ZoneAdminAssignmentOut, ZoneAdminUserOut

logger = logging.getLogger("admin_api")

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/zone-admin-users", response_model=list[ZoneAdminUserOut])
def list_zone_admin_users(
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    """Users eligible to be assigned as zone admins (holders of ZONE_ADMIN)."""
    rows = db.execute(
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == ROLE_ZONE_ADMIN, User.is_active.is_(True))
        .order_by(User.username)
    ).scalars().all()
    return [ZoneAdminUserOut(id=u.id, username=u.username, display_name=u.display_name) for u in rows]


@router.get("/zone-admins", response_model=list[ZoneAdminAssignmentOut])
def list_zone_admins(
    search: str = Query("", min_length=0, max_length=255),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    query = (
        select(ZoneAdmin, DnsZone.zone_name, User.username, User.display_name)
        .join(DnsZone, DnsZone.id == ZoneAdmin.zone_id)
        .join(User, User.id == ZoneAdmin.user_id)
    )
    if search:
        query = query.where(DnsZone.zone_name.ilike(f"%{search}%") | User.username.ilike(f"%{search}%"))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(
        query.order_by(DnsZone.zone_name, User.username).offset((page - 1) * page_size).limit(page_size)
    ).all()
    items = [
        ZoneAdminAssignmentOut(
            id=za.id, zone_id=za.zone_id, zone_name=zone_name, user_id=za.user_id,
            username=username, display_name=display_name,
        )
        for za, zone_name, username, display_name in rows
    ]
    return items


@router.post("/zone-admins", response_model=ZoneAdminAssignmentOut, status_code=status.HTTP_201_CREATED)
def assign_zone_admin(
    body: ZoneAdminAssignmentIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    zone = db.get(DnsZone, body.zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found")

    target_user = db.get(User, body.user_id)
    if target_user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    has_zone_admin_role = db.execute(
        select(UserRole.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == target_user.id, Role.name == ROLE_ZONE_ADMIN)
    ).first()
    if has_zone_admin_role is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User does not hold the ZONE_ADMIN role")

    assignment = ZoneAdmin(zone_id=body.zone_id, user_id=body.user_id)
    db.add(assignment)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "User is already an admin for this zone")
    db.refresh(assignment)
    logger.info(
        "zone=%s assigned to user=%s by cloudops_admin=%s", body.zone_id, body.user_id, user.user_id
    )
    return ZoneAdminAssignmentOut(
        id=assignment.id, zone_id=zone.id, zone_name=zone.zone_name,
        user_id=target_user.id, username=target_user.username, display_name=target_user.display_name,
    )


@router.delete("/zone-admins/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
def unassign_zone_admin(
    assignment_id: int,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    assignment = db.get(ZoneAdmin, assignment_id)
    if assignment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assignment not found")
    db.delete(assignment)
    db.commit()
    logger.info(
        "zone admin assignment=%s (zone=%s, user=%s) removed by cloudops_admin=%s",
        assignment_id, assignment.zone_id, assignment.user_id, user.user_id,
    )
