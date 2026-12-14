from uuid import UUID

from sqlmodel import Field
from .bases import TenantBaseModel


class User(TenantBaseModel, table=True):
    """
    Tenant-specific user information.
    Links a global user (from Auth DB) to a specific tenant.
    """

    __tablename__ = "users"

    auth_user_id: UUID = Field(index=True, unique=True)

    # Tenant-specific user info
    is_admin: bool = Field(default=False)
    # ID del departamento organizacional. La tabla ``departments`` es propiedad
    # de la app host (Metal-ERP), por eso aquí NO se declara la FK: el paquete
    # se mantiene desacoplado y la app crea la restricción a nivel de BD.
    department_id: UUID | None = Field(default=None, index=True)
    # is_active removed — soft-delete via SoftDeleteMixin (deleted_at)
