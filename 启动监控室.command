#!/bin/bash
cd "$(dirname "$0")"
( sleep 1.2; open "http://127.0.0.1:8787" ) &
python3 douyin_live_helper.py
