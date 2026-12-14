"""Current-user Windows DPAPI. Never fall back to storing plaintext."""
import base64
import ctypes as ct


class Blob(ct.Structure):
    _fields_ = [("size", ct.c_uint32), ("data", ct.c_void_p)]


def _transform(data, encrypt):
    buf = ct.create_string_buffer(data)
    source = Blob(len(data), ct.addressof(buf))
    result = Blob()
    api = ct.windll.crypt32
    fn = api.CryptProtectData if encrypt else api.CryptUnprotectData
    if not fn(ct.byref(source), None, None, None, None, 1, ct.byref(result)):
        raise OSError("Windows DPAPI failed")
    try:
        return ct.string_at(result.data, result.size)
    finally:
        ct.memset(result.data, 0, result.size)
        ct.windll.kernel32.LocalFree(ct.c_void_p(result.data))


def seal(value):
    encrypted = base64.b64encode(_transform(value.encode(), True)).decode()
    if unseal(encrypted) != value:
        raise OSError("Protected credential verification failed")
    return encrypted


def unseal(value):
    return _transform(base64.b64decode(value, validate=True), False).decode()
