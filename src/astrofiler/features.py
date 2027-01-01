"""Optional processing features, asked about by the processing code and screens."""

#: Automatic stacking waits for the cameras to go idle, which AstroFiler (no capture) cannot know.
_UNAVAILABLE = {"auto_stack"}


def is_enabled(name: str) -> bool:
    return name not in _UNAVAILABLE
