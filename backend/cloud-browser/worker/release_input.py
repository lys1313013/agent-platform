"""Reset stuck RFB keys/buttons on the local X server after revoking an injector."""

from ctypes import CDLL, POINTER, byref, c_char, c_int, c_uint, c_ulong, c_void_p

x11 = CDLL("libX11.so.6")
xtst = CDLL("libXtst.so.6")
x11.XOpenDisplay.argtypes = [c_void_p]
x11.XOpenDisplay.restype = c_void_p
x11.XQueryKeymap.argtypes = [c_void_p, POINTER(c_char)]
x11.XDefaultRootWindow.argtypes = [c_void_p]
x11.XDefaultRootWindow.restype = c_ulong
x11.XQueryPointer.argtypes = [
    c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_ulong),
    POINTER(c_int), POINTER(c_int), POINTER(c_int), POINTER(c_int), POINTER(c_uint),
]
x11.XSync.argtypes = [c_void_p, c_int]
x11.XCloseDisplay.argtypes = [c_void_p]
xtst.XTestFakeKeyEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]
xtst.XTestFakeButtonEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]

display = x11.XOpenDisplay(None)
if not display:
    raise SystemExit(1)
try:
    keys = (c_char * 32)()
    x11.XQueryKeymap(display, keys)
    for key, value in enumerate(bytes(keys)):
        for bit in range(8):
            if value & (1 << bit):
                xtst.XTestFakeKeyEvent(display, key * 8 + bit, 0, 0)

    root, child = c_ulong(), c_ulong()
    root_x, root_y, win_x, win_y = c_int(), c_int(), c_int(), c_int()
    mask = c_uint()
    x11.XQueryPointer(
        display, x11.XDefaultRootWindow(display), byref(root), byref(child), byref(root_x),
        byref(root_y), byref(win_x), byref(win_y), byref(mask),
    )
    for button in range(1, 6):
        if mask.value & (1 << (button + 7)):
            xtst.XTestFakeButtonEvent(display, button, 0, 0)
    x11.XSync(display, 0)
finally:
    x11.XCloseDisplay(display)
