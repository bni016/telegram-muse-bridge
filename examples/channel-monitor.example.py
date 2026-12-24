#!/usr/bin/env python3
"""OPTIONAL, disabled by default: channel-post monitor example.

Set "channel_post_chat_ids": [<your channel id>] in config.json and the
daemon queues each channel post as a kind="channel_post" request.
Text replies to those requests are suppressed (silent workflows);
worker "actions" such as edit_caption still run. Example reply:

  {"actions": [{"type": "edit_caption", "message_id": 123,
                "caption": "#Example\n00:00 @yourchannel | *"}]}

Genre/caption rules are yours to define in your worker prompt; this
repo ships no channel ids, signatures, caches, or genre data.
"""
