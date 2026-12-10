# !/usr/bin/python
# coding=utf-8
"""Audio clips mixed for the Time Slider's one slot, ffmpeg conversion, timeline-keyed events.

- ``AudioUtils``: the facade, over each track's ``TrackEvent`` list.
- ``Compositor``: the DG audio nodes derived from the keyed events; ``Nodes``: their primitives.
- ``Batch``: one undo chunk, with the changed tracks buffered.
- ``AudioSegment``: the segments the sequencer and the manifest read.
- ``Migrate``: a scene of the old single-enum carriers moved to tracks.
- :mod:`.audio_clips`: the scene-wide event manager.
"""
