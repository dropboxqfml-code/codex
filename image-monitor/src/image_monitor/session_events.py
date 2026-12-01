"""Receive lock/unlock notifications for the native recovery process's own session."""

import uuid
from contextlib import ExitStack, contextmanager

from image_monitor.native_state import session_id

WM_WTSSESSION_CHANGE = 0x02B1
LOCK = 0x7
UNLOCK = 0x8


class SessionEvents:
    def __init__(self, own_session):
        self.own_session = own_session
        self.state = "none"
        self.lock_count = 0
        self.unlock_count = 0
        self.registration = "unregistered"
        self.pump = None

    def receive(self, event, session):
        if session != self.own_session:
            return
        if event == LOCK:
            self.state = "locked"
            self.lock_count += 1
        elif event == UNLOCK:
            self.state = "unlocked"
            self.unlock_count += 1

    def poll(self):
        if self.pump is not None:
            self.pump()
        return self.state


@contextmanager
def watch_session_changes():
    import win32api
    import win32gui
    import win32ts

    events = SessionEvents(session_id())

    def on_message(hwnd, msg, wparam, lparam):
        if msg == WM_WTSSESSION_CHANGE:
            events.receive(wparam, lparam)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    with ExitStack() as resources:
        try:
            cls = win32gui.WNDCLASS()
            cls.hInstance = win32api.GetModuleHandle(None)
            cls.lpszClassName = "ImageMonitorSession" + uuid.uuid4().hex
            cls.lpfnWndProc = on_message
            atom = win32gui.RegisterClass(cls)
            resources.callback(win32gui.UnregisterClass, atom, cls.hInstance)
            hwnd = win32gui.CreateWindow(atom, "", 0, 0, 0, 0, 0, 0, 0, cls.hInstance, None)
            resources.callback(win32gui.DestroyWindow, hwnd)
            win32ts.WTSRegisterSessionNotification(hwnd, 0)  # NOTIFY_FOR_THIS_SESSION
        except win32gui.error as error:
            events.registration = f"error_{error.winerror}"
        else:
            resources.callback(win32ts.WTSUnRegisterSessionNotification, hwnd)

            def pump():
                while True:
                    found, msg = win32gui.PeekMessage(
                        hwnd, WM_WTSSESSION_CHANGE, WM_WTSSESSION_CHANGE, 1
                    )
                    if not found:
                        return
                    if msg[1] == 0x0012:  # Preserve WM_QUIT for its owning loop.
                        win32gui.PostQuitMessage(msg[2])
                        return
                    win32gui.DispatchMessage(msg)

            events.pump = pump
            events.registration = "registered"
        try:
            yield events
        finally:
            events.pump = None
