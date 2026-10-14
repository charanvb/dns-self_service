# Single shared declarative base — every ORM model in shared/models/* must
# inherit from this so Alembic autogenerate sees the full schema in one place.
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
