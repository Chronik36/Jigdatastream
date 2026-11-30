"""Jigdatastream: local analysis of AIO bot webhooks, profiles and retailer emails."""


def download_type(real):
    """The type to send a file you save as. The Mac window (WebKit) shows anything it can display, like JSON, CSV or
    text, as a page instead of saving it, so there it goes as plain bytes; phones keep the real type so the file
    opens in the right app."""
    from .mobile import from_this_mac
    return "application/octet-stream" if from_this_mac() else real
