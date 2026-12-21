"""Links from text BelfrySCAD did not write open only if they are web links."""

from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QTextBrowser

from belfryscad.window import web_links


def test_only_web_links_reach_the_system(monkeypatch):
    opened = []
    monkeypatch.setattr(web_links.QDesktopServices, "openUrl", lambda u: opened.append(u.toString()) or True)
    for bad in ("file:///etc/passwd", "smb://host/share", "ms-settings:privacy", "javascript:alert(1)",
                "bfsremote:https://example.com"):
        assert not web_links.open_web_link(QUrl(bad)), bad
    assert web_links.open_web_link(QUrl("https://example.com/a"))
    assert web_links.open_web_link(QUrl("HTTP://example.com/b"))
    assert opened == ["https://example.com/a", "http://example.com/b"]


def test_a_browser_set_up_this_way_opens_nothing_itself(monkeypatch):
    view = QTextBrowser()
    web_links.open_links_in_browser(view)
    assert not view.openExternalLinks() and not view.openLinks()
    opened = []
    monkeypatch.setattr(web_links.QDesktopServices, "openUrl", lambda u: opened.append(u.toString()) or True)
    view.anchorClicked.emit(QUrl("file:///etc/passwd"))
    view.anchorClicked.emit(QUrl("https://example.com"))
    assert opened == ["https://example.com"]
