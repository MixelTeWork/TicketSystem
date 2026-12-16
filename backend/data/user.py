from __future__ import annotations

from typing import Any, TypedDict

from bafser import PublicError, Role, UserBase, UserKwargs, UserRole, randstr
from sqlalchemy import ForeignKey, Integer, orm
from sqlalchemy.orm import Mapped, Session, mapped_column

from data import Roles, Tables
from data.help_content import current_notice_generation
from data.permission_access import PermissionAccess


class StaffAccessError(PublicError):
    status = 403


class UserData(TypedDict):
    id: int
    name: str
    login: str
    roles: list[str]
    operations: list[str]


class UserWithPasswordData(UserData):
    password: str


class StaffData(UserData):
    access: list[int]


class FullUserData(TypedDict):
    id: int
    name: str
    login: str
    roles: list[tuple[int, str]]
    operations: list[str]
    bossId: int | None
    deleted: bool
    access: list[int]


class User(UserBase):
    bossId: Mapped[int | None] = mapped_column(Integer, ForeignKey(f"{Tables.User}.id"), nullable=True, default=None)
    helpNoticeBaseline: Mapped[int] = mapped_column(Integer, default_factory=current_notice_generation, server_default="0", nullable=False)

    boss: Mapped[User | None] = orm.relationship("User", init=False)
    access: Mapped[list[PermissionAccess]] = orm.relationship("PermissionAccess", init=False)

    @classmethod
    def new(
        cls,
        creator: UserBase | None,
        login: str,
        password: str,
        name: str,
        roles: list[int],
        bossId: int | None = None,
        db_sess: Session | None = None,
        *,
        commit: bool = True,
    ) -> User:
        """Create a user and role audits in the caller's optional transaction."""
        return super().new(creator, login, password, name, roles, db_sess=db_sess, commit=commit, bossId=bossId)

    @classmethod
    def _new(cls, db_sess: Session, user_kwargs: UserKwargs, bossId: int | None = None, **kwargs: Any) -> User:
        return cls(**user_kwargs, bossId=bossId, **kwargs)

    @staticmethod
    def list_options():
        """Load permissions in batches rather than multiplying each user's rows."""
        return (orm.selectinload(User.roles).joinedload(UserRole.role).selectinload(Role.permissions),)

    @classmethod
    def create_with_password(cls, actor: User, login: str, name: str, role: int, *, bossId: int | None = None) -> UserWithPasswordData:
        if cls.get_by_login(login, includeDeleted=True) is not None:
            raise PublicError(f"User with login '{login}' already exist")
        password = randstr(8)
        user = cls.new(actor, login, password, name, [role], bossId)
        return {**user.get_dict(), "password": password}

    @staticmethod
    def all_managers(*, db_sess: Session | None = None) -> list[User]:
        """Return non-deleted users with the manager role."""
        return User.query(db_sess=db_sess).join(UserRole).filter(UserRole.roleId == Roles.manager).options(*User.list_options()).all()

    @staticmethod
    def all_staff_for_manager(boss: User) -> list[User]:
        """Return non-deleted staff belonging to the manager."""
        return User.query(db_sess=boss.db_sess).filter(User.bossId == boss.id).options(*User.list_options(), orm.selectinload(User.access)).all()

    @staticmethod
    def all_staff_for_event(boss: User, eventId: int) -> list[User]:
        """Return the manager's non-deleted staff with access to the event."""
        return (
            User.query(db_sess=boss.db_sess)
            .filter(
                User.bossId == boss.id,
                User.access.any(PermissionAccess.eventId == eventId),
            )
            .options(*User.list_options())
            .all()
        )

    def is_organizer(self) -> bool:
        return self.is_admin() or self.has_any_role((Roles.owner, Roles.manager))

    def add_access(self, eventId: int, actor: User, commit: bool = True) -> None:
        """Grant event access, optionally committing the audit log."""
        PermissionAccess.new(actor, self.id, eventId, commit)

    def remove_access(self, eventId: int, actor: User, commit: bool = True) -> None:
        """Revoke existing event access, optionally committing the audit log."""
        for item in self.access:
            if item.eventId == eventId:
                item.delete(actor, commit=commit)
                return

    def has_access(self, eventId: int) -> bool:
        """Check whether the user has an access grant for the event."""
        return any(item.eventId == eventId for item in self.access)

    def set_staff_event_access(self, eventId: int, staff_ids: list[int]) -> None:
        """Replace event access for this manager's staff and commit the audit logs."""
        selected_ids = set(staff_ids)
        for staff in User.all_staff_for_manager(self):
            selected = staff.id in selected_ids
            has_access = staff.has_access(eventId)
            if selected and not has_access:
                staff.add_access(eventId, self, commit=False)
            elif has_access and not selected:
                staff.remove_access(eventId, self, commit=False)
        self.db_sess.commit()

    def set_staff_access(self, staff: User, event_ids: list[int]) -> StaffData:
        """Replace managed grants atomically, preserving grants outside this manager's scope."""
        from data.event import Event

        if staff.bossId != self.id:
            raise StaffAccessError("Это не ваш сотрудник")
        selected = set(event_ids)
        allowed = {event.id for event in Event.all_for_user(self)}
        if not selected.issubset(allowed):
            raise StaffAccessError("Нет доступа к мероприятию")
        current = {grant.eventId for grant in staff.access}
        for event_id in selected - current:
            staff.add_access(event_id, self, commit=False)
        for event_id in (current & allowed) - selected:
            staff.remove_access(event_id, self, commit=False)
        self.db_sess.commit()
        return staff.get_dict_staff(allowed)

    def get_dict_staff(self, allowed_event_ids: set[int]) -> StaffData:
        return {**self.get_dict(), "access": sorted(grant.eventId for grant in self.access if grant.eventId in allowed_event_ids)}

    def get_dict(self) -> UserData:
        return {
            "id": self.id,
            "name": self.name,
            "login": self.login,
            "roles": self.get_roles_names(),
            "operations": self.get_operations(),
        }

    def get_dict_full(self) -> FullUserData:
        return {
            "id": self.id,
            "name": self.name,
            "login": self.login,
            "roles": self.get_roles(),
            "bossId": self.bossId,
            "deleted": self.deleted,
            "access": [v.eventId for v in self.access],
            "operations": self.get_operations(),
        }
