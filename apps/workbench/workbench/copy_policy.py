"""Explicit copy protection; ordinary labels never lock Develop settings."""

def is_protected_copy_name(name: str) -> bool:
    return False


def require_editable_copy(photo: dict) -> str:
    name = photo.get('copy_name', '')
    if not isinstance(name, str):
        raise ValueError('Invalid virtual-copy metadata; read the photo again')
    if photo.get('edit_protected') is True:
        raise ValueError('Virtual copy is explicitly protected')
    return name
