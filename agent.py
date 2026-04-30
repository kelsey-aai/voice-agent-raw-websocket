"""Raw WebSocket voice agent — every Voice Agent API event handled explicitly.

No abstractions. Every client and server event in the protocol is named, logged,
and explained. Use this when you want to understand the wire format completely,
or when you're embedding the Voice Agent API into a custom application that
needs full control over each event.

Run with headphones — terminal apps don't have OS-level acoustic echo
cancellation, so the mic will pick up the agent's voice and trigger barge-in.

Adds beyond the 5-minute quickstart:
  * Live partial transcripts (transcript.user.delta) printed inline
  * input.speech.started / input.speech.stopped logged
  * Tool calling demo (get_weather) with the accumulate-then-send pattern
  * Session resume on reconnect within the 30-second grace window
  * session.error code/message reporting
"""

import asyncio
import base64
import json
import os
import sys
from typing import Any

import numpy as np
import sounddevice as sd
import websockets
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.environ["ASSEMBLYAI_API_KEY"]
URL = "wss://agents.assemblyai.com/v1/ws"
SAMPLE_RATE = 24_000
BLOCKSIZE = 1200

GET_WEATHER_TOOL = {
    "type": "function",
    "name": "get_weather",
    "description": "Get the current weather for a city.",
    "parameters": {
        "type": "object",
        "properties": {
            "location": {"type": "string", "description": "City name, e.g. 'Tokyo'"}
        },
        "required": ["location"],
    },
}


def fake_get_weather(location: str) -> dict:
    """Stub — replace with a real weather API call."""
    return {"location": location, "temp_c": 22, "description": "Sunny"}


async def run_session(prev_session_id: str | None = None) -> str | None:
    """Run one WebSocket session. Returns session_id (for possible resume)."""
    loop = asyncio.get_running_loop()
    mic_queue: asyncio.Queue[bytes] = asyncio.Queue()
    session_ready = asyncio.Event()
    pending_tools: list[dict] = []
    last_session_id: str | None = None
    partial_printed: bool = False

    def mic_callback(indata, *_):
        if session_ready.is_set():
            loop.call_soon_threadsafe(mic_queue.put_nowait, bytes(indata))

    speaker = sd.OutputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16")
    speaker.start()

    headers = {"Authorization": f"Bearer {API_KEY}"}
    async with websockets.connect(URL, additional_headers=headers) as ws:
        # ── Client → Server: first message ────────────────────────────────
        # If we have a session_id from a recent disconnect (within 30s),
        # send session.resume. Otherwise send session.update with full config.
        if prev_session_id:
            print(f"[client→server] session.resume {prev_session_id}")
            await ws.send(json.dumps({
                "type": "session.resume",
                "session_id": prev_session_id,
            }))
        else:
            print("[client→server] session.update (initial config)")
            await ws.send(json.dumps({
                "type": "session.update",
                "session": {
                    "system_prompt": (
                        "You are a friendly voice assistant. Keep replies "
                        "concise. If the user asks about weather, call the "
                        "get_weather tool with the city as 'location'."
                    ),
                    "greeting": "Hi! Try asking me about the weather somewhere.",
                    "output": {"voice": "ivy"},
                    "tools": [GET_WEATHER_TOOL],
                },
            }))

        async def send_audio() -> None:
            while True:
                chunk = await mic_queue.get()
                await ws.send(json.dumps({
                    "type": "input.audio",
                    "audio": base64.b64encode(chunk).decode(),
                }))

        async def handle_events() -> None:
            nonlocal last_session_id, partial_printed
            async for raw in ws:
                event: dict[str, Any] = json.loads(raw)
                t = event["type"]

                # ── Server → Client events, in protocol order ────────────
                if t == "session.ready":
                    last_session_id = event["session_id"]
                    print(f"[server→client] session.ready ({last_session_id})")
                    print("Speak now. Press Ctrl+C to quit.\n")
                    session_ready.set()

                elif t == "session.updated":
                    print("[server→client] session.updated")

                elif t == "input.speech.started":
                    # Turn detection: VAD has decided the user is speaking.
                    print("[server→client] input.speech.started")
                    partial_printed = False

                elif t == "input.speech.stopped":
                    # Turn detection: user appears to have stopped speaking.
                    print("[server→client] input.speech.stopped")

                elif t == "transcript.user.delta":
                    # Partial transcript — overwrite a single line.
                    text = event["text"]
                    sys.stdout.write(f"\r  …  {text}    ")
                    sys.stdout.flush()
                    partial_printed = True

                elif t == "transcript.user":
                    if partial_printed:
                        sys.stdout.write("\r")  # clear partial line
                        sys.stdout.flush()
                        partial_printed = False
                    print(f"You:   {event['text']}")

                elif t == "reply.started":
                    print(f"[server→client] reply.started ({event['reply_id']})")

                elif t == "reply.audio":
                    pcm = np.frombuffer(base64.b64decode(event["data"]), dtype=np.int16)
                    speaker.write(pcm)

                elif t == "transcript.agent":
                    suffix = " (interrupted)" if event.get("interrupted") else ""
                    print(f"Agent: {event['text']}{suffix}")

                elif t == "tool.call":
                    # Accumulate, do NOT send the result yet.
                    name = event["name"]
                    args = event["arguments"]   # already a dict
                    call_id = event["call_id"]
                    print(f"[server→client] tool.call {name}({args}) id={call_id}")

                    if name == "get_weather":
                        result = fake_get_weather(args.get("location", ""))
                    else:
                        result = {"error": f"Unknown tool {name!r}"}

                    pending_tools.append({"call_id": call_id, "result": result})

                elif t == "reply.done":
                    if event.get("status") == "interrupted":
                        # Barge-in: flush playback and discard pending tools.
                        print("[server→client] reply.done (interrupted) — flushing")
                        speaker.abort()
                        speaker.start()
                        pending_tools.clear()
                    else:
                        print("[server→client] reply.done")
                        # Send any tool results accumulated during this reply.
                        for tool in pending_tools:
                            print(f"[client→server] tool.result id={tool['call_id']}")
                            await ws.send(json.dumps({
                                "type": "tool.result",
                                "call_id": tool["call_id"],
                                "result": json.dumps(tool["result"]),
                            }))
                        pending_tools.clear()

                elif t == "session.error":
                    code = event.get("code")
                    msg = event.get("message")
                    print(f"[server→client] session.error {code}: {msg}",
                          file=sys.stderr)
                    if code in ("session_not_found", "session_forbidden",
                                "session_expired"):
                        # Resume failed — start fresh next time.
                        last_session_id = None

        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                blocksize=BLOCKSIZE, callback=mic_callback):
                await asyncio.gather(send_audio(), handle_events())
        finally:
            speaker.stop()

    return last_session_id


async def main() -> None:
    """Top-level loop with automatic resume-on-reconnect within 30s."""
    session_id: str | None = None
    while True:
        try:
            session_id = await run_session(session_id)
        except websockets.ConnectionClosed as e:
            print(f"\n[connection] closed code={e.code}; "
                  f"will attempt resume of {session_id} on reconnect")
            await asyncio.sleep(1)
        except KeyboardInterrupt:
            break


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nDisconnected.")
