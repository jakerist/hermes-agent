"""Full-screen vs desktop-shell capture routing (#60081, wallpaper-only bug).

`capture(app='screen')` previously resolved to the OS shell/desktop window
(Progman/WorkerW on Windows) via list_windows — the wallpaper + icons layer —
so "screenshot my screen" always showed a bare desktop no matter what was
actually displayed. cua-driver's `get_desktop_state` does a real composited
full-screen grab; the `screen`/`fullscreen`/`all` sentinels now route there,
while `desktop` keeps the shell-window lane (with clickable elements).

Salvaged from @2ndNatureAI's PR #60081 (enumeration-hang bypass) and extended
with the sentinel split + no-elements guidance note.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional

import pytest

# 8×8 transparent PNG — decodes cleanly for dimension sniffing.
_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAADUlEQVR4nG"
    "NgGAUgAAABCAABgukLHQAAAABJRU5ErkJggg=="
)


class _FakeSession:
    """Records tool calls; serves get_config / set_config / get_desktop_state
    and (for the desktop-shell path) list_windows / screenshot."""

    def __init__(
        self,
        windows: Optional[list[dict[str, Any]]] = None,
        desktop_image: Optional[str] = _PNG_B64,
        capture_scope: str = "window",
    ):
        self.calls: list[tuple] = []
        self._windows = windows or []
        self._desktop_image = desktop_image
        self._scope = capture_scope
        self.capabilities_discovered = True

    def supports_input_value(self, tool: str, property_name: str, value: Any) -> bool:
        return False

    def _has_tool(self, name: str) -> bool:
        return name in {"get_desktop_state", "screenshot", "list_windows"}

    def call_tool(self, name: str, args: dict[str, Any], timeout: float = 30.0):
        self.calls.append((name, dict(args or {})))
        if name == "get_config":
            return {
                "data": "",
                "images": [],
                "structuredContent": {"capture_scope": self._scope},
                "isError": False,
            }
        if name == "set_config":
            self._scope = args["value"]
            return {"data": "ok", "images": [], "structuredContent": None,
                    "isError": False}
        if name == "get_desktop_state":
            images = [self._desktop_image] if self._desktop_image else []
            return {
                "data": "desktop state",
                "images": images,
                "image_mime_types": ["image/png"] if images else [],
                "structuredContent": {"screen_width": 8, "screen_height": 8},
                "isError": False,
            }
        if name == "list_windows":
            return {
                "data": "",
                "images": [],
                "structuredContent": {"windows": self._windows},
                "isError": False,
            }
        if name == "screenshot":
            return {
                "data": "",
                "images": [_PNG_B64],
                "image_mime_types": ["image/png"],
                "structuredContent": None,
                "isError": False,
            }
        raise AssertionError(f"unexpected tool call: {name}")

    def called(self, name: str) -> list[dict[str, Any]]:
        return [a for (n, a) in self.calls if n == name]


def _make_backend(session: _FakeSession):
    from tools.computer_use.cua_backend import CuaDriverBackend

    backend = CuaDriverBackend()
    backend._session = session
    backend._session_id = "test-session"
    return backend


class TestFullScreenLane:
    @pytest.mark.parametrize("sentinel", ["screen", "Screen", "fullscreen",
                                          "full screen", "all"])
    def test_screen_sentinels_route_to_get_desktop_state(self, sentinel):
        session = _FakeSession()
        backend = _make_backend(session)

        cap = backend.capture(mode="som", app=sentinel)

        assert session.called("get_desktop_state"), (
            f"app={sentinel!r} must use the composited desktop lane"
        )
        assert not session.called("list_windows"), (
            "full-screen capture must not enumerate windows (enumeration "
            "can hang on Windows — trycua/cua#2110)"
        )
        assert cap.png_b64 == _PNG_B64
        assert cap.elements == []
        assert cap.app == "screen"


    def test_capture_scope_switched_and_restored(self):
        session = _FakeSession(capture_scope="window")
        backend = _make_backend(session)

        backend.capture(mode="vision", app="screen")

        set_calls = session.called("set_config")
        assert {"key": "capture_scope", "value": "desktop",
                "session": "test-session"} in set_calls
        assert {"key": "capture_scope", "value": "window",
                "session": "test-session"} in set_calls
        assert session._scope == "window", "prior scope must be restored"

    def test_scope_untouched_when_already_desktop(self):
        session = _FakeSession(capture_scope="desktop")
        backend = _make_backend(session)

        backend.capture(mode="vision", app="screen")

        assert not session.called("set_config")

    def test_imageless_desktop_state_fails_closed_with_guidance(self):
        session = _FakeSession(desktop_image=None)
        backend = _make_backend(session)

        cap = backend.capture(mode="vision", app="screen")

        assert cap.png_b64 is None
        assert cap.window_title

    def test_dimensions_come_from_decoded_image(self):
        session = _FakeSession()
        backend = _make_backend(session)

        cap = backend.capture(mode="vision", app="screen")

        # The 8×8 PNG's real dimensions win over structuredContent.
        assert (cap.width, cap.height) == (8, 8)
        assert cap.png_bytes_len == len(base64.b64decode(_PNG_B64))

    def test_exact_pid_window_target_bypasses_full_screen_lane(self):
        session = _FakeSession()
        backend = _make_backend(session)

        backend.capture(mode="vision", app="screen", pid=123, window_id=456)

        assert not session.called("get_desktop_state"), (
            "an exact pid/window target must win over the app sentinel"
        )


class TestDesktopShellLane:
    _PROGMAN = {
        "app_name": "Progman",
        "title": "Program Manager",
        "pid": 100,
        "window_id": 1,
        "off_screen": False,
        "z_index": 0,
    }

    def test_desktop_sentinel_keeps_shell_window_lane(self):
        session = _FakeSession(windows=[self._PROGMAN])
        backend = _make_backend(session)

        cap = backend.capture(mode="vision", app="desktop")

        assert session.called("list_windows"), (
            "app='desktop' must still resolve the shell window so desktop "
            "icons stay clickable"
        )
        assert not session.called("get_desktop_state")
        assert backend._active_pid == 100
        assert cap.note == ""

    def test_desktop_sentinel_without_shell_window_fails_with_guidance(self):
        session = _FakeSession(windows=[{
            "app_name": "Notepad", "title": "Untitled", "pid": 7,
            "window_id": 9, "off_screen": False, "z_index": 1,
        }])
        backend = _make_backend(session)

        cap = backend.capture(mode="vision", app="desktop")

        assert cap.png_b64 is None
        assert cap.window_title


class TestNoteInSummary:
    def test_capture_response_appends_note_line(self, tmp_path, monkeypatch):
        import hermes_constants
        from tools.computer_use.backend import CaptureResult
        from tools.computer_use import tool as cu_tool

        monkeypatch.setattr(hermes_constants, "get_hermes_dir",
                            lambda *a, **k: tmp_path)
        monkeypatch.setattr(cu_tool, "_should_route_through_aux_vision",
                            lambda: False)

        cap = CaptureResult(
            mode="vision", width=8, height=8, png_b64=_PNG_B64,
            elements=[], app="screen",
            window_title="Full screen (composited)",
            png_bytes_len=len(base64.b64decode(_PNG_B64)),
            note="full-screen capture has no interactable elements; "
                 "call capture(app='desktop') for the desktop shell",
        )
        result = cu_tool._capture_response(cap)

        text = str(result)
        assert "full-screen capture has no interactable elements" in text


def _big_png_b64(width: int, height: int) -> str:
    """A decodable PNG at ``width``×``height``. A flat fill keeps encoding fast; only
    the pixel dimensions matter to the size cap."""
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (width, height), (32, 64, 128)).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode("ascii")


def _png_size(png_b64: str) -> tuple[int, int]:
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(base64.b64decode(png_b64))) as image:
        return image.size


class TestFullScreenDownscale:
    """#145033: `get_desktop_state` ignores the driver's `max_image_dimension`, so a 5K
    full-screen grab shipped at native resolution — 22.7 MB of base64, past the
    provider's 5 MB image limit. The cap has to be applied on our side."""

    def _capture(self, image: Optional[str], cap: Optional[int], monkeypatch):
        from tools.computer_use import cua_backend

        monkeypatch.setattr(cua_backend, "_computer_use_max_image_dimension",
                            lambda: cap)
        backend = _make_backend(_FakeSession(desktop_image=image))
        return backend.capture(mode="vision", app="screen")

    def test_downscales_to_the_configured_cap(self, monkeypatch):
        cap = self._capture(_big_png_b64(1200, 800), 256, monkeypatch)

        assert cap.png_b64 is not None
        assert _png_size(cap.png_b64) == (256, 171)
        assert (cap.width, cap.height) == (256, 171), (
            "reported dimensions must describe the pixels actually sent"
        )
        assert cap.png_bytes_len == len(base64.b64decode(cap.png_b64))

    def test_note_names_the_factor_back_to_native_coordinates(self, monkeypatch):
        cap = self._capture(_big_png_b64(1200, 800), 256, monkeypatch)

        assert "downscaled from 1200x800 to 256x171" in cap.note
        # Clicks take raw x/y, so a shrunk image needs the factor to stay actionable.
        assert "multiply any coordinates you report by 4.69" in cap.note
        assert "full-screen capture has no interactable elements" in cap.note

    def test_image_within_the_cap_keeps_its_exact_bytes(self, monkeypatch):
        cap = self._capture(_PNG_B64, 1456, monkeypatch)

        assert cap.png_b64 == _PNG_B64
        assert (cap.width, cap.height) == (8, 8)
        assert "downscaled" not in cap.note

    def test_disabled_cap_returns_native_resolution(self, monkeypatch):
        image = _big_png_b64(1200, 800)
        cap = self._capture(image, None, monkeypatch)

        assert cap.png_b64 == image
        assert _png_size(image) == (1200, 800)
        assert "downscaled" not in cap.note

    @pytest.mark.parametrize("max_dim, size, sent", [
        (1456, (1800, 1100), (1456, 890)),  # downscaled, and the PNG of the capped frame is still too big
        (None, (1400, 1000), (1400, 1000)),  # pixel cap disabled: bytes alone must still fit
    ])
    def test_busy_frame_fits_the_provider_image_limit(self, monkeypatch, max_dim, size, sent):
        """A pixel cap does not bound bytes: a busy frame's PNG can pass the provider's 5 MB per-image
        limit at any size, and Anthropic rejects the request (\"Image base64 size (6.3MB) exceeds API
        limit (5MB)\"). What leaves the capture must fit, at the size whose coordinates the note names."""
        import os
        from io import BytesIO

        from PIL import Image

        from agent.conversation_compression_image_shrink import _IMAGE_SHRINK_TARGET_BYTES

        out = BytesIO()
        Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(out, format="PNG")
        frame = base64.b64encode(out.getvalue()).decode("ascii")
        assert len(frame) > 5 * 1024 * 1024, "precondition: the native frame is over the provider limit"

        cap = self._capture(frame, max_dim, monkeypatch)

        assert len(cap.png_b64) <= _IMAGE_SHRINK_TARGET_BYTES < 5 * 1024 * 1024
        assert cap.image_mime_type == "image/jpeg"
        assert _png_size(cap.png_b64) == sent == (cap.width, cap.height), (
            "the byte fallback must not change the pixel size the coordinate note describes")
        assert cap.png_bytes_len == len(base64.b64decode(cap.png_b64))
        assert ("downscaled from" in cap.note) == (sent != size)

    def test_undecodable_frame_is_shipped_as_is(self, monkeypatch):
        cap = self._capture("not-a-png-at-all", 256, monkeypatch)

        assert cap.png_b64 == "not-a-png-at-all", (
            "a frame Pillow cannot decode must not cost the model its screenshot"
        )
