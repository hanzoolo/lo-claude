"""Minimal X11 input for the GUI sandbox, via libXtst (no python-xlib needed).
Only ever pointed at the private Xvfb display."""
import ctypes
import time

_X = ctypes.cdll.LoadLibrary("libX11.so.6")
_T = ctypes.cdll.LoadLibrary("libXtst.so.6")
_X.XOpenDisplay.restype = ctypes.c_void_p
_X.XOpenDisplay.argtypes = [ctypes.c_char_p]
_X.XStringToKeysym.restype = ctypes.c_ulong
_X.XStringToKeysym.argtypes = [ctypes.c_char_p]
_X.XKeysymToKeycode.restype = ctypes.c_ubyte
_X.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
_X.XFlush.argtypes = [ctypes.c_void_p]
_X.XCloseDisplay.argtypes = [ctypes.c_void_p]
_T.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
_T.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
_T.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]


class Input:
    def __init__(self, display):
        assert display not in (":0", ":1"), "never drive a real display"
        self.d = _X.XOpenDisplay(display.encode())
        if not self.d:
            raise RuntimeError(f"can't open display {display}")

    def _code(self, name):
        code = _X.XKeysymToKeycode(self.d, _X.XStringToKeysym(name.encode()))
        if not code:
            raise ValueError(f"no keycode for {name}")
        return code

    def key(self, *names, hold=0.05):
        """key('Control_L', 'Alt_L', 'space') presses them together."""
        codes = [self._code(n) for n in names]
        for c in codes:
            _T.XTestFakeKeyEvent(self.d, c, True, 0)
        _X.XFlush(self.d)
        time.sleep(hold)
        for c in reversed(codes):
            _T.XTestFakeKeyEvent(self.d, c, False, 0)
        _X.XFlush(self.d)
        time.sleep(0.25)

    def click(self, x, y, button=1):
        _T.XTestFakeMotionEvent(self.d, -1, x, y, 0)
        _X.XFlush(self.d)
        time.sleep(0.1)
        _T.XTestFakeButtonEvent(self.d, button, True, 0)
        _X.XFlush(self.d)
        time.sleep(0.05)
        _T.XTestFakeButtonEvent(self.d, button, False, 0)
        _X.XFlush(self.d)
        time.sleep(0.4)

    def close(self):
        _X.XCloseDisplay(self.d)
