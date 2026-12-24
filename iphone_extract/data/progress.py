"""Progress of a long task made of sections, with an estimate of the time left."""

import time

_SETTLE = 2                 # seconds of work before estimating


class Progress:
    """Sections are weighted by the seconds each is expected to take.

    The time left is the expected time of what remains, scaled by how long the
    work so far took compared with what was expected of it.
    """

    def __init__(self, report=lambda progress: None, clock=time.monotonic):
        self._report, self._clock = report, clock
        self._costs = {}
        self._start = clock()
        self._current = None
        self._part = 0          # of the current section's cost
        self._finished = 0      # cost of the finished sections
        self._count = None
        self.title = self.action = ""
        self.fraction = 0
        self.section = 0

    def expect(self, costs):
        """Set the sections, as {name: seconds}, and start timing."""
        self._costs = {name: max(cost, 1e-6) for name, cost in costs.items()}
        self._start, self._finished, self._current = self._clock(), 0, None

    def revise(self, name, cost):
        if name in self._costs:
            self._costs[name] = max(cost, 1e-6)

    def begin(self, name, title, action=""):
        """Start a section. `title` and `action` are shown, such as Photos and comparing."""
        if self._current is not None:
            self._finished += self._costs.get(self._current, 0)
        self._current, self.title, self.action = name, title, action
        self._count = None
        self.step(0)

    def step(self, part, done=None, total=None, unit=""):
        """`part` is the fraction of the section done; `done` of `total` is what is shown."""
        self._part = min(max(part, 0), 1)
        self.section = self._part
        if total is not None:
            self._count = done, total, unit
        expected = sum(self._costs.values())
        if expected:
            now = (self._finished + self._costs.get(self._current, 0) * self._part) / expected
            # A revised estimate does not move the bar back.
            self.fraction = min(max(self.fraction, now), 1)
        self._report(self)

    def seconds_left(self):
        """None until there is enough to go on."""
        taken = self._clock() - self._start
        done = self._finished + self._costs.get(self._current, 0) * self._part
        if taken < _SETTLE or not done or done < 0.02 * sum(self._costs.values()):
            return None
        return max(sum(self._costs.values()) - done, 0) * taken / done

    def overall_text(self):
        left = self.seconds_left()
        return "%d%% overall, %s" % (self.fraction * 100,
                                     "estimating the time left" if left is None else _left(left))

    def section_text(self):
        if self._current is None:
            return "Preparing"
        text = self.title + (": " + self.action if self.action else "")
        if self._count:
            done, total, unit = self._count
            text += " {:,} of {:,}{}".format(done, total, unit and " " + unit)
        return text

    def state(self):
        return {"fraction": self.fraction, "section": self.section,
                "overall_text": self.overall_text(), "section_text": self.section_text()}


def _left(seconds):
    if seconds < 5:
        return "a few seconds left"
    if seconds < 55:
        return "about %d seconds left" % (round(seconds / 5) * 5)
    minutes = round(seconds / 60)
    if minutes < 60:
        return "about %d minute%s left" % (minutes, "" if minutes == 1 else "s")
    return "about %d h %d min left" % divmod(minutes, 60)
