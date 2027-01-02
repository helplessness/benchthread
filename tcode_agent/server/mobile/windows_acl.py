"""Check Windows mobile secrets in both the main runtime and isolated deployment CLI."""
from pathlib import Path


def windows_private(path: Path, *, public=False) -> bool:
    # POSIX mode flags and st_uid are not Windows access checks. No ACL changes
    # to pre-existing user files. Allow the user, local system and admins.
    import win32api
    import win32security as sec
    import ntsecuritycon as rights
    import pywintypes
    try:
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), rights.TOKEN_QUERY)
        try:
            user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        desc = sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
        acl = desc.GetSecurityDescriptorDacl()
        if not acl or desc.GetSecurityDescriptorOwner() != user:
            return False
        trusted = {sec.ConvertSidToStringSid(user), "S-1-5-18", "S-1-5-32-544"}
        # Ignore only explicit deny entries. Unknown/object-specific allows
        # cannot establish that this is a private file.
        for i in range(acl.GetAceCount()):
            header, mask, *rest = acl.GetAce(i)
            if header[0] == sec.ACCESS_DENIED_ACE_TYPE:
                continue
            if header[0] != sec.ACCESS_ALLOWED_ACE_TYPE:
                return False
            if sec.ConvertSidToStringSid(rest[-1]) in trusted:
                continue
            if public and not mask & ~(rights.FILE_GENERIC_READ | rights.FILE_GENERIC_EXECUTE):
                continue
            return False
        return True
    except (OSError, pywintypes.error):
        return False
