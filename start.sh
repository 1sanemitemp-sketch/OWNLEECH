#!/bin/bash
# Update the code from GitHub (never fails), then start the bot. /restart runs this file again.
python update.py
exec python bot.py
