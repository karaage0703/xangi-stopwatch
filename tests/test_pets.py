import io
import json
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from xangi_stopwatch.conversation import Conversation
from xangi_stopwatch.pets import workspace_pet_update


def atlas():
    image = Image.new("RGBA", (1536, 1872))
    for row, color in [(0, "red"), (6, "green"), (8, "blue"), (3, "white")]:
        image.paste(color, (0, row * 208, 192, (row + 1) * 208))
    out = io.BytesIO()
    image.save(out, "WEBP", lossless=True)
    return out.getvalue()


@pytest.fixture
def inline_lookup(monkeypatch):
    def thread(*, target, daemon):
        assert daemon
        return SimpleNamespace(start=target)

    monkeypatch.setattr("xangi_stopwatch.conversation.threading.Thread", thread)


def test_pet_uses_selected_agent_endpoint_and_keeps_animation_rows():
    path = "/api/agents/workspace%3Aagent/pet"
    url = path + "/image?v=62"
    service = SimpleNamespace(agent_id="workspace:agent", host_url="http://localhost")
    service.request = Mock(
        side_effect=[
            io.BytesIO(json.dumps({"status": "ready", "imageUrl": url}).encode()),
            io.BytesIO(atlas()),
            io.BytesIO(json.dumps({"status": "ready", "imageUrl": url}).encode()),
        ]
    )
    revision, packed = workspace_pet_update(service, None)
    assert revision == url
    offset = 0
    for expected in [(255, 0, 0), (0, 128, 0), (0, 0, 255), (255, 255, 255)]:
        assert packed[offset] == 1
        size = struct.unpack_from("<H", packed, offset + 1)[0]
        offset += 3
        with Image.open(io.BytesIO(packed[offset : offset + size])) as frame:
            assert frame.size == (192, 208) and frame.format == "JPEG"
            assert all(
                abs(a - b) <= 3
                for a, b in zip(frame.getpixel((96, 104)), expected, strict=True)
            )
        offset += size
    assert offset == len(packed)
    assert workspace_pet_update(service, revision) == (url, None)
    assert [c.args[0] for c in service.request.call_args_list] == [
        "http://localhost" + path,
        "http://localhost" + url,
        "http://localhost" + path,
    ]


def test_refresh_removes_previous_pet_if_agent_hides_it(inline_lookup):
    service = SimpleNamespace(agent_id="next-agent", host_url="http://localhost")
    service.request = Mock(
        return_value=io.BytesIO(b'{"enabled":false,"status":"hidden"}')
    )
    transport = Mock()
    conversation = Conversation(SimpleNamespace(transport=transport), service)
    conversation.pet_url = "/api/agents/previous/pet/image?v=62"
    conversation._refresh_pet()
    transport.request.assert_not_called()
    conversation._refresh_pet()
    transport.request.assert_called_once_with("PET_CLEAR")
    assert conversation.pet_url is None


@pytest.mark.parametrize("lookup_failed", [False, True])
def test_first_lookup_releases_loading_screen_when_pet_is_unavailable(
    monkeypatch, inline_lookup, lookup_failed
):
    service = SimpleNamespace(agent_id="next-agent", host_url="http://localhost")
    transport = Mock()
    conversation = Conversation(SimpleNamespace(transport=transport), service)
    conversation.pet_waiting = True
    lookup = Mock(return_value=(None, None))
    if lookup_failed:
        lookup.side_effect = OSError("lookup failed")
    monkeypatch.setattr("xangi_stopwatch.conversation.workspace_pet_update", lookup)
    conversation._refresh_pet()
    transport.request.assert_not_called()
    conversation._refresh_pet()
    transport.request.assert_called_once_with("PET_CLEAR")
    assert not conversation.pet_waiting


@pytest.mark.parametrize("supports_wait", [False, True])
def test_handshake_sets_pet_state_before_showing_avatar(
    monkeypatch, inline_lookup, supports_wait
):
    calls = []
    status = {"microphone": True, "workspace_pets": True}
    if supports_wait:
        status["workspace_pet_wait"] = True

    def request(command, *args):
        calls.append(command)
        return status if command == "STATUS" else {"status": "ok"}

    transport = SimpleNamespace(
        request=request, is_connected=True, generation=1, user_stopped=False
    )
    output = SimpleNamespace(
        transport=transport, request=lambda action, _: calls.append(action)
    )
    conversation = Conversation(output, SimpleNamespace(face_images=lambda: {}))
    waits = iter((False, True))
    monkeypatch.setattr(conversation.closed, "wait", lambda _: next(waits))
    monkeypatch.setattr(
        "xangi_stopwatch.conversation.workspace_pet_update", lambda *_: ("rev", b"pet")
    )
    conversation._monitor()
    assert calls.index("PET_WAIT" if supports_wait else "PET_CLEAR") < calls.index(
        "images"
    )
    assert calls.index("images") < calls.index("PETIMG:3")
    assert not conversation.pet_waiting


def test_refresh_sends_only_the_current_pet_revision_once(inline_lookup):
    url = "/api/agents/xangi%3Adefault/pet/image?v=62"
    service = SimpleNamespace(agent_id=None, host_url="http://localhost")
    metadata = json.dumps({"status": "ready", "imageUrl": url}).encode()
    service.request = Mock(
        side_effect=[io.BytesIO(metadata), io.BytesIO(atlas()), io.BytesIO(metadata)]
    )
    transport = Mock()
    conversation = Conversation(SimpleNamespace(transport=transport), service)
    conversation._refresh_pet()
    conversation._refresh_pet()
    conversation.next_pet_refresh = 0
    conversation._refresh_pet()
    conversation._refresh_pet()
    command, payload = transport.request.call_args.args
    transport.request.assert_called_once()
    assert command == f"PETIMG:{len(payload)}" and payload
    assert conversation.pet_url == url


def test_agent_pet_metadata_cannot_redirect_the_image_lookup():
    service = SimpleNamespace(agent_id="local", host_url="http://localhost")
    service.request = Mock(
        return_value=io.BytesIO(
            b'{"status":"ready","imageUrl":"https://elsewhere.invalid/pet.webp"}'
        )
    )
    with pytest.raises(ValueError, match="invalid workspace pet image URL"):
        workspace_pet_update(service, None)
    service.request.assert_called_once()
