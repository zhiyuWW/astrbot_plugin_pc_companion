"""macOS benchmark only: send mouse events exclusively to this fixture's PID."""
import ctypes as C
import os


class Point(C.Structure):
    _fields_ = [("x", C.c_double), ("y", C.c_double)]


def self_clicker():
    cg = C.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg.CGEventCreateMouseEvent.argtypes = [C.c_void_p, C.c_uint32, Point, C.c_uint32]
    cg.CGEventCreateMouseEvent.restype = C.c_void_p
    cg.CGEventPostToPid.argtypes = [C.c_int, C.c_void_p]
    cg.CGEventPostToPid.restype = None
    cf.CFRelease.argtypes = [C.c_void_p]
    cf.CFRelease.restype = None

    def send(x, y):
        for kind in (1, 2):
            event = cg.CGEventCreateMouseEvent(None, kind, Point(x, y), 0)
            if not event:
                raise RuntimeError("could not create fixture event")
            try:
                cg.CGEventPostToPid(os.getpid(), event)
            finally:
                cf.CFRelease(event)
    return send
