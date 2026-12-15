# Deep Dive

**Talk to your Mac and it does the clicking.** Tap ⌃Space and say what you want: "open Notes and write a note saying call Mum at six", "search for flights to Tokyo", "turn off Bluetooth". Deep Dive listens hands-free, starts before you finish your sentence, shows where it will act, and asks before anything it cannot undo.

It works with the model you choose (OpenAI, Anthropic, Google Gemini, OpenRouter, or one running on your own machine). Your keys stay in your Keychain.

## What it does

- **Hands-free voice.** Tap ⌃Space once and talk. It tells requests apart from talk that isn't for it, waits when you trail off ("okay, can you... um, turn off Bluetooth"), and stops listening when you tap again. Hold ⌃Space instead for push to talk.
- **Starts early.** "Open Notes" runs on the words it has heard so far, and longer requests are planned while it confirms you have finished.
- **Change your mind mid-task.** "Actually, make that Tokyo" redirects the task, even one that just finished. "Stop", or Esc twice, stops everything. Touching the mouse or keyboard pauses it.
- **Asks only when it matters.** Sending, deleting, paying and entering passwords wait for a confirmation with a short countdown. Opening, typing, selecting and searching just run.
- **Quick paths.** Opening an app or searching the web needs no model at all; a search goes straight to the results page.
- **Shows its work.** An overlay marks where it is about to click and what it heard.
- **Keeps going when a model is down.** Speech recognition is spread across several models, and quick checks fall back to another vendor when one fails.

## Quick start

macOS 14 or later, the Command Line Tools (`xcode-select --install`) and Python 3.11+ or [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/pravinth24/computer-use && cd computer-use
make app                        # Python brain in .venv + DeepDive.app
open app/build/DeepDive.app
```

Onboarding asks for Screen Recording, Accessibility and the microphone, lets you pick a model and paste its key, then does a dry run that shows where it would act without clicking. No key yet? Pick **Demo**, a scripted model that needs no network.

From the terminal only:

```bash
make demo                       # scripted dry run, no key needed
make doctor                     # what is missing, and how to fix it
```

## How it works

```mermaid
flowchart LR
    V[Microphone<br/>hands-free or push to talk] --> H[Listener<br/>speech end, partial transcripts,<br/>is it for me? is it finished?]
    H --> P[Planner model<br/>one command per line]
    S[Screen stream<br/>change-gated] --> P
    P -->|each line as written| G[Safety gate<br/>rules, risk, confirmation]
    G --> E[Executor<br/>mouse and keyboard]
    E --> M[Your Mac]
    M -->|fresh frames| S
```

Two parts talk over a documented WebSocket protocol (`protocol/`):

| Part | Where | What |
|---|---|---|
| Brain | `src/deepdive/` (Python) | Listening (`server/hearing.py`), planning (`brain/`), safety gate (`safety/`), model providers (`providers/`), quick commands (`instant.py`) |
| Mac app | `app/` (Swift) | Menu bar app, hotkey, microphone, screen capture, overlay, the executor that moves the mouse and types |

## Testing

```bash
make test-brain                 # Python tests
make test-macos                 # Swift tests (on a Mac)
```

`sim/` drives the real brain end to end without a Mac: a virtual Linux desktop with stand-in Notes, Mail, Music, Settings and a browser, a client that speaks the app's protocol, and spoken requests streamed as a microphone. Each scenario checks the end state, and the timings are reported from the moment you stop speaking.

```bash
python -m sim.run --label mine --talk handsfree --config sim/deepdive.toml -n 2
python -m sim.run --label demo --only open-app,redirect --record demo.mp4 && python -m sim.video demo.mp4 demo-captioned.mp4
```

It needs Xvfb, openbox, xdotool, Chrome for Testing, an OpenRouter key for the models and an OpenAI key for the voices.

## More

- [Using Deep Dive](docs/usage.md): command line, Live mode, the Mac app, MCP, models, the command grammar, FAQ
- [Privacy and safety](docs/privacy-and-safety.md): what leaves your Mac, and what the safety gate does
- [Contributing](CONTRIBUTING.md) and [security](SECURITY.md)

## Credits

Deep Dive started as a fork of [Freefall](https://github.com/walidboulanouar/freefall), whose contributors built the brain, the Mac app, the protocol and the safety gate this project rests on. Deep Dive adds hands-free listening, early start and redirects, the quick search path, a lighter confirmation policy, model fallbacks and the `sim/` test harness. Thank you to the Freefall authors.

## License

MIT. See [LICENSE](LICENSE), which keeps the Freefall copyright notice alongside Deep Dive's.
