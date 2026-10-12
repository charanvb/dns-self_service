from pydantic import BaseModel


class ZoneAdminUserOut(BaseModel):
    id: int
    username: str
    display_name: str


class ZoneAdminAssignmentOut(BaseModel):
    id: int
    zone_id: int
    zone_name: str
    user_id: int
    username: str
    display_name: str


class ZoneAdminAssignmentIn(BaseModel):
    zone_id: int
    user_id: int
