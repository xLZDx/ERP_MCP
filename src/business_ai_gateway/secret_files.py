"""Private permissions for newly created temporary secret directories; no 1C/COM code."""
from __future__ import annotations

import ctypes
import os
import re
import stat
from pathlib import Path


class SecretDirectoryUnavailable(RuntimeError):
    def __init__(self, reason_code: str = 'PRIVATE_SECRET_DIRECTORY_UNAVAILABLE'):
        self.reason_code = reason_code
        super().__init__('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')


class _MissingSecretFile(FileNotFoundError):
    pass


def _windows_libraries():
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32.dll", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    pointer = ctypes.c_void_p
    signatures = {
        "OpenProcessToken": ([wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL),
        "GetTokenInformation": ([wintypes.HANDLE, ctypes.c_int, pointer, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        "ConvertSidToStringSidW": ([pointer, ctypes.POINTER(pointer)], wintypes.BOOL),
        "ConvertStringSecurityDescriptorToSecurityDescriptorW": ([wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(pointer), pointer], wintypes.BOOL),
        "GetSecurityDescriptorDacl": ([pointer, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(pointer), ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
        "SetNamedSecurityInfoW": ([wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, pointer, pointer, pointer, pointer], wintypes.DWORD),
        "GetNamedSecurityInfoW": ([wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, pointer, pointer, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer)], wintypes.DWORD),
        "GetSecurityInfo": ([wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer)], wintypes.DWORD),
        "GetSecurityDescriptorControl": ([pointer, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        "GetAclInformation": ([pointer, pointer, wintypes.DWORD, ctypes.c_int], wintypes.BOOL),
        "GetAce": ([pointer, wintypes.DWORD, ctypes.POINTER(pointer)], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(advapi, name)
        function.argtypes, function.restype = arguments, result
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], wintypes.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [pointer], pointer
    kernel.GetLastError.argtypes, kernel.GetLastError.restype = [], wintypes.DWORD
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, pointer,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    return advapi, kernel


def _current_sid(advapi, kernel) -> str:
    from ctypes import wintypes

    token = wintypes.HANDLE()
    text = ctypes.c_void_p()
    try:
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))  # TOKEN_USER
        if not 0 < needed.value <= 4096:
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buffer, needed.value, ctypes.byref(needed)):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        # TOKEN_USER starts with SID_AND_ATTRIBUTES, whose first field is a pointer.
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
        if not advapi.ConvertSidToStringSidW(sid_pointer, ctypes.byref(text)):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        sid = ctypes.wstring_at(text.value)
        if not re.fullmatch(r"S-[0-9]+(?:-[0-9]+)+", sid):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        return sid
    finally:
        if text.value:
            kernel.LocalFree(text)
        if token.value:
            kernel.CloseHandle(token)


def _protect_windows(path: Path) -> None:
    # Microsoft API: SetNamedSecurityInfoW; DACL_SECURITY_INFORMATION |
    # PROTECTED_DACL_SECURITY_INFORMATION. Current identity + SYSTEM + Administrators only.
    # https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-setnamedsecurityinfow
    from ctypes import wintypes

    advapi, kernel = _windows_libraries()
    sid = _current_sid(advapi, kernel)
    descriptor = ctypes.c_void_p()
    try:
        sddl = f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        dacl = ctypes.c_void_p()
        present, defaulted = wintypes.BOOL(), wintypes.BOOL()
        if (not advapi.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted))
                or not present.value or not dacl.value):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        if advapi.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, dacl, None):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
    finally:
        if descriptor.value:
            kernel.LocalFree(descriptor)
    _verify_windows(path)


def _verify_windows_security(advapi, kernel, owner, dacl, descriptor, *, directory: bool) -> None:
    """Check owner and DACL on a security descriptor already bound to an object."""
    from ctypes import wintypes

    sid = _current_sid(advapi, kernel)
    control, revision = wintypes.WORD(), wintypes.DWORD()
    if (not owner or not dacl
            or not advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision))
            or (directory and not control.value & 0x1000)):
        raise SecretDirectoryUnavailable('WINDOWS_SECURITY_DESCRIPTOR_INVALID')

    class ACLSize(ctypes.Structure):
        _fields_ = [("count", wintypes.DWORD), ("used", wintypes.DWORD), ("free", wintypes.DWORD)]

    class AllowedACE(ctypes.Structure):
        _fields_ = [("kind", ctypes.c_ubyte), ("flags", ctypes.c_ubyte),
                    ("size", wintypes.WORD), ("mask", wintypes.DWORD)]

    info = ACLSize()
    if not advapi.GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), 2) or info.count != 3:
        raise SecretDirectoryUnavailable('WINDOWS_DACL_SHAPE_INVALID')
    allowed = {sid, "S-1-5-18", "S-1-5-32-544"}
    trustees = set()
    owner_text = ctypes.c_void_p()
    try:
        if not advapi.ConvertSidToStringSidW(owner, ctypes.byref(owner_text)):
            raise SecretDirectoryUnavailable('WINDOWS_OWNER_SID_UNREADABLE')
        if ctypes.wstring_at(owner_text.value) not in allowed:
            raise SecretDirectoryUnavailable('WINDOWS_OWNER_NOT_ALLOWED')
    finally:
        if owner_text.value:
            kernel.LocalFree(owner_text)

    # Compare actual binary SID values, not SDDL aliases (e.g. hosted administrator LA).
    for index in range(info.count):
        address = ctypes.c_void_p()
        if not advapi.GetAce(dacl, index, ctypes.byref(address)) or not address.value:
            raise SecretDirectoryUnavailable('WINDOWS_ACE_UNREADABLE')
        ace = ctypes.cast(address, ctypes.POINTER(AllowedACE)).contents
        if (ace.kind != 0 or (directory and ace.flags != 3)
                or ace.mask != 0x1F01FF or ace.size < 16):
            raise SecretDirectoryUnavailable('WINDOWS_ACE_POLICY_INVALID')
        text = ctypes.c_void_p()
        try:
            if not advapi.ConvertSidToStringSidW(address.value + ctypes.sizeof(AllowedACE), ctypes.byref(text)):
                raise SecretDirectoryUnavailable('WINDOWS_ACE_SID_UNREADABLE')
            trustee = ctypes.wstring_at(text.value)
            if trustee not in allowed:
                raise SecretDirectoryUnavailable('WINDOWS_ACE_TRUSTEE_NOT_ALLOWED')
            trustees.add(trustee)
        finally:
            if text.value:
                kernel.LocalFree(text)
    if trustees != allowed:
        raise SecretDirectoryUnavailable('WINDOWS_DACL_TRUSTEE_SET_INVALID')


def _verify_windows(path: Path, *, directory: bool = True) -> None:
    """Read permissions only; never repair/reset an existing store's ACL implicitly."""
    advapi, kernel = _windows_libraries()
    owner, dacl, observed = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if advapi.GetNamedSecurityInfoW(str(path), 1, 5, ctypes.byref(owner), None,
                                        ctypes.byref(dacl), None, ctypes.byref(observed)):
            raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
        _verify_windows_security(advapi, kernel, owner, dacl, observed, directory=directory)
    finally:
        if observed.value:
            kernel.LocalFree(observed)


def _verify_windows_handle(handle, *, directory: bool) -> None:
    """Verify object type, hard-link count, owner and DACL on the opened handle."""
    from ctypes import wintypes

    advapi, kernel = _windows_libraries()

    class FileTime(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD), ("creation", FileTime),
            ("last_access", FileTime), ("last_write", FileTime),
            ("volume_serial", wintypes.DWORD), ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD), ("link_count", wintypes.DWORD),
            ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD),
        ]

    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    info = FileInformation()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise SecretDirectoryUnavailable('WINDOWS_HANDLE_INFO_UNAVAILABLE')
    is_directory = bool(info.attributes & 0x10)
    if (info.attributes & (0x400 | 0x40) or is_directory != directory
            or (not directory and info.link_count != 1)):
        raise SecretDirectoryUnavailable('WINDOWS_HANDLE_TYPE_OR_LINK_INVALID')

    owner, dacl, observed = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if advapi.GetSecurityInfo(handle, 1, 5, ctypes.byref(owner), None,
                                  ctypes.byref(dacl), None, ctypes.byref(observed)):
            raise SecretDirectoryUnavailable('WINDOWS_HANDLE_SECURITY_UNAVAILABLE')
        _verify_windows_security(advapi, kernel, owner, dacl, observed, directory=directory)
    finally:
        if observed.value:
            kernel.LocalFree(observed)


def protect_secret_directory(path: Path) -> None:
    protect_private_directory(path, purpose='rsv')


def _private_target(path: Path, purpose: str):
    prefix = {'rsv': 'erp-mcp-rsv-', 'evidence': 'erp-mcp-evidence-'}.get(purpose)
    if (prefix is None or path.is_symlink() or path.is_junction() or not path.is_dir()
            or not path.name.startswith(prefix)):
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')


def protect_private_directory(path: Path, *, purpose: str) -> None:
    """Accept only a new empty task-specific directory, never change an existing config root."""
    _private_target(path, purpose)
    if any(path.iterdir()):
        raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
    try:
        if os.name == "nt":
            _protect_windows(path)
        else:
            path.chmod(0o700)
            info = path.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE")
    except (OSError, TypeError, ValueError):
        raise SecretDirectoryUnavailable("PRIVATE_SECRET_DIRECTORY_UNAVAILABLE") from None


def verify_private_directory(path: Path, *, purpose: str) -> None:
    _private_target(path, purpose)
    if os.name == 'nt':
        _verify_windows(path)
    else:
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')


def verify_private_file(path: Path) -> None:
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    info = path.stat()
    if info.st_nlink != 1:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    if os.name == 'nt':
        _verify_windows(path, directory=False)
    elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')


def _verify_posix_secret_root(info) -> None:
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or mode & 0o077 or mode & 0o500 != 0o500):
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')


def _verify_posix_secret_file(info) -> None:
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or mode & 0o077
            or mode & 0o400 != 0o400):
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')


def _same_file(left, right) -> bool:
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino


def _read_posix_secret_file(root: Path, ref: str) -> str:
    required_flags = ('O_DIRECTORY', 'O_NOFOLLOW')
    if any(not getattr(os, name, 0) for name in required_flags) or os.open not in os.supports_dir_fd:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    root_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        root_fd = os.open(root, root_flags)
    except OSError:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
    try:
        try:
            root_info = os.fstat(root_fd)
            root_path_info = os.stat(root, follow_symlinks=False)
            root_path_resolved = root.resolve(strict=True)
        except OSError:
            raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
        _verify_posix_secret_root(root_info)
        if root_path_resolved != root or not _same_file(root_info, root_path_info):
            raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
        try:
            secret_fd = os.open(ref, file_flags, dir_fd=root_fd)
        except FileNotFoundError:
            raise _MissingSecretFile(ref) from None
        except OSError:
            raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
        try:
            _verify_posix_secret_file(os.fstat(secret_fd))
            with os.fdopen(secret_fd, 'r', encoding='utf-8') as secret_file:
                secret_fd = -1
                return secret_file.read().strip()
        except (OSError, RuntimeError, ValueError):
            raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
        finally:
            if secret_fd >= 0:
                os.close(secret_fd)
    except _MissingSecretFile as exc:
        raise FileNotFoundError(str(exc)) from None
    except SecretDirectoryUnavailable:
        raise
    except (OSError, RuntimeError, ValueError):
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
    finally:
        os.close(root_fd)


def _windows_final_path(kernel, handle) -> str:
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
    if not length or length >= len(buffer):
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    result = buffer.value
    if result.startswith('\\\\?\\UNC\\'):
        result = '\\\\' + result[8:]
    elif result.startswith('\\\\?\\'):
        result = result[4:]
    return result


def _create_windows_root_handle(path: Path):
    from ctypes import wintypes

    _, kernel = _windows_libraries()
    access = 0x80000000 | 0x00020000  # GENERIC_READ | READ_CONTROL
    flags = 0x02000000 | 0x00200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
    handle = kernel.CreateFileW(str(path), access, 0x1, None, 3, flags, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    try:
        _verify_windows_handle(handle, directory=True)
        expected = str(path.resolve(strict=True))
        if os.path.normcase(_windows_final_path(kernel, handle)) != os.path.normcase(expected):
            raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
        return handle
    except Exception:
        kernel.CloseHandle(handle)
        raise


def _open_windows_secret_handle(root_handle, root: Path, ref: str):
    _, kernel = _windows_libraries()
    root_final = Path(_windows_final_path(kernel, root_handle))
    file_path = root / ref
    flags = 0x00200000 | 0x08000000  # OPEN_REPARSE_POINT | SEQUENTIAL_SCAN
    handle = kernel.CreateFileW(str(file_path), 0x80000000 | 0x00020000, 0x1, None,
                                3, flags, None)  # GENERIC_READ | READ_CONTROL; share read only
    if not handle or handle == ctypes.c_void_p(-1).value:
        if kernel.GetLastError() in {2, 3}:
            raise FileNotFoundError(ref)
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    try:
        _verify_windows_handle(handle, directory=False)
        file_final = Path(_windows_final_path(kernel, handle))
        if file_final.parent != root_final:
            raise SecretDirectoryUnavailable('WINDOWS_SECRET_FILE_OUTSIDE_ROOT')
        return handle
    except Exception:
        kernel.CloseHandle(handle)
        raise


def _read_windows_secret_file(root: Path, ref: str) -> str:
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
    if resolved_root != root:
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    _, kernel = _windows_libraries()
    root_handle = _create_windows_root_handle(root)
    try:
        file_handle = _open_windows_secret_handle(root_handle, root, ref)
        try:
            _verify_windows_handle(file_handle, directory=False)
            import msvcrt

            descriptor = msvcrt.open_osfhandle(int(file_handle), os.O_RDONLY | os.O_BINARY)
            file_handle = None
            try:
                with os.fdopen(descriptor, 'r', encoding='utf-8') as secret_file:
                    descriptor = -1
                    return secret_file.read().strip()
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        finally:
            if file_handle is not None:
                kernel.CloseHandle(file_handle)
    except FileNotFoundError:
        raise
    except SecretDirectoryUnavailable:
        raise
    except (OSError, RuntimeError, ValueError):
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE') from None
    finally:
        kernel.CloseHandle(root_handle)


def read_secret_file(root: Path, ref: str) -> str:
    """Read a secret only after verifying permissions on the object actually opened."""
    if not root.is_absolute():
        raise SecretDirectoryUnavailable('PRIVATE_SECRET_DIRECTORY_UNAVAILABLE')
    if os.name == 'nt':
        return _read_windows_secret_file(root, ref)
    return _read_posix_secret_file(root, ref)
