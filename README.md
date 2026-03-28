# Xiaomi Unlock Timer

CLI tool for timing Xiaomi bootloader unlock requests as close as possible to the Beijing midnight approval window.

## What It Does

- checks unlock/account status before starting
- synchronizes local time with multiple NTP servers
- samples network latency near the target window
- calculates a narrow three-shot bracket around midnight
- pre-warms the request path and falls back to serialized retries when needed

## Requirements

- Python 3.13+
- one valid Xiaomi service token in `token.txt`

## Installation

Using `uv`:

```bash
uv sync
```

Using `pip`:

```bash
pip install -r requirements.txt
```

## Getting The Token

1. Optionally install a cookie viewer/editor extension.
   Edge: https://microsoftedge.microsoft.com/addons/detail/cookieeditor/neaplmfkghagebokkhpjpoebhdledlfi
   Brave: https://chromewebstore.google.com/detail/cookie-editor/ookdjilphngeeeghgngjabigmpepanpl
2. Log in with your Mi Account on one of these pages:
   `https://c.mi.com/global/`
   `https://new.c.mi.com/global/`
   Note: the Mi Account should be at least 30 days old.
3. Get the token value.
   If you installed an extension, copy the value of `new_bbs_serviceToken`.
   If you do not use an extension, paste this code into the browser URL bar.
   `new_bbs_serviceToken` and `popRunToken` can both be used for this script; the steps above just expose them in different ways.

```javascript
javascript:(function(){var token=document.cookie.match(/popRunToken=([^;]+)/);if(token){prompt("Copy the token:", token[1]);}else{alert("Token not found");}})()
```

4. Put the token into `token.txt` as a single non-empty line. Replace the placeholder that ships with this repository.

## Usage

Run with `uv`:

```bash
uv run python Script.py
```

Run with `pip`/regular Python:

```bash
python Script.py
```

## Files

- `Script.py`: CLI wrapper
- `xiaomi_unlock_timer/`: application package
- `token.txt`: single-line token source
- `requirements.txt`: dependency list for `pip` users
- `pyproject.toml`: project metadata and dependency source of truth

## Important Notes

- The script uses Beijing time (`Asia/Shanghai`) as the execution reference.
- Offset calculation is heuristic and should be validated with real runs on your network.
- Whatever message the script returns, keep the Mi Account linked in developer settings.
- If linking the account fails, try this sequence: log out of the Mi Account, restart the phone, log back in, then open `Settings > Advanced Settings > For Developers > Mi Unlock Status > Link Account to Device`.
- This public repository intentionally does not include sensitive/local artifacts such as real tokens, runtime logs, or private task notes.

## Disclaimer

This project and parts of its workflow/tutorial were inspired by the XDA Forums thread below:
https://xdaforums.com/t/how-to-unlock-bootloader-on-xiaomi-hyperos-all-devices-except-cn.4654009/

This repository is a personal development variant built on top of that general idea. It is not an official release from XDA Forums or the original thread author.
