# Raw WebSocket voice agent with AssemblyAI's Voice Agent API

The bare protocol — every event named, every state transition logged, no SDK in between you and the wire. This tutorial is what to build when you want to understand exactly what the Voice Agent API does, or when you're embedding the agent into a custom application that needs full control over each event.

It's the same Voice Agent API as the [5-minute quickstart](../5min-quickstart/) — one WebSocket, one API key, speech in, speech out — but here every protocol event has its own handler with a comment explaining what it means and when to act on it. Tool calling, session resume, partial transcripts, and barge-in are all wired up explicitly so you can see them happen.

## What "raw" means here

| | 5-minute quickstart | Raw WebSocket (this tutorial) |
|---|---|---|
| Lines of Python | ~80 | ~210 |
| Events handled | 6 | All 13 (every server event named) |
| Partial transcripts (`transcript.user.delta`) | ❌ | ✅ live, overwriting line |
| Tool calling | ❌ | ✅ `get_weather` with accumulate-then-send |
| Session resume on reconnect | ❌ | ✅ within the 30 s grace window |
| Speech start/stop logging | ❌ | ✅ |
| Error code handling | minimal | ✅ classifies all error codes |

If you want the fastest path to a working agent, start with the [5-minute quickstart](../5min-quickstart/). If you want to ship the Voice Agent API into a real product, build on this one — every edge case the protocol expresses is already in here.

## Architecture

```
Microphone (sounddevice, 24 kHz PCM16)
    │
    │  ┌──── client → server ────┐
    │  │  session.update         │  config (1st message)
    │  │  session.resume         │  reconnect within 30s
    │  │  input.audio            │  base64 PCM16 chunks
    │  │  tool.result            │  send on next reply.done
    │  └────────────────────────┘
    ▼
wss://agents.assemblyai.com/v1/ws
    ▲
    │  ┌──── server → client ────┐
    │  │  session.ready          │  save session_id
    │  │  session.updated        │
    │  │  input.speech.started   │
    │  │  input.speech.stopped   │
    │  │  transcript.user.delta  │  partial — live transcript
    │  │  transcript.user        │  final user transcript
    │  │  reply.started          │
    │  │  reply.audio            │  base64 PCM16 chunks
    │  │  transcript.agent       │  full agent transcript
    │  │  reply.done             │  status: "interrupted" on barge-in
    │  │  tool.call              │  arguments is a dict
    │  │  session.error          │  code + message
    │  └────────────────────────┘
Speakers (sounddevice, 24 kHz PCM16)
```

## Prerequisites

- Python 3.10+
- A microphone — **headphones strongly recommended** (terminal apps don't get OS-level echo cancellation)
- An [AssemblyAI API key](https://www.assemblyai.com/dashboard/signup) — free tier available

On macOS, install PortAudio for `sounddevice`:

```bash
brew install portaudio
```

## Quick start

```bash
git clone https://github.com/kelsey-aai/voice-agent-raw-websocket
cd voice-agent-raw-websocket

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env with your AssemblyAI API key

python agent.py
```

You'll see every event flow through the terminal as you talk:

```
[client→server] session.update (initial config)
[server→client] session.ready (sess_abc123)
Speak now. Press Ctrl+C to quit.

[server→client] input.speech.started
  …  what's the weather in tok
You:   What's the weather in Tokyo?
[server→client] reply.started (reply_xyz)
[server→client] tool.call get_weather({'location': 'Tokyo'}) id=call_abc
[server→client] reply.done
[client→server] tool.result id=call_abc
[server→client] reply.started (reply_xyz2)
Agent: It's currently 22 degrees and sunny in Tokyo.
[server→client] reply.done
```

## Every event, explained

### Client → server

#### `session.update` — first message, also re-sendable

```python
await ws.send(json.dumps({
    "type": "session.update",
    "session": {
        "system_prompt": "...",
        "greeting": "...",
        "output": {"voice": "ivy"},
        "tools": [...],
    },
}))
```

Always your first message. Configures the agent's personality, the spoken greeting, the voice, registered tools, turn detection sensitivity, and audio format. All fields are optional — re-send `session.update` mid-conversation to update any of them. `greeting` and the `output` block are immutable after the first apply.

#### `input.audio` — stream microphone audio

```python
await ws.send(json.dumps({
    "type": "input.audio",
    "audio": base64.b64encode(pcm_bytes).decode(),
}))
```

Send only after `session.ready`. ~50 ms chunks at 24 kHz PCM16 mono. The server buffers across chunks, so chunk size isn't strict.

#### `tool.result` — answer a `tool.call`

```python
await ws.send(json.dumps({
    "type": "tool.result",
    "call_id": "call_abc123",
    "result": json.dumps({"temp_c": 22}),
}))
```

The critical pattern: **accumulate `tool.result` events and only send them when you receive `reply.done`** for the turn that contained the `tool.call`. Sending early creates timing issues and the agent may not pick the result up. If the user interrupts mid-turn (`reply.done` with `status: "interrupted"`), discard the accumulated results.

#### `session.resume` — reconnect within 30 seconds

```python
await ws.send(json.dumps({
    "type": "session.resume",
    "session_id": "sess_abc123",
}))
```

If your WebSocket drops and you reconnect within 30 seconds with the previous `session_id`, the server preserves conversation context. Past 30 seconds you'll get `session_not_found` and need to start fresh.

### Server → client

| Event | Carries | What to do |
|---|---|---|
| `session.ready` | `session_id` | Save the id, start sending `input.audio` |
| `session.updated` | — | A `session.update` was applied |
| `input.speech.started` | — | VAD detected speech onset |
| `input.speech.stopped` | — | VAD detected end of speech |
| `transcript.user.delta` | `text` | Live partial — overwrite a single UI line |
| `transcript.user` | `text`, `item_id` | Final user transcript for the turn |
| `reply.started` | `reply_id` | Agent began generating |
| `reply.audio` | `data` | Base64 PCM chunk — decode and play immediately |
| `transcript.agent` | `text`, `interrupted` | Full agent transcript (trimmed if interrupted) |
| `reply.done` | optional `status` | Reply complete; on `"interrupted"`, flush the speaker buffer and discard pending tool results |
| `tool.call` | `call_id`, `name`, `arguments` | Run the tool, accumulate the result, send on next `reply.done` |
| `session.error` | `code`, `message`, `timestamp` | See error table below |

### Error codes

| Code | Recovery |
|---|---|
| `UNAUTHORIZED` | Bad/missing API key — fetch a fresh one |
| `FORBIDDEN` | Token valid but lacks permission |
| `session_not_found` / `session_forbidden` / `session_expired` | `session.resume` failed — start a fresh session |
| `agent_init_failed` / `agent_timeout` | Server-side worker issue — retry |
| `invalid_format` | Bad JSON or unknown `type` field |
| `invalid_audio` | base64 decode or PCM conversion failed |
| `invalid_value` | Bad voice or wrong field type in `session.update` |
| `immutable_field` | Tried to change `greeting` or `output` after first apply |
| `server_error` | At capacity — exponential backoff and retry |

## How the tool-calling pattern works in this repo

```python
pending_tools: list[dict] = []

if t == "tool.call":
    # 1. Accumulate — don't send a tool.result yet.
    if event["name"] == "get_weather":
        result = fake_get_weather(event["arguments"]["location"])
    pending_tools.append({"call_id": event["call_id"], "result": result})

elif t == "reply.done":
    if event.get("status") == "interrupted":
        # 2a. Barge-in: discard pending results.
        pending_tools.clear()
    else:
        # 2b. Reply finished cleanly: send all accumulated results.
        for tool in pending_tools:
            await ws.send(json.dumps({
                "type": "tool.result",
                "call_id": tool["call_id"],
                "result": json.dumps(tool["result"]),
            }))
        pending_tools.clear()
```

While the server waits for your `tool.result`, the agent speaks a transition phrase ("Let me check that for you") so the conversation doesn't go silent. You can steer that phrase by including instructions in the system prompt — e.g. `"While looking up information, say 'one moment'"`.

## How session resume works in this repo

```python
session_id: str | None = None
while True:
    try:
        session_id = await run_session(session_id)
    except websockets.ConnectionClosed:
        # Reconnect within 30s — server preserves conversation.
        await asyncio.sleep(1)
```

`run_session` returns the `session_id` it received from the most recent `session.ready`. On the next iteration, that id is passed back in as `prev_session_id` and the first message becomes `session.resume` instead of `session.update`. If the server replies `session_not_found` or `session_expired`, we clear `last_session_id` so the next loop sends a fresh `session.update` and starts a new conversation.

## Tuning the agent

Voice, system prompt, turn detection, and key terms all configure under `session.update`. See [Session configuration](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/session-configuration) for every field. The same tuning options apply to every Voice Agent API tutorial in this repo — pick the one closest to your stack and the protocol underneath stays the same.

## Common issues

**The agent keeps interrupting itself.** Mic feedback. Use headphones, or move to a [browser-based client](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/browser-integration) which gets free echo cancellation.

**Audio sounds garbled or pitched up/down.** The Voice Agent API uses 24 kHz by default. Make sure both `sd.InputStream` and `sd.OutputStream` are set to `samplerate=24000`.

**`session_not_found` immediately after reconnect.** The 30 s grace window expired or your network dropped for too long. Clear the saved `session_id` and start fresh.

**`UNAUTHORIZED` close on connect.** Your API key is missing, expired, or wrong. Grab a fresh one from the [AssemblyAI dashboard](https://www.assemblyai.com/dashboard/signup) and re-check `.env`.

The full troubleshooting guide is in the [Voice Agent API docs](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/troubleshooting).

## Related tutorials

- **Voice Agent API 5-minute quickstart** — minimal Python quickstart — the simplest version of this stack
- **Build a voice assistant app** — browser UI on top of the Voice Agent API with temporary-token auth
- **Voice agent that makes outbound calls** — Twilio outbound + Media Streams bridge with `audio/pcmu`
- **Twilio phone agent** — inbound phone calls — Twilio Media Streams + `audio/pcmu`
- **LiveKit voice agent** — Voice Agent API behind a LiveKit room for multi-user / WebRTC
- **Agora voice agent** — Voice Agent API behind an Agora RTC channel
- **Daily.co voice agent** — Voice Agent API behind a Daily room using `daily-python`
- **Node.js voice agent** — JavaScript version of the 5-minute quickstart

## FAQ

### What is AssemblyAI's Voice Agent API?

AssemblyAI's Voice Agent API is a single WebSocket endpoint that handles the entire voice agent pipeline server-side — speech-to-text, LLM reasoning, and text-to-speech — so you can build a conversational voice agent without wiring up separate STT, LLM, and TTS providers. It includes neural turn detection, barge-in, tool calling, and 30+ voices out of the box. The endpoint is `wss://agents.assemblyai.com/v1/ws`.

### How many events does the Voice Agent API protocol have?

Four client-to-server events (`session.update`, `input.audio`, `session.resume`, `tool.result`) and twelve server-to-client events (`session.ready`, `session.updated`, `input.speech.started`, `input.speech.stopped`, `transcript.user.delta`, `transcript.user`, `reply.started`, `reply.audio`, `transcript.agent`, `reply.done`, `tool.call`, `session.error`). All sixteen are documented in the [events reference](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/events-reference) and handled explicitly in this tutorial's `agent.py`.

### When should I send a `tool.result` to the Voice Agent API?

Always wait until you receive `reply.done` for the turn that contained the `tool.call` — never immediately. Sending early creates timing issues. The recommended pattern is to accumulate tool results in a list as `tool.call` events arrive, then send them all in the `reply.done` handler. If `reply.done` arrives with `status: "interrupted"`, discard the pending results.

### How does session resume work?

Sessions are preserved for 30 seconds after every disconnection. Reconnect within that window with `{"type": "session.resume", "session_id": "<id>"}` as your first message — the server keeps the conversation context, so the agent remembers what was said. Past 30 seconds, you'll get `session_not_found` and need to send a fresh `session.update`. Each new WebSocket connection needs its own auth: API key (server-side) or a fresh temporary token (browser).

### Can I show live partial transcripts to the user?

Yes — that's what `transcript.user.delta` is for. The server emits a `transcript.user.delta` event with the rolling partial transcript every few hundred milliseconds while the user is speaking, then a final `transcript.user` event when the turn ends. In a UI, overwrite a single line on each delta and commit it when the final arrives.

### What happens if the user interrupts the agent?

The server stops generating, emits `reply.done` with `status: "interrupted"`, and emits `transcript.agent` with `interrupted: true` and the `text` trimmed to what the agent actually finished saying before the interruption. Your client must flush its audio output buffer (so stale TTS doesn't keep playing after the user has spoken over it) and discard any pending tool results. In Python with `sounddevice`, that's `speaker.abort(); speaker.start()`.

### How do I authenticate to the Voice Agent API?

For server-side connections (Python, Node, Go), pass your API key as a Bearer token in the `Authorization` header during the WebSocket upgrade: `Authorization: Bearer YOUR_API_KEY`. For browser apps, generate a short-lived [temporary token](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/browser-integration) on your server and pass it as a `?token=` query parameter — each token is single-use.

## Resources

- [Voice Agent API overview](https://www.assemblyai.com/docs/voice-agents/voice-agent-api)
- [Events reference](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/events-reference) — every event payload in detail
- [Session configuration](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/session-configuration)
- [Audio format](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/audio-format)
- [Tool calling](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/tool-calling)
- [Browser integration](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/browser-integration)
- [Voices catalog](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/voices)
- [Troubleshooting](https://www.assemblyai.com/docs/voice-agents/voice-agent-api/troubleshooting)

---

<div class="blog-cta_component">
  <div class="blog-cta_title">Build your first voice agent today</div>
  <div class="blog-cta_rt w-richtext">
    <p>Sign up for a free AssemblyAI account and connect to the Voice Agent API directly — no SDK required. The full protocol is one WebSocket.</p>
  </div>
  <a href="https://www.assemblyai.com/dashboard/signup" class="button w-button">Start building</a>
</div>

<div class="blog-cta_component">
  <div class="blog-cta_title">Read every event in the protocol</div>
  <div class="blog-cta_rt w-richtext">
    <p>The Voice Agent API events reference documents every client and server event, every field, and every error code.</p>
  </div>
  <a href="https://www.assemblyai.com/docs/voice-agents/voice-agent-api/events-reference" class="button w-button">Open events reference</a>
</div>
