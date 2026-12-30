"""Meet AI assistant: the TI Assistant of the TI One Voice platform as a
meeting participant (docs/AI_ASSISTANT.md).

meeting-api owns the session lifecycle, the inviter's delegated One Voice
session (in memory only), every call to One Voice, and the chat rows. The
meetpp-agent does the listening and speaking in the LiveKit room.
"""
