"""Opening a link from text BelfrySCAD did not write: a doc comment, an AI
reply, a fetched release note. Only http and https reach the system: any
other scheme (file:, a custom app handler, smb:) would hand untrusted text
to whatever program claims it."""

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

WEB_SCHEMES = ("http", "https")


def open_web_link(url: QUrl) -> bool:
    """Open `url` in the browser if it is a web link; say whether it was."""
    if url.scheme().lower() not in WEB_SCHEMES:
        return False
    return QDesktopServices.openUrl(url)


def open_links_in_browser(view) -> None:
    """Make a QTextBrowser send web links to the browser and ignore the rest,
    rather than setOpenExternalLinks(True), which opens any scheme."""
    view.setOpenLinks(False)
    view.setOpenExternalLinks(False)
    view.anchorClicked.connect(open_web_link)
