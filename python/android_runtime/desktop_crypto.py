"""Windows-only protection for the optional development preview."""
import ctypes,sys
from ctypes import wintypes

def protect(data,decrypt=False):
    if sys.platform!='win32':
        raise RuntimeError('Desktop sessions require Windows DPAPI; Android uses Keystore.')
    class Blob(ctypes.Structure):
        _fields_=[('size',wintypes.DWORD),('data',ctypes.c_void_p)]
    buffer=ctypes.create_string_buffer(data)
    source=Blob(len(data),ctypes.cast(buffer,ctypes.c_void_p));result=Blob()
    library=ctypes.WinDLL('crypt32',use_last_error=True)
    method=library.CryptUnprotectData if decrypt else library.CryptProtectData
    method.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    if not method(ctypes.byref(source),None,None,None,None,1,ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data,result.size)
    finally:
        release=ctypes.WinDLL('kernel32').LocalFree
        release.argtypes=[ctypes.c_void_p];release.restype=ctypes.c_void_p
        release(result.data)
