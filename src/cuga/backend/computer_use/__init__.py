"""The core of the computer-use agent (experimental).

One agent operates an application through its screens. It takes a step in one
of two ways: code takes a step it knows, and a model takes a step when code
does not know what to do. Both ways share one environment contract and one
gate before every action.

These modules need neither a model nor CUGA's graph:

- ``model`` and ``environment``: what an environment shows, what can be done to
  it, and the contract every environment implements.
- ``profile``: the known states of one application and what actions do in them.
- ``procedure``: a repeatable task as data.
- ``gate``: allow, ask or block, decided by code.
- ``journal`` and ``sessions``: what a run did, and the live sessions.
- ``executor``: runs a procedure step by step.
- ``stepper``: takes one action that somebody else chose, in practice a model.
- ``runner``: starts a procedure that somebody else chose, and goes on with it
  after the chooser has put right what stopped it.
- ``render``: the one text form of an observation.
- ``picture``: an image of a screen with the place of every element, for a
  model that reads pictures, and ``dialect``: the words of one family of such
  models.
- ``testing``: the contract checks and the applications they are tried on.

Four modules know CUGA, and each is imported on its own, so the rest of the
package stays free of CUGA and of any model library: ``adapter`` offers an
environment to a ``CugaAgent`` as tools and a hook, ``hosting`` makes the
environments of a CUGA server ready, ``evaluation`` runs tasks that code
judges, and ``translator`` stands a model that reads pictures where the
agent's model stands.

``web`` is the environment for web applications, and ``terminal`` the one for a
program on a character terminal. Each is imported on its own too. ``web`` loads
its browser library only when a browser is started, and ``terminal`` opens a
pseudo-terminal only when a session opens. ``files`` reads an environment from
the folder that describes it, ``kinds`` finds a kind of environment by its
name, ``masks`` hides what a profile says nobody may see, and ``draft`` drafts
a procedure from a recorded run.

Nothing here is imported by ``import cuga``.
"""

from .environment import (
    Environment,
    EnvironmentFailure,
    InvalidAction,
    Refused,
    SessionClosed,
    SessionEnded,
    SignOnRefused,
    StaleObservation,
)
from .executor import (
    Approval,
    ApprovalRequest,
    Executor,
    RunBusy,
    RunInProgress,
    RunResult,
    StaleApproval,
    Status,
)
from .gate import Decision, Gate, GateRequest, GateRules, Grant, Verdict
from .journal import Entry, FileJournal, Journal, MemoryJournal, RunRecord
from .model import Action, ActionSpec, Effect, Element, Observation, ParamSpec, Secret, make_observation
from .procedure import ParamError, Procedure, Step
from .profile import Locator, LocatorError, Mask, Profile, Recognition, Signature, TextMatch
from .render import Rendering, render
from .runner import Runner, RunReport
from .sessions import Session, SessionKey, SessionRegistry
from .stepper import Stepper, StepResult

__all__ = [
    "Action",
    "ActionSpec",
    "Approval",
    "ApprovalRequest",
    "Decision",
    "Effect",
    "Element",
    "Entry",
    "Environment",
    "EnvironmentFailure",
    "SignOnRefused",
    "Executor",
    "FileJournal",
    "Gate",
    "GateRequest",
    "GateRules",
    "Grant",
    "InvalidAction",
    "Journal",
    "Locator",
    "Mask",
    "LocatorError",
    "MemoryJournal",
    "Observation",
    "ParamError",
    "ParamSpec",
    "Procedure",
    "Profile",
    "Recognition",
    "Refused",
    "Rendering",
    "RunBusy",
    "RunInProgress",
    "RunRecord",
    "RunReport",
    "RunResult",
    "Runner",
    "Secret",
    "Session",
    "SessionClosed",
    "SessionEnded",
    "SessionKey",
    "SessionRegistry",
    "Signature",
    "StaleApproval",
    "StaleObservation",
    "Status",
    "Step",
    "StepResult",
    "Stepper",
    "TextMatch",
    "Verdict",
    "make_observation",
    "render",
]
