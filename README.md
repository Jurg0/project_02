# termin-watch

Checks a [cleverQ](https://www.cleverq.de/) appointment page periodically and notifies you when
appointments become bookable. Read-only: it never reserves or books anything.

Default page: Gesundheitsamt Strausberg (Einschulungsuntersuchung). Use `--url` for another cleverQ page.

## Requirements

Python 3.8+, standard library only. macOS or Linux.

## Usage

```bash
python3 termin_watch.py                        # check every 10 minutes
python3 termin_watch.py --service "Bereich 2"  # only one area
python3 termin_watch.py --ntfy TOPIC           # also push to your phone
python3 termin_watch.py --open                 # open the booking page on a hit
python3 termin_watch.py --once                 # single check: exit 0 = found, 1 = none, 2 = error
python3 termin_watch.py --test-notify          # test the notifications
```

`--interval MINUTES` changes the pace (minimum 2). `--help` lists everything.

## Notifications

- **Desktop:** always. macOS uses `osascript`; Linux uses `notify-send`
  (`sudo apt install libnotify-bin` if missing) and needs a graphical session.
- **Phone:** install the [ntfy](https://ntfy.sh/) app, subscribe to a topic, pass the same name
  with `--ntfy` or `NTFY_TOPIC`. Anyone who knows the topic can read it, so use a long random
  name and keep it out of the repo.

You are notified when new days appear, not on every check.

## How it works

No browser. It makes the requests the page itself makes: load the page for a session, then
query the JSON API for available days and time slots. The server issues no session to clients
it classifies as bots (`curl`, headless Chrome); the script identifies itself as a script and
reports it if it gets refused.
