# agy-eink

Minimal high-contrast web UI for the Antigravity CLI (`agy`), built for E-ink screens (Boox Palma 3, Boox Go 10.3).

## Usage

1. Start the local bridge in Termux:

```bash
python3 ~/agy-eink/bridge.py
```

2. Open the hosted UI in your browser:

https://tabletmatt100.github.io/agy-eink/

(Or open `http://127.0.0.1:8765/` directly if offline.)

## Notes

- Zero dependencies: `bridge.py` uses only the Python 3 standard library.
- Streams `agy --output-format stream-json` over Server-Sent Events and batches DOM updates to minimize E-ink refresh flicker.
- Keeps your conversation ID in `localStorage` so follow-up prompts continue the same `agy` session until you tap **New**.
