"""Hooks the shared screens call for in-app help, which AstroFiler does not have (see the wiki)."""


def tag_help_screen(widget, screen_id: str) -> None:
    widget.setProperty("helpScreen", screen_id)


def add_title_buttons(*args, **kwargs) -> None:
    return None
