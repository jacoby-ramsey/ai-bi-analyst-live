# Codex (U-M GPT Toolkit), no container

| File | What it does |
| :--- | :--- |
| `.env` | Holds `UMICH_OPENAI_API_KEY` (your key) |
| `.codex-home/config.toml` | Tells Codex to use the U-M gateway and that key |
| `run-codex.sh` | Loads the key and starts Codex with this config |

## Setup (once)

Install Codex: `brew install codex` or `npm i -g @openai/codex`.

## Use

From this folder, in Terminal:

```bash
./run-codex.sh
```

Codex asks once whether to trust the folder. Put your project files in this folder, or run the
script from anywhere by its full path; Codex works in whatever folder you're in.

## Changing the key

Edit `.env`. No rebuild needed; the next run picks it up.
