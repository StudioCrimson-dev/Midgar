"""Daily writing goal: set a target and see the last two weeks."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango, PangoCairo  # noqa: E402

from .canvas_view import _accent  # noqa: E402
from .ui import plural, release_when_gone  # noqa: E402

DAYS = 14


def goal(store) -> int:
    try:
        return max(0, int(store.get_setting("goal.daily", "0") or 0))
    except ValueError:
        return 0


class GoalDialog(Adw.Dialog):
    def __init__(self, store, on_changed=None):
        super().__init__(title="Writing Goal", content_width=460, content_height=680)
        self.store, self.on_changed = store, on_changed
        page = Adw.PreferencesPage()

        group = Adw.PreferencesGroup(
            description="Words you add to chapters in the editor count towards the day. Cutting and "
                        "rewriting never takes words away, and imports don't count.")
        self.spin = Adw.SpinRow.new_with_range(0, 20000, 50)
        self.spin.set_title("Words per day")
        self.spin.set_subtitle("0 turns the goal off")
        self.spin.set_value(goal(store))
        self.spin.connect("notify::value", lambda *_a: self._changed())
        group.add(self.spin)
        page.add(group)

        stats = Adw.PreferencesGroup(title="Progress")
        self.today_row = Adw.ActionRow(title="Today")
        self.streak_row = Adw.ActionRow(title="Streak")
        self.week_row = Adw.ActionRow(title="Last 7 days")
        for row in (self.today_row, self.streak_row, self.week_row):
            row.add_css_class("property")
            stats.add(row)
        page.add(stats)

        self.chart = Gtk.DrawingArea(content_height=130, margin_top=6)
        self.chart.set_draw_func(self._draw)
        chart_group = Adw.PreferencesGroup(title="Last 14 days")
        chart_group.add(self.chart)
        page.add(chart_group)

        tv = Adw.ToolbarView(content=page)
        tv.add_top_bar(Adw.HeaderBar())
        self.set_child(tv)
        self._refresh()
        self.connect("closed", lambda *_a: release_when_gone(self))

    def _changed(self):
        self.store.set_setting("goal.daily", str(int(self.spin.get_value())))
        self._refresh()
        if self.on_changed:
            self.on_changed()

    def _refresh(self):
        g = goal(self.store)
        days = self.store.words_written(DAYS)
        today = days[-1][1]
        self.today_row.set_subtitle(f"{plural(today, 'word')}" + (f" of {g:,}" if g else ""))
        streak = self.store.writing_streak(g)
        self.streak_row.set_subtitle(
            "Set a goal to start one" if not g else
            f"{plural(streak, 'day')} in a row" if streak else "Reach today's goal to start one")
        week = sum(w for _d, w in days[-7:])
        self.week_row.set_subtitle(plural(week, "word"))
        self.chart.queue_draw()

    def _draw(self, area, ctx, w, h):
        g = goal(self.store)
        days = self.store.words_written(DAYS)
        fg, acc = area.get_color(), _accent()
        top = max([g] + [n for _d, n in days] + [1]) * 1.15
        base = h - 18
        slot = w / len(days)
        bw = slot * 0.62
        layout = PangoCairo.create_layout(ctx)
        layout.set_font_description(Pango.FontDescription.from_string("Sans 8"))
        for i, (day, n) in enumerate(days):
            x = i * slot + (slot - bw) / 2
            bh = (base - 4) * n / top
            met = g and n >= g
            if n:
                ctx.set_source_rgba(acc.red, acc.green, acc.blue, 1.0 if met else 0.45)
                ctx.rectangle(x, base - bh, bw, bh)
                ctx.fill()
            if i % 2 == len(days) % 2 or i == len(days) - 1:
                layout.set_text("Today" if i == len(days) - 1 else day.strftime("%a"), -1)
                tw = layout.get_pixel_size()[0]
                ctx.set_source_rgba(fg.red, fg.green, fg.blue, 0.55)
                ctx.move_to(i * slot + (slot - tw) / 2, base + 3)
                PangoCairo.show_layout(ctx, layout)
        ctx.set_source_rgba(fg.red, fg.green, fg.blue, 0.2)
        ctx.rectangle(0, base, w, 1)
        ctx.fill()
        if g:
            y = base - (base - 4) * g / top
            ctx.set_source_rgba(fg.red, fg.green, fg.blue, 0.5)
            ctx.set_dash([4, 4])
            ctx.set_line_width(1)
            ctx.move_to(0, y)
            ctx.line_to(w, y)
            ctx.stroke()
