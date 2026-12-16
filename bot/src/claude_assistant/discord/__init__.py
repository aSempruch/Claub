"""The Discord connector: channels, threads, slash commands and the voice channel.

Everything that speaks Discord lives in this package; the core reaches it only
through the ``Connector`` protocol (``connector.py``). Modules here import the
``discord.py`` library as ``discord`` (absolute imports), and each other by
their full ``claude_assistant.discord.…`` name.
"""
