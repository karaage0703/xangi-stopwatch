"""Button-operated voice conversation without a browser session.

Only completed, explicitly submitted recordings are sent to STT. Network work
runs separately from the ownership heartbeat; stop/disconnect suppresses replies.
"""

import base64
import contextlib
import io
import json
import logging
import os
import queue
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from http.client import HTTPException

from .pets import workspace_pet_update

MIC_RATE = 16_000
MIC_MAX_BYTES = MIC_RATE * 2 * 30
MIC_READ_BYTES = 1024
MIC_READ_MAX_BYTES = 16384
MIC_BASE64_MAX_BYTES = 32768
POLL_SECONDS = 0.5
SERVICE_TIMEOUT_SECONDS = 120
MAX_SERVICE_BYTES = 4_000_000
TTS_CHUNK_CHARS = 80
PET_REFRESH_SECONDS = 15


def wav_from_pcm(pcm):
    if not pcm or len(pcm) > MIC_MAX_BYTES or len(pcm) % 2:
        raise ValueError("invalid microphone PCM")
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(MIC_RATE)
        wav.writeframes(pcm)
    return data.getvalue()


class Services:
    def __init__(self, config, host_url):
        self.host_url = host_url.rstrip("/")
        self.voice_url = config.get("voice_url", "http://127.0.0.1:4174").rstrip("/")
        for url in (self.host_url, self.voice_url):
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError("invalid conversation service URL")
        self.agent_id = config.get("agent_id")
        self.provider = config.get("provider", "voicevox")
        if self.provider not in ("voicevox", "piper"):
            raise ValueError("provider must be voicevox or piper")
        self.language = config.get("language", "ja-JP")
        self.speaker = config.get("speaker", 1)
        self.image_config = config
        self.session_id = None
        self.session_channel = None
        self.session_revision = 0
        self.session_lock = threading.Lock()

    def reset_session(self):
        with self.session_lock:
            self.session_revision += 1
            self.session_id = None
            self.session_channel = None

    def face_images(self):
        from .faces import load_faces

        return load_faces(self, self.image_config)

    def request(
        self,
        url,
        body,
        content_type="application/json",
        *,
        timeout=SERVICE_TIMEOUT_SECONDS,
    ):
        headers = {"Content-Type": content_type}
        token = os.environ.get("XANGI_TOKEN", "")
        if token and url.startswith(self.host_url + "/"):
            headers["Authorization"] = f"Bearer {token}"
        return urllib.request.urlopen(
            urllib.request.Request(url, data=body, headers=headers),
            timeout=timeout,
        )

    def json(self, path, payload):
        with self.request(
            self.host_url + path, json.dumps(payload).encode()
        ) as response:
            return json.loads(response.read(MAX_SERVICE_BYTES))

    def transcribe(self, wav):
        with self.request(
            self.voice_url
            + "/stt?"
            + urllib.parse.urlencode({"language": self.language}),
            wav,
            "audio/wav",
        ) as response:
            result = json.loads(response.read(MAX_SERVICE_BYTES))
        return str(result.get("text", "")).strip()

    def _host_json(self, path, payload=None, *, timeout=15):
        body = None if payload is None else json.dumps(payload).encode()
        try:
            with self.request(self.host_url + path, body, timeout=timeout) as response:
                return json.loads(response.read(MAX_SERVICE_BYTES))
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    error = json.loads(exc.read(8192)).get("error")
                except (OSError, ValueError, AttributeError):
                    error = None
                raise RuntimeError(error or f"xangi: HTTP {exc.code}") from exc

    def _agent_channel(self):
        if not self.agent_id:
            return None
        agents = self._host_json("/api/agents")["agents"]
        agent = next((a for a in agents if a["id"] == self.agent_id), None)
        if agent is None:
            raise RuntimeError("選択したAgentがxangiに見つかりません")
        channel = agent.get("workChannel")
        if channel is None:
            return None
        if (
            not isinstance(channel, dict)
            or channel.get("platform") not in ("discord", "slack")
            or not isinstance(channel.get("channelId"), str)
            or not channel["channelId"]
        ):
            raise RuntimeError("xangiの作業チャンネル設定を確認できません")
        return {"platform": channel["platform"], "channelId": channel["channelId"]}

    def _linked_updates(self, text, check_active, session_id, revision, channel):
        if not session_id:
            check_active()
            session_id = self._host_json(
                "/api/sessions",
                {
                    "mode": "linked",
                    "agentId": self.agent_id,
                    "expectedAgentId": self.agent_id,
                    "expectedChannel": channel,
                    "message": text,
                    "requestId": uuid.uuid4().hex,
                },
            )["sessionId"]
        base = "/api/sessions/" + urllib.parse.quote(session_id, safe="")
        detail = self._host_json(base + "?limit=1")
        if detail.get("lifecycle") == "closed":
            with self.session_lock:
                if self.session_revision == revision and self.session_id == session_id:
                    self.session_id = None
            raise RuntimeError(
                "連携会話が終了しました。次の録音で新しい会話を開始します"
            )
        if not (
            detail.get("linkedChannel")
            and detail.get("platform") == channel["platform"]
            and detail.get("petAgentId") == self.agent_id
        ):
            raise RuntimeError("連携会話の担当Agentを確認できません")
        check_active()
        with self.session_lock:
            if self.session_revision != revision:
                raise RuntimeError("conversation cancelled")
            self.session_id = session_id
        request_id = uuid.uuid4().hex
        receipt = f"{base}/turn-requests/{request_id}"
        check_active()
        try:
            turn = self._host_json(
                base + "/turns", {"requestId": request_id, "message": text}
            )["turn"]
        except (OSError, HTTPException, RuntimeError, ValueError) as error:
            status = getattr(error.__cause__, "code", 0)
            if 400 <= status < 500:
                raise
            # The server may have accepted the input before the connection failed.
            # Check its receipt without posting it a second time.
            check_active()
            try:
                turn = self._host_json(receipt)["turn"]
            except (OSError, HTTPException, RuntimeError, ValueError) as lookup_error:
                raise RuntimeError(
                    "連携会話の受付を確認できません。作業チャンネルの会話を確認してください"
                ) from lookup_error
        # xangi owns the turn lifetime. Each receipt request has its own timeout,
        # and stopping on the device cancels the wait at the next check.
        while turn["state"] in ("accepted", "running") or turn["delivery"] in (
            "pending",
            "sending",
        ):
            check_active()
            version = json.dumps(
                [turn["state"], turn["delivery"], turn["updatedAt"]],
                separators=(",", ":"),
            )
            query = urllib.parse.urlencode({"after": version})
            turn = self._host_json(f"{receipt}?{query}")["turn"]
        check_active()
        if turn["state"] != "completed":
            raise RuntimeError(turn.get("error") or "連携会話が中断されました")
        yield "done", turn.get("result") or ""
        if turn["delivery"] in ("failed", "unknown"):
            raise RuntimeError(
                turn.get("deliveryError")
                or "作業チャンネルへの投稿結果を確認できません"
            )

    def _web_updates(self, text, check_active, session_id, revision):
        if not session_id:
            payload = (
                {"agentId": self.agent_id}
                if self.agent_id
                else {"workspaceId": "default"}
            )
            created_id = self.json("/api/sessions", payload)["sessionId"]
            with self.session_lock:
                if self.session_revision != revision:
                    raise RuntimeError("conversation cancelled")
                if not self.session_id:
                    self.session_id = created_id
                session_id = self.session_id
        check_active()
        body = json.dumps({"appSessionId": session_id, "message": text}).encode()
        try:
            response = self.request(self.host_url + "/api/chat", body)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                with contextlib.suppress(OSError, ValueError), exc:
                    error = json.loads(exc.read(1024))
                    if (
                        isinstance(error, dict)
                        and error.get("error") == f"Session {session_id} not found"
                    ):
                        with self.session_lock:
                            if (
                                self.session_revision == revision
                                and self.session_id == session_id
                            ):
                                # The next recording starts a new conversation.
                                self.session_id = None
            raise
        event = ""
        with response:
            for raw in response:
                check_active()
                line = raw.decode("utf-8").strip()
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:])
                    if event == "error":
                        raise RuntimeError(
                            str(data.get("message", "conversation failed"))
                        )
                    if event in ("text", "done"):
                        yield (
                            event,
                            str(
                                data.get(
                                    "fullText" if event == "text" else "response", ""
                                )
                            ),
                        )
                        if event == "done":
                            return

    def reply_chunks(self, text, *, check_active=lambda: None):
        with self.session_lock:
            revision = self.session_revision
        check_active()
        channel = self._agent_channel()
        check_active()
        with self.session_lock:
            if self.session_revision != revision:
                raise RuntimeError("conversation cancelled")
            if self.session_channel != channel:
                self.session_id = None
                self.session_channel = channel
            session_id = self.session_id
        updates = (
            self._linked_updates(text, check_active, session_id, revision, channel)
            if channel is not None
            else self._web_updates(text, check_active, session_id, revision)
        )
        streamed = ""
        emitted = ""
        finished = False
        with contextlib.closing(updates):
            for event, full in updates:
                finished |= event == "done"
                if not full:
                    continue
                if event == "done" and streamed.endswith(full):
                    # The final answer can omit commentary from the stream.
                    # Keep the spoken prefix within the answer, even when
                    # its final chunk has not been synthesized yet.
                    emitted = emitted[len(streamed) - len(full) :]
                elif not full.startswith(emitted):
                    if event == "done" and emitted.endswith(full):
                        continue
                    # Removing an internal suggestion block can also
                    # remove newlines that were never sent to TTS.
                    spoken = emitted.rstrip()
                    emitted = spoken if full.startswith(spoken) else ""
                if event == "text":
                    streamed = full
                pending = full[len(emitted) :]
                while pending:
                    boundary = re.search(r"[。！？!?\n]", pending)
                    length = (
                        min(boundary.end(), TTS_CHUNK_CHARS)
                        if boundary
                        else TTS_CHUNK_CHARS
                    )
                    if (
                        not boundary
                        and len(pending) < TTS_CHUNK_CHARS
                        and event != "done"
                    ):
                        break
                    if length == TTS_CHUNK_CHARS:
                        # Prefer a phrase boundary over cutting a word at
                        # the hard limit. Keep latency and payload bounded.
                        pauses = list(re.finditer(r"[、，,；;\s]", pending[:length]))
                        if pauses and pauses[-1].end() >= TTS_CHUNK_CHARS // 2:
                            length = pauses[-1].end()
                    chunk, pending = pending[:length], pending[length:]
                    emitted += chunk
                    if chunk.strip():
                        yield chunk.strip()
        if not finished:
            raise RuntimeError("conversation ended without a reply")

    def reply(self, text):
        return "".join(self.reply_chunks(text))

    def synthesize(self, text):
        with self.request(
            self.voice_url + "/tts",
            json.dumps(
                {
                    "text": text,
                    "provider": self.provider,
                    "language": self.language,
                    "speaker": self.speaker,
                }
            ).encode(),
        ) as response:
            data = response.read(MAX_SERVICE_BYTES + 1)
        if len(data) > MAX_SERVICE_BYTES:
            raise ValueError("TTS response too large")
        return data


class Conversation:
    def __init__(self, output, services):
        self.output = output
        self.transport = output.transport
        self.services = services
        self.owner = str(uuid.uuid4())
        self.on_next_character = None
        self.closed = threading.Event()
        self.cancelled = threading.Event()
        self.busy = False
        self.generation = -1
        self.state = "connecting"
        self.error = None
        self.caption_supported = False
        self.caption_index_supported = False
        self.sentence_index = 0
        self.thread = None
        self.timings = {}
        self.transcript = ""
        self.reply_text = ""
        self.pet_url = None
        self.next_pet_refresh = 0
        self.pet_fetch = None
        self.pet_waiting = False

    def call(self, action, **payload):
        return self.output.request(action, {"owner": self.owner, **payload})

    def caption(self, role, text, duration=None):
        if self.caption_supported:
            clean = " ".join(text.split())[:1000]
            if duration is not None:
                pages = max(1, (len(clean) + 23) // 24)
                interval = max(500, int(duration * 1000 / pages))
                self.transport.request(f"CAPTION_MS:{interval}")
            if role == "A" and self.caption_index_supported:
                self.sentence_index += 1
                self.transport.request(f"CAPTION_INDEX:{self.sentence_index}")
            self.transport.request(f"CAPTION:{role}:{clean}")

    def start(self):
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def _refresh_pet(self):
        if self.pet_fetch is None:
            now = time.monotonic()
            if now < self.next_pet_refresh:
                return
            self.next_pet_refresh = now + PET_REFRESH_SECONDS
            result = queue.SimpleQueue()
            self.pet_fetch = result
            previous_url = self.pet_url

            def fetch():
                try:
                    result.put(workspace_pet_update(self.services, previous_url))
                except (HTTPException, OSError, ValueError):
                    result.put(None)

            threading.Thread(target=fetch, daemon=True).start()
            return
        try:
            update = self.pet_fetch.get_nowait()
        except queue.Empty:
            return
        self.pet_fetch = None
        if update is None:
            logging.getLogger(__name__).warning("StopWatch workspace pet lookup failed")
            if not self.pet_waiting:
                return
            update = (None, None)
        try:
            url, frames = update
            if frames:
                self.transport.request(f"PETIMG:{len(frames)}", frames)
            elif self.pet_waiting or (
                self.pet_url is not None and (url is None or frames == b"")
            ):
                self.transport.request("PET_CLEAR")
            self.pet_url = url
            self.pet_waiting = False
        except (OSError, ValueError, RuntimeError):
            logging.getLogger(__name__).warning(
                "StopWatch workspace pet refresh failed"
            )

    def _monitor(self):
        while not self.closed.wait(POLL_SECONDS):
            try:
                if not self.transport.is_connected:
                    self.cancelled.set()
                    self.state = "disconnected"
                    continue
                if self.generation != self.transport.generation:
                    if self.busy:
                        self.cancelled.set()
                        continue
                    self.call("acquire")
                    status = self.transport.request("STATUS")
                    if not status.get("microphone"):
                        raise RuntimeError("microphone firmware required")
                    self.caption_supported = bool(status.get("caption"))
                    self.caption_index_supported = bool(status.get("caption_index"))
                    self.transport.request("MIC_CANCEL")
                    if status.get("workspace_pets") is True:
                        self.pet_waiting = status.get("workspace_pet_wait") is True
                        self.transport.request(
                            "PET_WAIT" if self.pet_waiting else "PET_CLEAR"
                        )
                        self.pet_url = None
                        self.next_pet_refresh = 0
                        self.pet_fetch = None
                        self._refresh_pet()
                    self.call(
                        "images",
                        **self.services.face_images(),
                    )
                    if "new_conversation_pending" in status:
                        self.transport.request("CONVERSATION_NEW:enable")
                    self.transport.request("MIC_BUTTON:on")
                    self.generation = self.transport.generation
                    self.state = "idle"
                    self.error = None
                self.call("renew")
                event = getattr(self.transport, "character_next", None)
                if event is not None and event.is_set():
                    event.clear()
                    if self.on_next_character:
                        threading.Thread(
                            target=self.on_next_character, args=(self,), daemon=True
                        ).start()
                        continue
                stop_event = getattr(self.transport, "conversation_stop", None)
                if stop_event is not None and stop_event.is_set():
                    self.error = None
                    self.cancelled.set()
                    stop_event.clear()
                    self.call("stop")
                    self.transport.request("MIC_CANCEL")
                    if not self.busy:
                        self.transport.request("MIC_BUTTON:on")
                if self.transport.user_stopped:
                    self.cancelled.set()
                    self.call("stop")
                status = self.transport.request("STATUS")
                if status.get("new_conversation_pending") is True and not self.busy:
                    # Apply the reset before claiming a recording, even when both
                    # arrive in the same STATUS response.
                    self.services.reset_session()
                    self.transport.request("CONVERSATION_NEW:ack")
                    self.error = None
                if status.get("mic_recording"):
                    self.state = "recording"
                elif not self.busy and not status.get("mic_ready"):
                    self.state = "error" if self.error else "idle"
                    if status.get("workspace_pets") is True:
                        self._refresh_pet()
                if status.get("mic_ready") and not self.busy:
                    self.busy = True
                    self.cancelled.clear()
                    threading.Thread(
                        target=self._process, args=(status,), daemon=True
                    ).start()
            except Exception as exc:
                self.cancelled.set()
                self.error = str(exc)
                self.state = "error"
                self.generation = -1

    def stop_requested(self):
        event = getattr(self.transport, "conversation_stop", None)
        return self.cancelled.is_set() or (event is not None and event.is_set())

    def active(self):
        if (
            self.closed.is_set()
            or self.stop_requested()
            or self.generation != self.transport.generation
        ):
            raise RuntimeError("conversation cancelled")

    def _process(self, status):
        started = time.monotonic()
        self.timings = {}
        try:
            self.error = None
            self.transcript = ""
            self.reply_text = ""
            self.sentence_index = 0
            self.caption("U", "")
            self.state = "transcribing"
            size = status.get("mic_bytes")
            if type(size) is not int or not 0 < size <= MIC_MAX_BYTES or size % 2:
                raise ValueError("invalid recording length")
            chunk = status.get("mic_read_max", MIC_READ_BYTES)
            if type(chunk) is not int or not 1 <= chunk <= MIC_READ_MAX_BYTES:
                chunk = MIC_READ_BYTES
            encoded = status.get("mic_base64") is True
            if encoded:
                chunk = MIC_BASE64_MAX_BYTES
            pcm = bytearray()
            for offset in range(0, size, chunk):
                self.active()
                count = min(chunk, size - offset)
                if encoded:
                    part = base64.b64decode(
                        self.transport.request(f"MIC_READ_B64:{offset},{count}")["pcm"],
                        validate=True,
                    )
                else:
                    part = bytes.fromhex(
                        self.transport.request(f"MIC_READ:{offset},{count}")["pcm"]
                    )
                if len(part) != count:
                    raise ValueError("incomplete microphone read")
                pcm.extend(part)
            self.timings["transfer"] = round(time.monotonic() - started, 3)
            self.transport.request("MIC_BUTTON:off")
            self.active()
            samples = [sample[0] for sample in struct.iter_unpack("<h", pcm)]
            if sum(sample * sample for sample in samples) / len(samples) < 50**2:
                return  # Avoid STT hallucinations on silent recordings.
            stage = time.monotonic()
            text = self.services.transcribe(wav_from_pcm(pcm))
            self.timings["stt"] = round(time.monotonic() - stage, 3)
            if not text:
                return
            self.active()
            self.transcript = text
            self.caption("U", text)
            self.state = "thinking"
            with contextlib.closing(self.prepared_replies(text)) as prepared:
                for text, wav in prepared:
                    self.active()
                    self.state = "speaking"
                    with wave.open(io.BytesIO(wav)) as reader:
                        duration = reader.getnframes() / reader.getframerate()
                    job = self.call("enqueue", wav=base64.b64encode(wav).decode())
                    # Upload may take seconds; start caption paging only after
                    # the device has accepted the audio for playback.
                    self.caption("A", text, duration)
                    self.timings.setdefault(
                        "first_audio", round(time.monotonic() - started, 3)
                    )
                    while not self.closed.wait(POLL_SECONDS):
                        self.active()
                        state = self.call("status", jobId=job["id"])["job"]["state"]
                        if state == "done":
                            break
                        if state != "playing":
                            raise RuntimeError("playback stopped")

        except Exception as exc:
            if not self.stop_requested():
                self.error = str(exc)
        finally:
            self.timings["total"] = round(time.monotonic() - started, 3)
            with contextlib.suppress(Exception):
                if (
                    not self.closed.is_set()
                    and self.generation == self.transport.generation
                ):
                    self.call("stop")
                    self.caption("U", "")
                    self.transport.request("MIC_CLEAR")
                    stop_event = getattr(self.transport, "conversation_stop", None)
                    if stop_event is not None:
                        if stop_event.is_set():
                            self.cancelled.set()
                        stop_event.clear()
                    self.transport.request("MIC_BUTTON:on")
            if self.stop_requested():
                self.error = None
            self.busy = False
            self.state = "error" if self.error else "idle"

    def prepared_replies(self, prompt):
        """Bounded synthesis ahead of playback; cancelled workers never send audio."""
        ready = queue.Queue(maxsize=2)
        stopped = threading.Event()

        def put(item):
            while not stopped.is_set():
                self.active()
                try:
                    ready.put(item, timeout=POLL_SECONDS)
                    return
                except queue.Full:
                    pass

        def check_active():
            self.active()
            if stopped.is_set():
                raise RuntimeError("conversation cancelled")

        def prepare():
            chunks = None
            try:
                chunks = self.services.reply_chunks(prompt, check_active=check_active)
                while not stopped.is_set():
                    self.active()
                    stage = time.monotonic()
                    try:
                        text = next(chunks)
                    except StopIteration:
                        break
                    self.active()
                    if stopped.is_set():
                        break
                    self.timings["agent"] = round(
                        self.timings.get("agent", 0) + time.monotonic() - stage, 3
                    )
                    self.reply_text += text
                    stage = time.monotonic()
                    wav = self.services.synthesize(text)
                    self.active()
                    if stopped.is_set():
                        break
                    self.timings["tts"] = round(
                        self.timings.get("tts", 0) + time.monotonic() - stage, 3
                    )
                    put((text, wav))
                put(None)
            except Exception as exc:
                with contextlib.suppress(Exception):
                    put(exc)
            finally:
                if chunks is not None:
                    chunks.close()

        threading.Thread(target=prepare, daemon=True).start()
        try:
            while True:
                self.active()
                try:
                    item = ready.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    continue
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            stopped.set()

    def close(self):
        self.closed.set()
        self.cancelled.set()
        if self.thread:
            self.thread.join()
        with contextlib.suppress(Exception):
            self.transport.request("MIC_BUTTON:off")
            self.call("release")
