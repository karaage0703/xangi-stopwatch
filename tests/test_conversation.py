import io
import json
import struct
import wave
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from xangi_stopwatch.conversation import Conversation, Services, wav_from_pcm


class Device:
    generation = 1
    is_connected = True
    user_stopped = False

    def __init__(self, pcm):
        self.pcm = pcm
        self.commands = []

    def request(self, command):
        self.commands.append(command)
        if command.startswith("MIC_READ:"):
            offset, size = map(int, command[9:].split(","))
            return {"pcm": self.pcm[offset : offset + size].hex()}
        return {"status": "ok"}


class Output:
    def __init__(self, device):
        self.transport = device
        self.actions = []

    def request(self, action, payload):
        self.actions.append(action)
        if action == "enqueue":
            return {"id": "job"}
        if action == "status":
            return {"job": {"state": "done"}}
        return {"status": "ok"}


class Voice:
    def __init__(self):
        self.calls = []
        self.on_reply = lambda: None

    def transcribe(self, data):
        self.calls.append("stt")
        with wave.open(io.BytesIO(data)) as wav:
            assert wav.getframerate() == 16000
        return "こんにちは"

    def reply(self, text):
        self.calls.append("agent")
        self.on_reply()
        return "こんにちは。"

    def reply_chunks(self, text, *, check_active):
        yield self.reply(text)

    def synthesize(self, text):
        self.calls.append("tts")
        return wav_from_pcm(bytes(3200))


def setup(pcm=None):
    if pcm is None:
        pcm = struct.pack("<h", 1000) * 8000
    output = Output(Device(pcm))
    voice = Voice()
    conversation = Conversation(output, voice)
    conversation.generation = 1
    conversation.busy = True
    return conversation, output, voice, {"mic_bytes": len(pcm)}


def test_recording_passes_stt_agent_tts_and_returns_to_manual_mode():
    c, output, voice, status = setup()
    c._process(status)
    assert voice.calls == ["stt", "agent", "tts"]
    assert "enqueue" in output.actions
    assert output.transport.commands[-2:] == ["MIC_CLEAR", "MIC_BUTTON:on"]
    assert c.state == "idle" and not c.busy


def test_monitor_acknowledges_new_conversation_before_accepting_a_ready_recording(
    monkeypatch,
):
    conversation, output, _, recording = setup()
    recording.update(mic_ready=True, new_conversation_pending=True)
    conversation.busy = False
    service = Services({"agent_id": "same-agent"}, "http://localhost:18888")
    service.session_id = "previous"
    conversation.services = service
    calls = []

    def request(command):
        calls.append(command)
        if command == "STATUS":
            return recording
        assert command == "CONVERSATION_NEW:ack"
        assert service.session_id is None
        return {"status": "ok"}

    def make_worker(*, target, args, daemon):
        assert target == conversation._process and args == (recording,) and daemon
        assert service.session_id is None
        return SimpleNamespace(start=lambda: calls.append("recording accepted"))

    waits = iter((False, True))
    monkeypatch.setattr(conversation.closed, "wait", lambda _: next(waits))
    monkeypatch.setattr(output.transport, "request", request)
    monkeypatch.setattr("xangi_stopwatch.conversation.threading.Thread", make_worker)
    conversation._monitor()
    assert calls == ["STATUS", "CONVERSATION_NEW:ack", "recording accepted"]

    def host_request(url, body, **kwargs):
        if url.endswith("/api/agents"):
            return io.BytesIO(b'{"agents":[{"id":"same-agent","workChannel":null}]}')
        payload = json.loads(body)
        if url.endswith("/api/sessions"):
            assert payload == {"agentId": "same-agent"}
            return io.BytesIO(b'{"sessionId":"new"}')
        assert payload == {"appSessionId": "new", "message": "next"}
        return io.BytesIO(b'event: done\ndata: {"response":"ok"}\n\n')

    monkeypatch.setattr(service, "request", host_request)
    assert list(service.reply_chunks("next")) == ["ok"]


def test_reset_during_session_creation_does_not_restore_the_old_session(monkeypatch):
    service = Services({"agent_id": "same-agent"}, "http://localhost:18888")

    def finish_old_creation(path, _):
        assert path == "/api/sessions"
        service.reset_session()
        return {"sessionId": "old"}

    monkeypatch.setattr(service, "_agent_channel", lambda: None)
    monkeypatch.setattr(service, "json", finish_old_creation)
    with pytest.raises(RuntimeError, match="conversation cancelled"):
        list(service.reply_chunks("discarded"))
    assert service.session_id is None


def test_cancel_during_agent_does_not_synthesize_or_play():
    c, output, voice, status = setup()
    voice.on_reply = c.cancelled.set
    c._process(status)
    assert voice.calls == ["stt", "agent"]
    assert "enqueue" not in output.actions


def test_reconnect_during_agent_drops_old_reply():
    c, output, voice, status = setup()
    voice.on_reply = lambda: setattr(output.transport, "generation", 2)
    c._process(status)
    assert voice.calls == ["stt", "agent"]
    assert "enqueue" not in output.actions
    assert "MIC_BUTTON:on" not in output.transport.commands


def test_silence_does_not_call_services():
    c, output, voice, status = setup(bytes(16000))
    c._process(status)
    assert voice.calls == []
    assert "enqueue" not in output.actions


@pytest.mark.parametrize("size", [True, -1, 3, 960002])
def test_invalid_recording_length_is_rejected(size):
    c, _, voice, _ = setup()
    c._process({"mic_bytes": size})
    assert c.error and voice.calls == []


def test_services_reject_invalid_configuration():
    with pytest.raises(ValueError):
        Services({"provider": "browser"}, "http://localhost:18888")
    with pytest.raises(ValueError):
        Services({"voice_url": "file:///tmp/private"}, "http://localhost:18888")


def test_large_mic_reads_preserve_audio_and_reduce_round_trips():
    pcm = struct.pack("<h", 1000) * 24000
    c, output, voice, status = setup(pcm)
    status["mic_read_max"] = 16384
    received = []
    original = voice.transcribe

    def transcribe(wav):
        with wave.open(io.BytesIO(wav)) as reader:
            received.append(reader.readframes(reader.getnframes()))
        return original(wav)

    voice.transcribe = transcribe
    c._process(status)
    reads = [x for x in output.transport.commands if x.startswith("MIC_READ:")]
    assert len(reads) == 3
    assert received == [pcm]
    assert set(c.timings) == {"transfer", "stt", "agent", "tts", "total", "first_audio"}


@pytest.mark.parametrize("limit", [True, 0, -1, 16385, "16384"])
def test_invalid_mic_read_limit_falls_back_to_legacy_size(limit):
    c, output, _, status = setup()
    status["mic_read_max"] = limit
    c._process(status)
    reads = [x for x in output.transport.commands if x.startswith("MIC_READ:")]
    assert len(reads) == 16
    assert not c.error


def test_transcript_and_reply_are_available_without_caption_firmware():
    c, output, _, status = setup()
    c._process(status)
    assert c.transcript == "こんにちは"
    assert c.reply_text == "こんにちは。"
    assert not any(x.startswith("CAPTION:") for x in output.transport.commands)


def test_caption_commands_follow_recognition_and_reply():
    c, output, _, status = setup()
    c.caption_supported = True
    c._process(status)
    captions = [x for x in output.transport.commands if x.startswith("CAPTION:")]
    assert captions == [
        "CAPTION:U:",
        "CAPTION:U:こんにちは",
        "CAPTION:A:こんにちは。",
        "CAPTION:U:",
    ]
    c.caption("U", "a\r\nMIC_START\nb")
    assert output.transport.commands[-1] == "CAPTION:U:a MIC_START b"


def test_cancel_does_not_publish_agent_reply():
    c, _, voice, status = setup()
    voice.on_reply = c.cancelled.set
    c._process(status)
    assert c.transcript == "こんにちは"
    assert c.reply_text == ""


def test_missing_session_recovers_on_next_recording(monkeypatch):
    conversation, output, voice, status = setup()
    service = Services({"agent_id": "agent-1"}, "http://localhost:18888")
    service.session_id = "missing"
    requests = []

    def request(url, body, **kwargs):
        path = url.removeprefix(service.host_url)
        if path == "/api/agents":
            return io.BytesIO(b'{"agents":[{"id":"agent-1","workChannel":null}]}')
        payload = json.loads(body)
        requests.append((path, payload))
        if path == "/api/sessions":
            return io.BytesIO(b'{"sessionId":"fresh"}')
        if payload["appSessionId"] == "missing":
            error = io.BytesIO(b'{"error":"Session missing not found"}')
            raise HTTPError(url, 404, "Not Found", None, error)
        return io.BytesIO(
            'event: done\ndata: {"response":"復帰しました。"}\n\n'.encode()
        )

    monkeypatch.setattr(service, "request", request)
    monkeypatch.setattr(voice, "reply_chunks", service.reply_chunks)
    monkeypatch.setattr("xangi_stopwatch.conversation.POLL_SECONDS", 0.01)

    conversation._process(status)
    assert conversation.error
    assert "tts" not in voice.calls
    assert output.transport.commands[-1] == "MIC_BUTTON:on"
    assert requests == [
        ("/api/chat", {"appSessionId": "missing", "message": "こんにちは"})
    ]

    conversation._process(status)
    assert conversation.error is None
    assert conversation.reply_text == "復帰しました。"
    assert output.actions.count("enqueue") == 1
    assert requests[1:] == [
        ("/api/sessions", {"agentId": "agent-1"}),
        ("/api/chat", {"appSessionId": "fresh", "message": "こんにちは"}),
    ]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, b'{"error":"Not Found"}'),
        (404, b'{"error":"Session another-id not found"}'),
        (404, b"bad JSON"),
        (409, b'{"error":"Session is busy"}'),
        (409, b'{"error":"Session is closed"}'),
        (None, None),
    ],
)
def test_other_chat_request_errors_keep_session(monkeypatch, status, body):
    service = Services({}, "http://localhost:18888")
    service.session_id = "original"
    requests = []
    error = (
        HTTPError(service.host_url, status, "request failed", None, io.BytesIO(body))
        if status
        else URLError("connection failed")
    )

    def request(url, payload):
        requests.append((url, json.loads(payload)))
        raise error

    monkeypatch.setattr(service, "request", request)

    with pytest.raises(type(error)) as raised:
        service.reply("hello")
    assert raised.value is error
    assert service.session_id == "original"
    assert requests == [
        (
            service.host_url + "/api/chat",
            {"appSessionId": "original", "message": "hello"},
        )
    ]


def test_stream_speaks_sentence_before_done_and_does_not_repeat(monkeypatch):
    service = Services({}, "http://localhost:18888")
    service.session_id = "test"
    stream = io.BytesIO(
        'event: text\ndata: {"fullText":"最初です。続き"}\n\nevent: text\ndata: {"fullText":"最初です。続きです。"}\n\nevent: done\ndata: {"response":"最初です。続きです。最後"}\n\n'.encode()
    )
    monkeypatch.setattr(service, "request", lambda *args: stream)
    chunks = service.reply_chunks("hello")
    assert next(chunks) == "最初です。"
    assert not stream.closed and stream.tell() < len(stream.getvalue())
    assert list(chunks) == ["続きです。", "最後"]


def test_prefetch_synthesizes_next_sentence_during_playback():
    import threading

    c, output, voice, status = setup()
    second_ready = threading.Event()
    voice.reply_chunks = lambda text, *, check_active: (x for x in ["最初。", "次。"])
    original = voice.synthesize

    def synth(text):
        result = original(text)
        if text == "次。":
            second_ready.set()
        return result

    voice.synthesize = synth
    original_call = output.request

    def request(action, payload):
        if action == "status":
            assert second_ready.wait(2), "next TTS waited for playback completion"
        return original_call(action, payload)

    output.request = request
    c._process(status)
    assert not c.error
    assert output.actions.count("enqueue") == 2
    assert c.reply_text == "最初。次。"


def test_final_answer_replaces_commentary_without_aborting(monkeypatch):
    service = Services({}, "http://localhost:18888")
    service.session_id = "test"
    monkeypatch.setattr(
        service,
        "request",
        lambda *args: io.BytesIO(
            'event: text\ndata: {"fullText":"最初。"}\n\nevent: done\ndata: {"response":"変更。"}\n\n'.encode()
        ),
    )
    chunks = service.reply_chunks("hello")
    assert next(chunks) == "最初。"
    assert list(chunks) == ["変更。"]


def test_synthesis_error_reaches_consumer_without_hanging():
    c, _, voice, _ = setup()

    def fail(text):
        raise RuntimeError("synthesis failed")

    voice.synthesize = fail
    with pytest.raises(RuntimeError, match="synthesis failed"):
        next(c.prepared_replies("hello"))


def test_cancel_during_prefetched_synthesis_drops_audio():
    import threading

    c, _, voice, _ = setup()
    entered, release = threading.Event(), threading.Event()
    original = voice.synthesize

    def synth(text):
        entered.set()
        assert release.wait(2)
        return original(text)

    voice.synthesize = synth
    results = []

    def consume():
        try:
            results.extend(c.prepared_replies("hello"))
        except RuntimeError:
            pass

    consumer = threading.Thread(target=consume)
    consumer.start()
    assert entered.wait(2)
    c.cancelled.set()
    release.set()
    consumer.join(2)
    assert not consumer.is_alive() and results == []


def test_base64_transfer_preserves_pcm_with_fewer_requests():
    import base64

    pcm = struct.pack("<h", 1000) * 24000
    c, output, voice, status = setup(pcm)
    original = output.transport.request

    def request(command):
        if command.startswith("MIC_READ_B64:"):
            output.transport.commands.append(command)
            offset, count = map(int, command.split(":")[1].split(","))
            return {"pcm": base64.b64encode(pcm[offset : offset + count]).decode()}
        return original(command)

    output.transport.request = request
    received = []

    def transcribe(wav):
        with wave.open(io.BytesIO(wav)) as reader:
            received.append(reader.readframes(reader.getnframes()))
        return ""

    voice.transcribe = transcribe
    status["mic_base64"] = True
    c._process(status)
    assert not c.error and received == [pcm]
    assert (
        len(
            [
                cmd
                for cmd in output.transport.commands
                if cmd.startswith("MIC_READ_B64:")
            ]
        )
        == 2
    )


def test_sentence_index_and_final_caption_clear():
    c, output, _, status = setup()
    c.caption_supported = c.caption_index_supported = True
    c._process(status)
    assert "CAPTION_INDEX:1" in output.transport.commands
    assert output.transport.commands[-3:] == [
        "CAPTION:U:",
        "MIC_CLEAR",
        "MIC_BUTTON:on",
    ]


@pytest.mark.parametrize(
    "frames",
    [
        [
            ("text", "探してみます。"),
            ("text", "江戸では。続き"),
            ("text", "江戸では。続きです。"),
            ("done", "江戸では。続きです。"),
        ],
        [
            ("text", "探してみます。江戸では。続きです。"),
            ("done", "江戸では。続きです。"),
        ],
        [("text", "探してみます。"), ("text", ""), ("done", "江戸では。続きです。")],
    ],
)
def test_commentary_and_final_answer_are_both_spoken_once(monkeypatch, frames):
    import json

    service = Services({}, "http://localhost:18888")
    service.session_id = "test"
    payload = "".join(
        f"event: {event}\ndata: "
        + json.dumps({"response" if event == "done" else "fullText": text})
        + "\n\n"
        for event, text in frames
    )
    monkeypatch.setattr(service, "request", lambda *args: io.BytesIO(payload.encode()))
    assert list(service.reply_chunks("歴史の話")) == [
        "探してみます。",
        "江戸では。",
        "続きです。",
    ]


def test_final_answer_only_queues_the_unspoken_tail(monkeypatch):
    conversation, output, voice, status = setup()
    service = Services({}, "http://localhost:18888")
    service.session_id = "test"
    stream = (
        'event: text\ndata: {"fullText":"探してみます。"}\n\n'
        'event: text\ndata: {"fullText":"探してみます。\\n\\n江戸では。続きです"}\n\n'
        'event: done\ndata: {"response":"江戸では。続きです"}\n\n'
    )
    monkeypatch.setattr(service, "request", lambda *args: io.BytesIO(stream.encode()))
    monkeypatch.setattr(voice, "reply_chunks", service.reply_chunks)
    spoken = []
    synthesize = voice.synthesize

    def track_synthesis(text):
        spoken.append(text)
        return synthesize(text)

    monkeypatch.setattr(voice, "synthesize", track_synthesis)
    monkeypatch.setattr("xangi_stopwatch.conversation.POLL_SECONDS", 0.01)
    conversation._process(status)

    assert conversation.error is None
    assert spoken == ["探してみます。", "江戸では。", "続きです"]
    assert output.actions.count("enqueue") == len(spoken)


def test_removing_suggestion_fragment_does_not_replay_the_answer(monkeypatch):
    import json

    service = Services({}, "http://localhost:18888")
    service.session_id = "test"
    answer = "りんごは赤いです。果汁が多いです。秋に実ります。"
    frames = [
        ("text", answer),
        ("text", answer + "\n\n<"),
        ("text", answer + "\n\n<xangi"),
        ("text", answer),
        ("text", answer),
        ("done", answer),
    ]
    payload = "".join(
        f"event: {event}\ndata: "
        + json.dumps({"response" if event == "done" else "fullText": text})
        + "\n\n"
        for event, text in frames
    )
    monkeypatch.setattr(service, "request", lambda *args: io.BytesIO(payload.encode()))

    assert list(service.reply_chunks("果物の特徴")) == [
        "りんごは赤いです。",
        "果汁が多いです。",
        "秋に実ります。",
    ]


def test_answer_caption_starts_after_audio_upload():
    c, output, _, status = setup()
    c.caption_supported = True
    original = output.request
    uploaded = []

    def request(action, payload):
        if action == "enqueue":
            assert not any(
                x.startswith("CAPTION:A:") for x in output.transport.commands
            )
            uploaded.append(True)
        return original(action, payload)

    output.request = request
    c._process(status)
    assert uploaded and not c.error
    assert "CAPTION:A:こんにちは。" in output.transport.commands


def test_long_reply_prefers_phrase_boundary(monkeypatch):
    import json

    service = Services({}, "http://localhost:18888")
    service.session_id = "test"
    phrase = "あ" * 50 + "、"
    answer = phrase + "い" * 40 + "。"
    payload = "event: done\ndata: " + json.dumps({"response": answer}) + "\n\n"
    monkeypatch.setattr(service, "request", lambda *args: io.BytesIO(payload.encode()))
    assert list(service.reply_chunks("hello")) == [phrase, "い" * 40 + "。"]


def test_device_stop_during_reply_suppresses_late_audio_without_error():
    import threading

    c, output, voice, status = setup()
    output.transport.conversation_stop = threading.Event()
    voice.on_reply = output.transport.conversation_stop.set
    c._process(status)
    assert "enqueue" not in output.actions
    assert c.error is None and c.state == "idle"
    assert not output.transport.conversation_stop.is_set()
    assert output.transport.commands[-1] == "MIC_BUTTON:on"
    # A fresh recording can be processed after stopping the old reply.
    voice.on_reply = lambda: None
    c.busy = True
    c.cancelled.clear()
    c._process(status)
    assert "enqueue" in output.actions
    assert c.error is None


@pytest.mark.parametrize("platform", ["discord", "slack"])
def test_linked_conversation_uses_agent_channel_and_reads_only_its_receipts(
    monkeypatch, platform
):
    service = Services({"agent_id": "fumika"}, "http://localhost:18888")
    channel = {"platform": platform, "channelId": "history"}
    renamed = {"platform": platform, "channelId": "other-history"}
    work_channel = channel
    calls = []
    requests = iter(
        [
            "creation1",
            "request01",
            "request02",
            "creation2",
            "request03",
            "creation3",
            "request04",
        ]
    )
    monkeypatch.setattr(
        "xangi_stopwatch.conversation.uuid.uuid4",
        lambda: SimpleNamespace(hex=next(requests)),
    )

    def request(url, body, *, timeout=None):
        path = url.removeprefix(service.host_url)
        payload = json.loads(body) if body else None
        calls.append((path, payload))
        if path == "/api/agents":
            response = {"agents": [{"id": "fumika", "workChannel": work_channel}]}
        elif path == "/api/sessions":
            if "requestId" in payload:
                response = {"sessionId": "worker:linked" + payload["requestId"][-1]}
            else:
                assert payload == {"agentId": "fumika"}
                response = {"sessionId": "web"}
        elif path == "/api/chat":
            assert payload == {"appSessionId": "web", "message": "Webへ"}
            return io.BytesIO(b'event: done\ndata: {"response":"web reply"}\n\n')
        elif path.endswith("?limit=1"):
            response = {
                "linkedChannel": True,
                "platform": platform,
                "petAgentId": "fumika",
            }
        elif path.endswith("/turns"):
            response = {
                "turn": {"state": "accepted", "delivery": "none", "updatedAt": "now"}
            }
        else:
            assert "/turn-requests/request0" in path
            assert "after=%5B%22accepted%22%2C%22none%22%2C%22now%22%5D" in path
            response = {
                "turn": {
                    "state": "completed",
                    "delivery": "delivered",
                    "result": "文香です。こんばんは",
                }
            }
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(service, "request", request)
    assert list(service.reply_chunks("最初")) == ["文香です。", "こんばんは"]
    assert list(service.reply_chunks("続き")) == ["文香です。", "こんばんは"]
    service.reset_session()
    assert list(service.reply_chunks("新規")) == ["文香です。", "こんばんは"]
    work_channel = renamed
    assert list(service.reply_chunks("チャンネル変更")) == ["文香です。", "こんばんは"]
    work_channel = None
    assert list(service.reply_chunks("Webへ")) == ["web reply"]
    creations = [
        payload
        for path, payload in calls
        if path == "/api/sessions" and payload.get("mode") == "linked"
    ]
    assert creations == [
        {
            "mode": "linked",
            "agentId": "fumika",
            "expectedAgentId": "fumika",
            "expectedChannel": destination,
            "message": message,
            "requestId": creation,
        }
        for message, creation, destination in (
            ("最初", "creation1", channel),
            ("新規", "creation2", channel),
            ("チャンネル変更", "creation3", renamed),
        )
    ]
    assert [(path, payload) for path, payload in calls if path.endswith("/turns")] == [
        (
            f"/api/sessions/worker%3Alinked{session}/turns",
            {"requestId": f"request0{index}", "message": message},
        )
        for index, (session, message) in enumerate(
            [(1, "最初"), (1, "続き"), (2, "新規"), (3, "チャンネル変更")], 1
        )
    ]


@pytest.mark.parametrize(
    "work_channel",
    [{"platform": "unknown"}, {"platform": "slack", "channelId": "history"}],
)
def test_linked_conversation_does_not_send_to_unverified_agent(
    monkeypatch, work_channel
):
    service = Services({"agent_id": "fumika"}, "http://localhost:18888")

    def request(path, payload=None):
        if path == "/api/agents":
            return {"agents": [{"id": "fumika", "workChannel": work_channel}]}
        assert work_channel
        if path == "/api/sessions":
            return {"sessionId": "wrong-agent"}
        assert path == "/api/sessions/wrong-agent?limit=1"
        return {
            "linkedChannel": True,
            "platform": "slack",
            "petAgentId": "xangi:default",
        }

    monkeypatch.setattr(service, "_host_json", request)
    with pytest.raises(RuntimeError, match="作業チャンネル|担当Agent"):
        service.reply("話す")
    assert service.session_id is None


def test_linked_conversation_recovers_receipt_without_resending(monkeypatch):
    service = Services({"agent_id": "fumika"}, "http://localhost:18888")
    service.session_id = "linked"
    service.session_channel = {"platform": "discord", "channelId": "history"}
    posted = []

    def request(path, payload=None):
        if path == "/api/agents":
            return {
                "agents": [{"id": "fumika", "workChannel": service.session_channel}]
            }
        if path.endswith("?limit=1"):
            return {
                "linkedChannel": True,
                "platform": "discord",
                "petAgentId": "fumika",
            }
        if path.endswith("/turns"):
            posted.append(payload["requestId"])
            raise TimeoutError()
        assert posted == [path.rsplit("/", 1)[-1]]
        return {
            "turn": {"state": "completed", "delivery": "unknown", "result": "返答。"}
        }

    monkeypatch.setattr(service, "_host_json", request)
    chunks = service.reply_chunks("話す")
    assert next(chunks) == "返答。"
    with pytest.raises(RuntimeError, match="投稿結果を確認できません"):
        next(chunks)


def test_linked_conversation_plays_reply_after_more_than_two_minutes(monkeypatch):
    conversation, output, voice, recording = setup()
    service = Services({"agent_id": "fumika"}, "http://localhost:18888")
    service.session_id = "linked"
    service.session_channel = {"platform": "discord", "channelId": "history"}

    now = 0
    monkeypatch.setattr(
        "xangi_stopwatch.conversation.time", SimpleNamespace(monotonic=lambda: now)
    )

    def request(path, payload=None):
        nonlocal now
        if path == "/api/agents":
            return {
                "agents": [{"id": "fumika", "workChannel": service.session_channel}]
            }
        if path.endswith("?limit=1"):
            return {
                "linkedChannel": True,
                "platform": "discord",
                "petAgentId": "fumika",
            }
        if path == "/api/sessions/linked/turns":
            return {
                "turn": {"state": "accepted", "delivery": "none", "updatedAt": "start"}
            }
        assert path.startswith("/api/sessions/linked/turn-requests/")
        if not now:
            now = 125
            return {
                "turn": {"state": "running", "delivery": "none", "updatedAt": "running"}
            }
        now = 183
        return {
            "turn": {
                "state": "completed",
                "delivery": "delivered",
                "result": "文香です。",
            }
        }

    monkeypatch.setattr(service, "_host_json", request)
    monkeypatch.setattr(voice, "reply_chunks", service.reply_chunks)
    monkeypatch.setattr("xangi_stopwatch.conversation.POLL_SECONDS", 0.01)
    conversation._process(recording)
    assert conversation.error is None
    assert conversation.reply_text == "文香です。"
    assert conversation.timings["agent"] == 183
    assert output.actions.count("enqueue") == 1
