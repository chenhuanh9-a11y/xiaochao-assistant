"""Offscreen checks for clipped labels, contrast and short-window cards.

These are source composition checks. They do not start a game, install a
package, or claim a real display pass.
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")
from PySide6.QtCore import QObject, QPointF
from PySide6.QtTest import QTest

from test_client_home_announcement import fixture_client, wait


def hex_color(value):
    name = value.name() if hasattr(value, "name") else str(value)
    return name.lower()


def named(client, object_name):
    found = client.main.findChildren(QObject, object_name)
    if found:
        return found
    # Repeater and dialog delegates are visual children, not always QObject
    # descendants that findChildren can see.
    pending = [client.main.contentItem()]
    while pending:
        node = pending.pop()
        if node.objectName() == object_name:
            found.append(node)
        pending.extend(node.childItems())
    return found


class PagePresentationTests(unittest.TestCase):
    def test_home_help_and_tutorial_text_stays_readable(self):
        with fixture_client(probe=True) as (client, _calls):
            window = client.main
            window.resize(1000, 720)
            QTest.qWait(40)
            hero = client.main.findChild(QObject, "homeHero")
            subtitle = client.main.findChild(QObject, "homeHeroSubtitle")
            kicker = client.main.findChild(QObject, "homeHeroKicker")
            self.assertEqual(hex_color(subtitle.property("color")), "#ffffff")
            self.assertEqual(hex_color(kicker.property("color")), "#ffffff")
            self.assertLessEqual(subtitle.width(), hero.width() * 0.56 + 1)
            subtitle_right = subtitle.mapToItem(hero, QPointF(subtitle.width(), 0)).x()
            self.assertLessEqual(subtitle_right, hero.width() * 0.58)
            kicker_right = kicker.mapToItem(hero, QPointF(kicker.width(), 0)).x()
            self.assertLessEqual(kicker_right / hero.width(), 0.4)
            return_button = client.main.findChild(QObject, "homeReturnToGame")
            self.assertTrue(return_button.property("inverse"))
            self.assertFalse(return_button.property("onColor"))
            version = client.main.findChild(QObject, "clientVersionLabel")
            self.assertEqual(hex_color(version.property("color")), "#526785")

            session = client.session
            session._state["season"] = session._season
            session._state["mode"] = session._mode
            session._state["profileId"] = session._profile
            session._state["s1FormalRoundLock"] = True
            session._state["identityLocked"] = True
            session._state["displayAuthorized"] = True
            session.changed.emit()
            QTest.qWait(40)
            locked = [item for item in named(client, "homeRoundValue")
                      if "地图已锁定" in str(item.property("text"))]
            self.assertTrue(locked)
            label = locked[0]
            self.assertFalse(label.property("truncated"))
            if label.implicitWidth() > label.width() + 1:
                self.assertGreaterEqual(label.property("lineCount"), 2)
            window.resize(650, 470)
            QTest.qWait(40)
            self.assertFalse(label.property("truncated"))
            self.assertGreaterEqual(label.property("lineCount"), 2)
            self.assertGreaterEqual(label.parentItem().parentItem().height(), label.height() + 20)

            picker = named(client, "gameWindowPicker")
            self.assertEqual(picker[0].property("displayText"), "还没找到游戏窗口")
            bind = named(client, "homeBindGameWindow")
            self.assertFalse(bind[0].property("enabled"))
            self.assertFalse(return_button.property("enabled"))

            for preview in named(client, "homePreviewOpen"):
                self.assertTrue(preview.property("hoverEnabled"))

            client.coordinator.navigate("help")
            wait(lambda: named(client, "helpTutorialSummary"))
            summaries = named(client, "helpTutorialSummary")
            self.assertGreaterEqual(len(summaries), 1)
            for summary in summaries:
                self.assertEqual(hex_color(summary.property("color")), "#526785")
                self.assertFalse(summary.property("truncated"))
                self.assertGreaterEqual(summary.property("lineCount"), 1)

            client.tutorial.open("")
            wait(lambda: named(client, "tutorialChapterSummary"))
            chapters = named(client, "tutorialChapterSummary")
            self.assertGreaterEqual(len(chapters), 1)
            for chapter in chapters:
                self.assertEqual(hex_color(chapter.property("color")), "#526785")
                self.assertFalse(chapter.property("truncated"))
            self.assertEqual(client.warnings, [])
