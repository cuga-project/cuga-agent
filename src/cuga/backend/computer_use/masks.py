"""An environment whose screens leave it with the profile's masks applied.

Every environment that the adapter makes is one of these when the profile has masks. So nothing after
the environment is shown what a mask hides: not the model, not the journal, not the record of what
earlier screens held, not the person who is asked to approve an action, and not a person who watches,
since no picture of the screen is given.

What an action is aimed at is found on the masked screen, by the same ids, and the action reaches the
application as it was given. A value that is typed is not a screen: a stored secret is hidden by the
environment itself. Why an environment refused or failed is said in the words of its screen, so the masks
apply to that too.

A model that reads pictures is given an image of the screen with the same masks: an element whose text
a mask hides is painted over in it, and where a mask hides something that has no place of its own, in
the text of the screen or in a message, no image is given at all.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Iterator, Optional, Sequence

from .environment import Environment
from .model import Action, ActionSpec, Observation
from .picture import Picture, painted
from .profile import Profile

# Why no image is given of a screen on which a mask hides something that an image cannot hide.
HIDES_TEXT = "the profile of this application hides a part of what this screen says"


class Masked:
    # A picture of the screen cannot hide what a mask hides: an environment with masks offers no pictures.
    pictures = None

    def __init__(self, inner: Environment, profile: Profile) -> None:
        self._inner, self._profile = inner, profile

    @property
    def kind(self) -> str:
        return self._inner.kind

    def actions(self) -> Sequence[ActionSpec]:
        return self._inner.actions()

    async def open(self) -> Observation:
        with self._what_it_says():
            return self._profile.masked(await self._inner.open())

    async def observe(self) -> Observation:
        with self._what_it_says():
            return self._profile.masked(await self._inner.observe())

    async def act(self, action: Action, *, expected_version: int) -> Observation:
        with self._what_it_says():
            return self._profile.masked(await self._inner.act(action, expected_version=expected_version))

    async def wait(self, *, timeout: float) -> Observation:
        with self._what_it_says():
            return self._profile.masked(await self._inner.wait(timeout=timeout))

    @contextmanager
    def _what_it_says(self) -> Iterator[None]:
        """A refusal or a failure leaves with the masks applied to what it says, as a screen does."""
        try:
            yield
        except Exception as failure:
            said = str(failure)
            hidden = self._profile.hidden_in(said)
            if hidden != said:
                failure.args = (hidden,)
            raise

    @property
    def picture(self) -> Any:
        """What gives the inner environment's picture with the masks applied to it. None where the inner
        environment gives no pictures: one with masks then gives none either."""
        return self._picture if callable(getattr(self._inner, "picture", None)) else None

    async def _picture(self) -> Optional[Picture]:
        """The inner environment's picture with the masks applied to it: to the screen, as to every
        screen, and to the image.

        An element whose name, value or options a mask changed is painted over where it stands. An
        element that the image does not show has nothing to paint. Where a mask changed the text of
        the screen or a message, what it hides stands somewhere in the image, and nothing says
        where: no image is given then.
        """
        with self._what_it_says():
            taken = await self._inner.picture()
        if taken is None:
            return None
        shown = taken.observation
        masked = self._profile.masked(shown)
        if taken.image is None or masked == shown:
            return replace(taken, observation=masked)
        if (masked.messages, masked.body) != (shown.messages, shown.body):
            return Picture(masked, withheld=HIDES_TEXT, keys=taken.keys, cursor=taken.cursor)
        hidden = [was.id for was, now in zip(shown.elements, masked.elements) if was != now]
        over = [taken.places[one] for one in hidden if one in taken.places]
        return replace(taken, observation=masked, image=painted(taken.image, over))

    async def close(self) -> None:
        await self._inner.close()

    def __getattr__(self, name: str) -> Any:
        """What else the environment has, for a deployment or a test that reaches for it."""
        return getattr(self._inner, name)


def with_masks(make: Any, profile: Profile) -> Any:
    """``make`` as it is when the profile hides nothing, and else a maker of masked environments."""
    if not profile.masks:
        return make
    return lambda: Masked(make(), profile)
