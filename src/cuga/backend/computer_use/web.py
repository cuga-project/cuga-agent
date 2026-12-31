"""A web environment: one browser page per session, driven through Playwright.

The environment reads a page with one script of its own and acts on it with
Playwright's real clicks and typing. What it shows is the same kind of
observation as every other environment: elements with a role, a name and a
value, the messages, the text, a version and whether the page has settled.

- An element is a link, a button, a field, a choice, a checkbox, a row of a
  list or a pair of a definition list. A field is called by its label, or
  else by the words next to it or in the cell before it. Text is read wherever
  it stands, and what nobody can see is left out.
- An element keeps its id for as long as the page holds it, whatever changes
  around it. One that the page makes anew takes over the id of the element it
  stands for: the one of the screen before that is gone and had the same role
  and name. Any other new element gets an id that no element of the session
  has had. So an id that was read on an earlier screen never names another
  element on a later one.
- A box of the browser's own that asks a question is held open and is the
  screen of that moment: the question, and its answers as elements. The page
  stands still until it is answered, so nothing else can be done meanwhile.
  Yes is a change like any other. While a session is opened or closed nobody
  can answer: such a box is then answered no, and the next reading says so.
- The page has settled when no request is on its way, the document is
  complete, it has not begun to leave for another page, and for a short while
  nothing has changed in it and no answer has arrived. Every wait has an upper
  limit, and a page that never settles is reported as not stable.
- What an action sets moving is waited for when it stops soon: a notice that
  fades and is then taken away is gone when the action comes back. What moves
  for longer, or for good, is not waited for.
- A request that does not end is waited for once, for a time of its own while
  the page does not change. After that it is given up on, and no later action
  waits for it again. What an action asks for is a new request, and gets that
  time from the action.
- After an action the page is given two of its own frames before it is read. A
  form is sent a frame after the click that sends it, so a fixed time would be
  too short on a browser that is slow.
- A link, a form, a script or a redirect that leads outside the allowed sites
  asks the other site for nothing: the browser is given a short page that says
  so instead. A page outside them that is shown all the same is not read or
  acted on.
- A session works in one tab. A link, a form or a script that would open
  another tab or window opens what it names in the session's tab. A tab that
  opens all the same is closed at once, and the next reading says so.
- A person may watch the page: ``pictures`` gives what the browser draws, and
  watching changes nothing on the page. No picture is given while the page may
  show a stored secret.
- A model that reads pictures is given one of the page by ``picture``, with the
  place of every element of the reading in it, and ``at`` says which element is
  at a point of the page. Taking a picture changes nothing on the page either.
  It shows nothing that the reading keeps back: no image is given while the page
  may show a stored secret or of a page outside the allowed sites, and a frame
  that the reading does not hold is painted over.
- A browser with a window may keep it minimized: the page goes on as one that
  is shown, and is watched through ``pictures``.

Playwright is imported when a browser is started, so importing this module
costs nothing.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import os
import re
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import urlsplit

from .environment import (
    EnvironmentFailure,
    InvalidAction,
    Refused,
    SessionClosed,
    SignOnRefused,
    StaleObservation,
    hide,
)
from .picture import Box, Picture, painted, size_of
from .model import (
    Action,
    ActionSpec,
    Effect,
    Element,
    Observation,
    ParamSpec,
    Part,
    Secret,
    content_digest,
    make_observation,
)
from .parts import (
    ELEMENT,
    IN_VIEW,
    Beginning,
    beginning_of,
    fill,
    fill_back,
    found_again,
    in_order,
    still_shown,
    where_it_stands,
)
from .render import fits, room_in_parts, takes

# Runs in every document before its own scripts: notes when the document last changed, how many
# requests of its own are on their way, and when it began to leave for another page.
_WATCH = """(() => {
  if (window.__cu) return;
  const cu = window.__cu = {changed: performance.now(), asked: 0, open: new Set(), left: 0, nodes: [], turn: 0, ticks: new WeakMap(), done: 0, scrolled: 0, began: 0};
  const touch = () => { cu.changed = performance.now(); };
  // A part that keeps changing by itself: an element whose own text is written anew, again and again, while
  // nothing is done to the page, as a clock is. Once it is known as one it does not count as a change of
  // the page: the wait for the page does not start again for it, and a reading leaves it out when two
  // readings are compared. It is known from the second time that only its numbers were other ones, and
  // else from the third time that it was rewritten at about its length. Text that only grows is still
  // being written, and text of another length is other words: neither is such a part.
  const texts = (list) => Array.from(list).every((node) => node.nodeType === 3);
  const rewritten = (record) => {
    if (record.type === 'characterData') return record.target.parentElement;
    if (record.type === 'childList' && texts(record.addedNodes) && texts(record.removedNodes)) return record.target;
    return null;
  };
  const shape = (said) => said.slice(0, 300).replace(/\\d+/g, '0');
  const changed = (records) => {
    let counts = false;
    const anew = new Map();
    for (const record of records) {
      const element = rewritten(record);
      if (!element || element.nodeType !== 1) { counts = true; continue; }
      // What its text was before, where the whole of it was one piece: the first rewriting can then be
      // told from the text before it.
      const was = record.type === 'characterData' ? record.oldValue
        : Array.from(record.removedNodes).map((node) => node.textContent).join('');
      if (!anew.has(element)) anew.set(element, element.childNodes.length <= 1 ? was : null);
    }
    for (const [element, was] of anew) {
      // A part is small: a number, a time, a word or two. The text that stands loose in a large block is
      // the block's own content, and reading all of it at every change would cost the page its time.
      if (element.childNodes.length > 8) { counts = true; continue; }
      const said = element.textContent || '';
      if (said.length > 300) { counts = true; continue; }
      const length = said.length, form = shape(said);
      let tick = cu.ticks.get(element);
      if (!tick) {
        tick = {turn: cu.turn, times: 0, same: 0, numbers: 0, length: was === null ? length : (was || '').length,
          form: was === null ? null : shape(was || ''), goes: false};
        cu.ticks.set(element, tick);
      }
      if (tick.turn !== cu.turn) { tick.turn = cu.turn; tick.times = 0; tick.same = 0; tick.numbers = 0; }
      const more = length - tick.length;
      // Only its numbers are other ones, and it is no longer than it was: a number that is still being
      // written gets a digit more each time, and reads like one that counts.
      const only = tick.form !== null && form === tick.form && /\\d/.test(said) && more <= 0;
      tick.length = length;
      tick.form = form;
      if (Math.abs(more) > 2 && !only) { tick.times = 1; tick.same = 0; tick.numbers = 0; tick.goes = false; }
      else {
        tick.times += 1;
        if (more <= 0) tick.same += 1;  // text that grew every time is being written, not rewritten
        tick.numbers = only ? tick.numbers + 1 : 0;
        if (tick.numbers >= 2 || (tick.times >= 3 && tick.same >= 1)) tick.goes = true;
      }
      if (!tick.goes) counts = true;
    }
    if (counts) touch();
  };
  new MutationObserver(changed).observe(document, {
    subtree: true, childList: true, attributes: true, characterData: true, characterDataOldValue: true,
  });
  // What is done to the page begins a new turn. A part has to be rewritten again and again within one turn
  // to count as changing by itself: a count that goes up by one with every click never is.
  for (const kind of ['pointerdown', 'keydown', 'input']) window.addEventListener(kind, () => { cu.turn += 1; cu.done = performance.now(); }, true);
  // When the page, or a part of it, was last scrolled, and when that scrolling began: after a pause, a
  // scroll is the beginning of another. A page that asks to be scrolled slowly is on its way for a while
  // after a link was clicked that leads to a place on it.
  // A script that moves a page a little with every frame may not have moved it by a point after several
  // frames. So what a script asks of the scrolling is noted when it asks, and not only when the page moved.
  const scrolls = () => {
    const now = performance.now();
    if (now - cu.scrolled > 150) cu.began = now;
    cu.scrolled = now;
  };
  window.addEventListener('scroll', scrolls, true);
  // A page that asks to be scrolled slowly is scrolled at once: by a rule of its style, which the rule
  // here stands above, or by what its script asks for. A page that is on its way for half a second is
  // read in the middle of that, standing at neither place, and nobody here watches it go. The rule is
  // given to the document itself: nothing is written into the page.
  try {
    const rule = new CSSStyleSheet();
    rule.replaceSync('*, ::before, ::after { scroll-behavior: auto !important; }');
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, rule];
  } catch (error) { /* a document that takes no such rule is scrolled as it asks */ }
  const at_once = (asked) => (asked && typeof asked === 'object' && asked.behavior === 'smooth' ? {...asked, behavior: 'instant'} : asked);
  for (const [owner, names] of [[Element.prototype, ['scrollIntoView', 'scrollTo', 'scrollBy', 'scroll']], [window, ['scrollTo', 'scrollBy', 'scroll']]]) {
    for (const name of names) {
      const asks = owner[name];
      if (typeof asks === 'function') owner[name] = function (...given) { scrolls(); given[0] = at_once(given[0]); return asks.apply(this, given); };
    }
  }
  for (const name of ['scrollTop', 'scrollLeft']) {
    const held = Object.getOwnPropertyDescriptor(Element.prototype, name);
    if (held && held.set) Object.defineProperty(Element.prototype, name, {...held, set(to) { scrolls(); held.set.call(this, to); }});
  }
  window.addEventListener('beforeunload', () => { cu.left = performance.now(); });
  // What the page's own script asks for is under way from the moment it asks: sooner than the browser tells
  // of a request. Each request has a number, so that one that never ends can be told from the next one.
  const begun = () => { cu.open.add(++cu.asked); touch(); return cu.asked; };
  const ended = (number) => { cu.open.delete(number); touch(); };
  const fetched = window.fetch;
  if (fetched) window.fetch = function () {
    const number = begun();
    return fetched.apply(this, arguments).finally(() => ended(number));
  };
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function () {
    const number = begun();
    this.addEventListener('loadend', () => ended(number));
    return send.apply(this, arguments);
  };
})()"""

# Runs in every document before its own scripts: a session works in one tab. A link, a form or a script that
# would open another tab or window opens what it names in this one, where the guard of requests and the next
# reading see it.
_ONE_TAB = """(() => {
  if (window.__cuOneTab) return;
  window.__cuOneTab = true;
  const SAME = ['', '_self', '_top', '_parent'];
  const based = () => (document.querySelector('base[target]') || {getAttribute: () => ''}).getAttribute('target');
  // A page that is made of frames names the frame that a link opens in. That frame is in this tab. The
  // name of a frame of another site cannot be read: a link that names one opens where it stands.
  const framed = (name) => {
    const among = (one) => {
      try {
        if (one.name === name) return true;
        for (let at = 0; at < one.frames.length; at++) if (among(one.frames[at])) return true;
      } catch (error) { /* a frame of another site */ }
      return false;
    };
    try { return among(window.top); } catch (error) { return false; }
  };
  const elsewhere = (target) => {
    const named = (target == null ? based() || '' : target).trim();
    return !SAME.includes(named.toLowerCase()) && !framed(named);
  };
  const sending = (form, submitter) => {
    if (submitter && submitter.hasAttribute('formtarget')) {
      if (elsewhere(submitter.getAttribute('formtarget'))) submitter.setAttribute('formtarget', '_self');
    } else if (elsewhere(form.getAttribute('target'))) {
      form.setAttribute('target', '_self');
    }
  };
  window.addEventListener('click', (event) => {
    const link = event.composedPath().find((node) => (node.tagName === 'A' || node.tagName === 'AREA') && node.hasAttribute('href'));
    if (link && elsewhere(link.getAttribute('target'))) link.setAttribute('target', '_self');
  }, true);
  window.addEventListener('submit', (event) => sending(event.target, event.submitter), true);
  const submit = HTMLFormElement.prototype.submit;
  HTMLFormElement.prototype.submit = function () { sending(this, null); return submit.apply(this, arguments); };
  const open = window.open;
  window.open = function (url, name) {
    if (!elsewhere(name == null ? '_blank' : String(name))) return open.apply(this, arguments);
    const address = url == null ? '' : String(url).trim();
    if (address && address !== 'about:blank') window.location.assign(new URL(address, window.location.href).href);
    return null;
  };
})()"""

# Reads the page: what can be acted on or read, in the order of the document. The nodes are kept in
# the page under the same positions, with the number of the reading, so an element of that reading
# can be turned back into its node.
#
# An id is noted with the node it was given to, so the node keeps it for as long as its document holds
# it. The ids are given outside the page: what the nodes of one reading were given is told with the next.
#
# A page is read as a person reads it, not as its author wrote it: a field is called by the words
# next to it when it has no label of its own, a table that lays out a form is not a list, text is
# read wherever it stands, and what nobody can see is left out.
_READ = r"""(asked) => {
  asked = asked || {};
  const cu = window.__cu || (window.__cu = {changed: 0, open: new Set(), left: 0, nodes: []});
  // A node that is listed twice, as two elements, has an id for each time.
  const ids = cu.ids || (cu.ids = new WeakMap());
  const turns = (list) => {
    const times = new Map();
    return list.map((node) => {
      const turn = times.get(node) || 0;
      times.set(node, turn + 1);
      return turn;
    });
  };
  if (asked.given && asked.given.reading === cu.reading) {
    const turn = turns(cu.nodes);
    for (const [at, id] of asked.given.ids) {
      const mine = ids.get(cu.nodes[at]) || [];
      mine[turn[at]] = id;
      ids.set(cu.nodes[at], mine);
    }
  }
  const squash = (said) => (said || '').replace(/\s+/g, ' ').trim();
  const text = (node) => squash(node.innerText || node.textContent);
  const cut = (said, most) => (said.length > most ? said.slice(0, most - 1).trimEnd() + '…' : said);
  const plain = (label) => squash(label).replace(/[\s:*]+$/, '') || squash(label);
  const CONTROL = 'input,select,textarea,button';
  const LOUD = /(^|[\s_-])(error|errors|alert|warning|success|message|messages|notice|flash|toast)([\s_-]|$)/i;
  const styles = new Map();
  const style = (node) => {
    let known = styles.get(node);
    if (!known) styles.set(node, (known = getComputedStyle(node)));
    return known;
  };
  // A part of the page that nobody can see or use is left out, with everything in it.
  const out = (node) => node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true'
    || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(node.tagName) || style(node).display === 'none';
  const seen = (node) => node.getClientRects().length > 0 && style(node).visibility !== 'hidden';
  // Every node inside ``root``, in the order of the document. ``judge`` says of each one: give it and go
  // on into it, pass it and go on into it, or leave it out with all that is in it. The browser has a walk
  // of its own, which asks a function of the page about every node. A document that may run no script, as
  // a frame for something that is not trusted, does not let that function answer: it could not be read.
  const GIVE = 1, PASS = 2, LEAVE = 0;
  function* inside(root, judge) {
    let node = root.firstChild;
    while (node) {
      const how = judge(node);
      if (how === GIVE) yield node;
      let next = how === LEAVE ? null : node.firstChild;
      for (let from = node; !next && from && from !== root; from = from.parentNode) next = from.nextSibling;
      node = next;
    }
  }
  const elements = [], nodes = [], messages = [];
  // The frames that this document shows: each holds a document of its own, which is read by itself. Where a
  // frame stands is noted, among the elements and among the lines of the text, so that what it holds can be
  // put there.
  const framed = [];
  const holds = (node) => node.tagName === 'IFRAME' || node.tagName === 'FRAME';
  // What an element or a message already tells is not told again as text.
  const taken = new Set(), links = new Set(), labels = new Set(), told = new Set();
  const add = (node, role, name, value, editable, options) => {
    elements.push([role, cut(squash(name), 120), value, editable, options || []]);
    nodes.push(node);
    taken.add(node);
  };
  const above = (node, group) => {
    for (let up = node.parentElement; up; up = up.parentElement) if (group.has(up)) return up;
    return null;
  };
  const picture = (node) => {
    const inner = node.querySelector('img[alt]');
    return inner ? squash(inner.getAttribute('alt')) : '';
  };
  const place = (node) => {
    if (node.id) return node.id;
    const href = node.getAttribute('href') || '';
    if (!href || href.startsWith('javascript:') || href.startsWith('#')) return '';
    return href.split(/[?#;]/)[0].split('/').filter(Boolean).pop() || '';
  };
  // A button that shows a drawing and no word. The drawing has a name: in the picture itself, or in the
  // style that draws it, as "bi-trash" or "fa-pencil" do.
  const SET = /^(?:bi|fa|fas|far|fab|mdi|icon|glyphicon|ti|ri|ion|oi|pi|ph|lucide|feather)-([a-z][a-z0-9-]*)$/i;
  const NO_NAME = /^(fw|lg|sm|xs|[0-9]x|spin|pulse|solid|regular|light|inverse|stack)$/i;
  const drawing = (node) => {
    const inside = node.querySelector('svg title');
    if (inside && squash(inside.textContent)) return squash(inside.textContent);
    for (const part of [node, ...node.querySelectorAll('i,svg,span,use')]) {
      for (const one of (part.getAttribute('class') || '').split(/\s+/)) {
        const found = SET.exec(one);
        if (found && !NO_NAME.test(found[1])) return found[1].replace(/-/g, ' ');
      }
    }
    return '';
  };
  // What a link or a button is called: the name its author gave it for those who cannot see it, which
  // says more than a picture or a number does; then what it shows; then where it leads.
  const called = (node) => squash(node.getAttribute('aria-label')) || text(node) || squash(node.value)
    || squash(node.getAttribute('title')) || picture(node) || squash(node.getAttribute('alt')) || drawing(node)
    || place(node);
  // What a cell of a row says, apart from what its buttons say.
  const apart = (cell) => {
    let said = '';
    const inner = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    for (let part = inner.nextNode(); part; part = inner.nextNode())
      if (!part.parentElement.closest('button,select,textarea,[role=button]')) said += ' ' + part.textContent;
    return squash(said);
  };
  const ROW = 'tr,[role=row]', CELL = 'td,th,[role=cell],[role=gridcell]';
  // A field that takes words. A row that holds one lays out a form. A row that holds a box to tick or a
  // button is an entry of a list when it says two things or more beside them: a number and a name, say.
  // With one, it is a line of a form: a box with its label, or a button.
  const ENTRY = 'input:not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit])'
    + ':not([type=reset]):not([type=image]):not([type=hidden]),select,textarea';
  const entry = (node, cells) => {
    const said = cells.map(apart).filter(Boolean);
    if (cells.length >= 2 && said.length >= (node.querySelector(CONTROL) ? 2 : 1) && !node.querySelector(ENTRY))
      add(node, 'row', said[0], cut(said.slice(1).join(', '), 300), false);
  };
  // A label that stands above what it names, with blocks in between that hold nothing else: a short
  // block of words, and after it a block that holds this one thing alone.
  const over = (node) => {
    const mine = text(node);
    for (let box = node.parentElement, depth = 0; box && box !== root && depth < 4; box = box.parentElement, depth++) {
      if (text(box) !== mine || box.querySelectorAll(CONTROL).length > 1) return '';
      const before = box.previousElementSibling;
      if (before && !/^H[1-6]$/.test(before.tagName) && !before.querySelector(CONTROL + ',a[href]') && text(before) && text(before).length <= 40) {
        taken.add(before);
        return plain(text(before));
      }
    }
    return '';
  };
  // The words next to a control on its own line of the page: "Name: [    ]", or "[x] Send me news".
  const beside = (node, after) => {
    for (let near = after ? node.nextSibling : node.previousSibling; near; near = after ? near.nextSibling : near.previousSibling) {
      if (near.nodeType === 3) {
        const said = squash(near.textContent);
        if (!said) continue;
        labels.add(near);
        return said;
      }
      if (near.nodeType !== 1) continue;
      if (near.tagName === 'BR') {
        if (after) return '';
        continue;
      }
      if (near.matches(CONTROL + ',a[href],table,form') || near.querySelector(CONTROL + ',a[href]')) return '';
      const said = text(near);
      if (!said) continue;
      if (said.length > 80) return '';
      taken.add(near);
      return said;
    }
    return '';
  };
  // What a person would call a field: its label, the words next to it, or the cell before it in a
  // form that is laid out as a table. What the page's author named it comes last.
  const named = (node, after) => {
    const own = squash(node.getAttribute('aria-label'));
    if (own) return own;
    const by = (node.getAttribute('aria-labelledby') || '').split(/\s+/).map((id) => id && document.getElementById(id)).filter(Boolean);
    if (by.length && squash(by.map(text).join(' '))) {
      by.forEach((part) => taken.add(part));
      return plain(by.map(text).join(' '));
    }
    if (node.id) {
      const marked = document.querySelector('label[for="' + CSS.escape(node.id) + '"]');
      if (marked && text(marked)) {
        taken.add(marked);
        return plain(text(marked));
      }
    }
    const around = node.closest('label');
    if (around) {
      const copy = around.cloneNode(true);
      copy.querySelectorAll(CONTROL).forEach((inner) => inner.remove());
      taken.add(around);
      if (squash(copy.textContent)) return plain(copy.textContent);
    }
    const near = (after ? beside(node, true) : '') || beside(node, false);
    if (near) return plain(near);
    const cell = node.closest('td,th');
    for (let before = cell && cell.previousElementSibling; before; before = before.previousElementSibling) {
      if (before.querySelector(CONTROL)) break;
      if (!text(before)) continue;
      taken.add(before);
      return plain(text(before));
    }
    return over(node) || squash(node.getAttribute('placeholder')) || squash(node.getAttribute('title'))
      || squash(node.getAttribute('name'));
  };
  const loud = (node, role) => {
    if (role === 'status' || role === 'alert' || node.hasAttribute('aria-live')) return true;
    // A page with no such marks says it with the name of a style: class="error".
    const kind = typeof node.className === 'string' ? node.className : '';
    if (!LOUD.test(kind) || node.querySelector(CONTROL + ',a[href],table')) return false;
    return text(node).length > 0 && text(node).length <= 300;
  };
  // What an element says by itself, apart from what the elements in it say.
  const words = (node) => squash(Array.from(node.childNodes).filter((part) => part.nodeType === 3)
    .map((part) => part.textContent).join(' '));
  const heads = (node) => {
    if (!words(node)) return false;
    const under = Array.from(node.querySelectorAll('a[href],button,[role=menuitem],[role=link],[role=button]'));
    return under.length > 0 && !under.some(seen);
  };
  const root = document.body || document.documentElement;
  if (root.isContentEditable) {
    // A document that can be written in as a whole is one field: an editor of the older kind keeps its
    // text in a frame of its own. It is named as it names itself, or as the frame that shows it is.
    let shown = '';
    try { shown = window.frameElement ? window.frameElement.getAttribute('title') : ''; } catch (error) { /* a frame of another site */ }
    add(root, 'field', squash(root.getAttribute('aria-label')) || squash(shown) || squash(document.title), text(root), true);
  }
  const visible = (node) => (node.nodeType !== 1 ? PASS : out(node) ? LEAVE : GIVE);
  for (const node of inside(root, visible)) {
    if (!seen(node)) continue;
    const tag = node.tagName.toLowerCase();
    const role = node.getAttribute('role');
    if (holds(node)) {
      // A frame of no size, or of a point, shows nothing: it is a way to load something that is not seen.
      const size = node.getBoundingClientRect();
      if (size.width >= 8 && size.height >= 8) framed.push({node, at: elements.length});
      continue;
    }
    if (loud(node, role)) {
      if (text(node) && !told.has(node) && !above(node, told)) {
        messages.push(text(node));
        told.add(node);
        taken.add(node);
      }
      continue;
    }
    if ((tag === 'a' && node.hasAttribute('href')) || role === 'link') {
      // What was found is often a list, and each item is a link with a line or two about it. A person
      // tells the items apart by those lines, so they stay with the link.
      const item = node.closest('li,article,[role=listitem]');
      let about = '';
      if (item && !above(item, taken) && item.querySelectorAll('a[href],[role=link],' + CONTROL).length === 1) {
        const mine = text(node);
        about = cut((item.innerText || '').split('\n').map(squash).filter((line) => line && line !== mine).join(' | '), 300);
        if (about) taken.add(item);
      }
      add(node, 'link', called(node), about, false);
      links.add(node);
    } else if (tag === 'button' || tag === 'summary' || ['button', 'menuitem', 'tab'].includes(role)
        || (tag === 'input' && ['submit', 'button', 'reset', 'image'].includes(node.type))) {
      add(node, 'button', called(node), '', false);
    } else if (tag === 'select') {
      const offered = Array.from(node.options).slice(0, 60).map((option) => cut(squash(option.textContent), 60));
      add(node, 'choice', named(node), node.selectedOptions.length ? text(node.selectedOptions[0]) : '', !node.disabled, offered);
    } else if (tag === 'input' && (node.type === 'checkbox' || node.type === 'radio')) {
      add(node, node.type, named(node, true), node.checked ? 'on' : 'off', !node.disabled);
    } else if (['checkbox', 'radio', 'switch'].includes(role)) {
      add(node, role === 'radio' ? 'radio' : 'checkbox', named(node, true) || text(node), node.getAttribute('aria-checked') === 'true' ? 'on' : 'off', node.getAttribute('aria-disabled') !== 'true');
    } else if (tag === 'input' && node.type === 'file') {
      // A field that takes a file. What it holds is the name of the file: the page is told no more of it.
      // One that nothing names is called as the browser's own button for it is, more or less.
      add(node, 'file', named(node) || 'File', Array.from(node.files || []).map((file) => file.name).join(', '), !node.disabled);
    } else if ((tag === 'input' && node.type !== 'hidden') || tag === 'textarea') {
      add(node, 'field', named(node), node.type === 'password' ? '' : node.value, !node.disabled && !node.readOnly);
    } else if (role === 'textbox' || node.getAttribute('contenteditable') === 'true') {
      add(node, 'field', named(node), text(node), node.getAttribute('aria-readonly') !== 'true');
    } else if (tag === 'tr' && node.parentElement && node.parentElement.tagName === 'TBODY') {
      // A row of a list. A row of headings is no entry.
      if (Array.from(node.cells).some((cell) => cell.tagName === 'TD')) entry(node, Array.from(node.cells));
    } else if (role === 'row' && !node.querySelector('[role=columnheader]')) {
      // The same, in a page that builds its table from blocks and says what each block is.
      entry(node, Array.from(node.querySelectorAll('[role=cell],[role=gridcell]')));
    } else if (['option', 'treeitem'].includes(role) && text(node)) {
      add(node, 'button', text(node), '', false);  // one of the choices of a list that is open
    } else if (tag === 'dt') {
      // A name and what it stands for: the number of an order, its state. A page that explains things is
      // written the same way, and what a name stands for is paragraphs there. That is text, and is read
      // as text: as what a field holds, it was shown by its beginning and its end, and nothing brought
      // the rest. A field is what a screen shows whole.
      const said = node.nextElementSibling;
      if (said && said.tagName === 'DD' && text(said).length <= 400) {
        add(said, 'field', text(node), text(said), false);
        taken.add(node);
      }
    } else if ((node.hasAttribute('onclick') || (node.hasAttribute('tabindex') && node.tabIndex >= 0 && !role))
        && !node.querySelector(CONTROL + ',a[href],[onclick],[tabindex]') && called(node)) {
      // A page of the older kind makes anything a button by giving it a script, and one of the newer
      // kind by letting the keyboard reach it. Such a block is often a choice that opens a list: then a
      // label names it, and what it shows is what is chosen now.
      const label = over(node);
      add(node, 'button', label || called(node), label ? text(node) : '', false);
    } else if ((tag === 'li' || node.hasAttribute('aria-haspopup')) && heads(node)) {
      // Words that head a menu which opens when the pointer is on them. Nothing says that they can be
      // clicked: they are a heading because controls that nobody can see yet stand under them.
      add(node, 'button', words(node), '', false);
    }
  }
  // A box to tick in every row of a list has no name of its own: it is the box of its row.
  elements.forEach((element, at) => {
    if (element[1] || !['checkbox', 'radio', 'button', 'link'].includes(element[0])) return;
    const line = nodes[at].closest(ROW);
    const first = line && Array.from(line.querySelectorAll(CELL)).map(apart).find(Boolean);
    if (first) element[1] = cut(first, 120);
  });
  // Things that are called the same are told apart by what they belong to: "Remove" in every row of
  // a list, "Add to cart" under every item. Each gets the name of its row, or of the box it stands in.
  const same = new Map();
  elements.forEach((element, at) => {
    if (!['link', 'button', 'checkbox', 'radio'].includes(element[0]) || !element[1]) return;
    const key = element[0] + ' ' + element[1];
    same.set(key, [...(same.get(key) || []), at]);
  });
  const belongs = (at, others) => {
    // The largest part of the page that holds this one and none of the others that are called the same.
    let part = nodes[at];
    while (part.parentElement && part.parentElement !== root && !others.some((other) => part.parentElement.contains(nodes[other])))
      part = part.parentElement;
    if (part === nodes[at]) return '';
    const row = part.matches(ROW) ? part : null;
    if (row) {
      const first = Array.from(row.querySelectorAll(CELL)).find((cell) => apart(cell) && !cell.contains(nodes[at]));
      return first ? apart(first) : '';
    }
    const heading = part.querySelector('h1,h2,h3,h4,h5,h6,legend,caption');
    if (heading && text(heading)) return text(heading);
    const inside = nodes.map((node, index) => index).filter((index) => index !== at && part.contains(nodes[index]));
    if (inside.length > 4) return '';  // a part as large as that is no box around one thing
    // What the box is about: the shortest of what its links say or are called, and of what its pictures stand for.
    const said = inside.filter((index) => elements[index][0] === 'link').flatMap((index) => [elements[index][1], text(nodes[index])]);
    const shown = Array.from(part.querySelectorAll('img[alt]')).map((inner) => squash(inner.getAttribute('alt')));
    return [...said, ...shown].filter((name) => name && name !== elements[at][1]).sort((one, two) => one.length - two.length)[0] || '';
  };
  for (const group of same.values()) {
    if (group.length < 2) continue;
    const told = group.map((at) => belongs(at, group.filter((other) => other !== at)));
    // Each gets the name of what it belongs to, when that tells it from at least one of the others. Where
    // two rows of a list say the same, the page itself does not tell their buttons apart.
    if (new Set(told.filter(Boolean)).size > 1 || (told.every(Boolean) && new Set(told).size === group.length))
      group.forEach((at, index) => {
        if (told[index]) elements[at][1] = cut(elements[at][1] + ' (' + told[index] + ')', 120);
      });
  }
  // The text of the page, block by block, wherever it stands. What a link says is kept inside a
  // sentence, and a line that holds nothing but links is the links over again.
  // A box is what holds words that run on: a paragraph, a cell, a block that stands in a line. A
  // line is what a person reads as one: the boxes that stand side by side, and the headings of a table.
  const boxes = new Map(), rows = new Map();
  const within = (node, known, joins) => {
    let found = known.get(node);
    if (found === undefined) {
      const runs = joins(style(node).display, node) && node.parentElement && node !== root;
      known.set(node, (found = runs ? within(node.parentElement, known, joins) : node));
    }
    return found;
  };
  const box = (node) => within(node, boxes, (how) => how === 'inline' || how === 'contents');
  const row = (node) => within(node, rows, (how, here) => how.startsWith('inline') || how === 'contents'
    || here.tagName === 'TH' || here.getAttribute('role') === 'columnheader');
  const title = document.title || (document.querySelector('h1') ? text(document.querySelector('h1')) : '');
  // Where the part that holds an element begins to show and where it stops: the top and the bottom of the
  // window, or those of a part around it that scrolls by itself. And how far everything around an element
  // is scrolled, taken together.
  const tops = new Map(), floors = new Map(), turned = new Map(), pins = new Map();
  const scrolls = (node) => {
    const how = style(node).overflowY;
    return node !== document.scrollingElement && (how === 'auto' || how === 'scroll') && node.scrollHeight > node.clientHeight + 1;
  };
  const scrolled = (node) => {
    let found = turned.get(node);
    if (found === undefined) {
      found = (node.parentElement ? scrolled(node.parentElement) : window.scrollY)
        + (node === document.scrollingElement ? 0 : node.scrollTop);
      turned.set(node, found);
    }
    return found;
  };
  const top = (node) => {
    let found = tops.get(node);
    if (found === undefined) {
      found = node.parentElement ? top(node.parentElement) : 0;
      if (scrolls(node)) found = Math.max(found, node.getBoundingClientRect().top + node.clientTop);
      tops.set(node, found);
    }
    return found;
  };
  const floor = (node) => {
    let found = floors.get(node);
    if (found === undefined) {
      found = node.parentElement ? floor(node.parentElement) : window.innerHeight;
      if (scrolls(node)) found = Math.min(found, node.getBoundingClientRect().top + node.clientTop + node.clientHeight);
      floors.set(node, found);
    }
    return found;
  };
  // What is pinned to its place stays where it is however far the page is scrolled, as a bar at the top
  // of a page does: it says nothing about where the page stands.
  const pinned = (node) => {
    let found = pins.get(node);
    if (found === undefined) {
      const how = style(node).position;
      found = how === 'fixed' || how === 'sticky' || (node.parentElement ? pinned(node.parentElement) : false);
      pins.set(node, found);
    }
    return found;
  };
  // Where an element stands against what the page shows of itself at this moment: scrolled past (0), in
  // view (1), further down (2), or pinned (3). An element that ends above the top of what holds it was
  // scrolled past, where something around it is scrolled at all. What a page places above its own top, as
  // a header that shows only later, no scrolling passed.
  const stands = (node) => {
    if (pinned(node)) return 3;
    const around = node.parentElement;
    if (!around) return 1;
    const at = node.getBoundingClientRect();
    if (scrolled(around) > 0 && at.bottom <= top(around) + 1) return 0;
    return at.top >= floor(around) - 1 ? 2 : 1;
  };
  // The lines of the text. With each: the same line with what changes by itself left out, how many of the
  // elements stand before it, the element that holds its first words, and where it stands.
  const lines = [], still = [], ticking = [], before = [], said = [], stood = [], came = [];
  // The reading in which each element that holds words was first read: by that it is told what a page
  // wrote since a reading, as apart from what it only says in other words now.
  const first = cu.first || (cu.first = new WeakMap());
  let now = null, last = null, parts = [], size = 0, more = false, next = 0;
  // Whether the page writes the text of this element anew by itself, again and again.
  const goes = (element) => {
    const tick = cu.ticks ? cu.ticks.get(element) : null;
    return Boolean(tick && tick.goes);
  };
  // A line holds so many characters, and a block that says more is several lines: a paragraph of an
  // article, a record that is one block. One line that was cut there said the beginning of the block, and
  // nothing brought the rest. And a reading holds so many characters of text in all.
  const MOST = 400, HOLDS = 400000;
  const pieces = (words) => {
    const cut = [];
    let rest = words;
    while (rest.length > MOST) {
      let at = rest.lastIndexOf(' ', MOST);
      if (at < MOST / 2) at = MOST;  // a word as long as that is cut
      cut.push(rest.slice(0, at));
      rest = rest.slice(at);
    }
    cut.push(rest);
    return cut;
  };
  const write = (chunk) => {
    const line = squash(chunk.map(([words]) => words).join(''));
    const begins = chunk.find((part) => part[3]);
    if (!line || !begins) return;
    // A reading holds so much, also of one block that says more than that by itself.
    if (size >= HOLDS) {
      more = true;
      return;
    }
    const holder = begins[3].parentElement;
    lines.push(line);
    // The same line with what changes by itself left out: what two readings are compared by.
    still.push(squash(chunk.map(([words, own, anew]) => (anew ? '…' : words)).join('')));
    if (chunk.some(([words, own, anew]) => anew)) ticking.push(lines.length - 1);
    // The elements are in the order of the document, and so are the lines: one count serves them all.
    while (next < nodes.length && (nodes[next].compareDocumentPosition(begins[3]) & Node.DOCUMENT_POSITION_FOLLOWING)) next++;
    before.push(next);
    said.push(holder);
    stood.push(stands(holder));
    if (!first.has(holder)) first.set(holder, asked.reading || 0);
    came.push(first.get(holder));
    size += line.length;
  };
  const close = () => {
    if (parts.some(([words, own]) => own && /[\p{L}\p{N}]/u.test(words))) {
      // The heading that says the title over again is left out. Not in a frame: its title is shown nowhere.
      if (squash(parts.map(([words]) => words).join('')) !== squash(title) || window !== window.top) {
        let chunk = [], length = 0;
        for (const [words, own, anew, node] of parts) {
          for (const piece of pieces(words)) {
            if (length && length + piece.length > MOST) {
              write(chunk);
              chunk = [];
              length = 0;
            }
            chunk.push([piece, own, anew, node]);
            length += piece.length;
          }
        }
        write(chunk);
      }
    }
    parts = [];
  };
  const kept = (node) => {
    if (node.nodeType === 3 || node.tagName === 'BR') return GIVE;
    if (node.nodeType !== 1) return PASS;
    if (holds(node)) return GIVE;
    return out(node) ? LEAVE : PASS;
  };
  // The whole text is read, wherever the page stands: which part of it a screen shows is decided outside
  // the page, with the elements, so that a part of the page is its elements and its text together.
  for (const node of inside(root, kept)) {
    if (node.nodeType === 1 && holds(node)) {
      // What a frame says is put where the frame stands: the line before it ends here.
      const one = framed.find((found) => found.node === node);
      if (one) {
        close();
        one.line = lines.length;
      }
      continue;
    }
    if (node.nodeType === 1) {
      parts.push([' ', false]);  // a line break inside a block
      continue;
    }
    // The words are joined as the page wrote them, so that "name" and "." give "name." and not "name .".
    const words = node.textContent;
    const parent = node.parentElement;
    // What stands inside the mark of a frame is for a browser that shows no frames: nobody sees it.
    if (!squash(words) || !parent || labels.has(node) || !seen(parent) || holds(parent)) continue;
    const owner = taken.has(parent) ? parent : above(parent, taken);
    if (owner && !links.has(owner)) continue;
    const own = box(parent), line = row(parent);
    if (line !== now) {
      close();
      now = line;
    } else if (own !== last) {
      parts.push([' ', false]);  // two boxes side by side
    }
    last = own;
    // In text that is kept as it was written, as a record or a listing is, a new line is a new line.
    const how = style(parent).whiteSpace;
    const written = how.startsWith('pre') || how === 'break-spaces' ? words.split('\n') : [words];
    written.forEach((one, index) => {
      if (index) close();
      parts.push([one, !owner, goes(parent), node]);
    });
  }
  close();
  cu.nodes = nodes;
  cu.said = said;
  cu.frames = framed.map((one) => one.node);
  cu.reading = asked.reading;
  const turn = turns(nodes);
  const known = nodes.map((node, at) => (ids.get(node) || [])[turn[at]] || 0);
  // How long what is moving on the page still has to go, in milliseconds: the longest of its transitions
  // and animations that end. One that never ends, as a wheel that turns while a page works, has no end.
  let moving = 0;
  for (const one of (document.getAnimations ? document.getAnimations() : [])) {
    const timing = one.effect && one.effect.getComputedTiming ? one.effect.getComputedTiming() : null;
    if (one.playState !== 'running' || !timing) continue;
    const left = timing.endTime - (Number(one.currentTime) || 0);
    if (Number.isFinite(left) && left > moving) moving = left;
  }
  return {
    title, address: location.href, elements, ids: known, messages, lines, still, ticking, more,
    at: before, stands: nodes.map(stands), stood, came,
    frames: framed.map((one) => [one.at, one.line === undefined ? lines.length : one.line, stands(one.node)]),
    complete: document.readyState === 'complete', arrived: document.readyState !== 'loading',
    open: Array.from(cu.open), quiet: performance.now() - cu.changed, born: performance.timeOrigin, moving,
    leaving: cu.left ? performance.now() - cu.left : null,
    // How long ago the page was last scrolled, where that scrolling began after something was last done to
    // the page. One that was under way before is the page's own, as a line of news that runs by itself.
    scrolling: cu.scrolled && cu.began >= (cu.done || 0) ? performance.now() - cu.scrolled : null,
  };
}"""

# How many lines that keep changing a session remembers from page to page.
_LEARNED = 12


def line_with_a_number_that_goes(line: str, without: str) -> Optional[Tuple["re.Pattern[str]", str]]:
    """What a line of text looks like in which one number keeps changing by itself, as the time on a clock
    does: a pattern that every such line fits, and the line with the number left out. ``without`` is the
    line as the page script gave it, with "…" where the part that changes stood.

    None for a line that is not learned: more than one such part, a part that holds more than numbers, or
    a line so bare that other lines would fit it too. A number alone, with fewer than four letters beside
    it and no second number in it, says too little about what it is."""
    if without.count("…") != 1:
        return None
    before, after = without.split("…")
    if not (line.startswith(before) and line.endswith(after)) or len(line) <= len(before) + len(after):
        return None
    part = line[len(before) : len(line) - len(after)]
    if not re.fullmatch(r"[\d:.,/ -]+", part) or not re.search(r"\d", part):
        return None
    letters = sum(letter.isalpha() for letter in before + after)
    if letters < 4 and len(re.findall(r"\d+", part)) < 2:
        return None
    looks = re.sub(r"\d+", lambda _: r"\d+", re.escape(part))
    return re.compile(re.escape(before) + looks + re.escape(after)), without


# Kinds of request that are meant to stay open, or that nobody waits for an answer to.
_NEVER_END = ("eventsource", "websocket", "ping", "media")

# A frame holds a document of its own, with nodes of its own. These give back one node of a document's
# newest reading: an element that was read, or a frame that the document shows.
_NODE_OF = (
    "(asked) => (window.__cu && window.__cu.reading === asked.reading ? window.__cu.nodes[asked.at] : null)"
)
_FRAME_OF = (
    "(asked) => (window.__cu && window.__cu.reading === asked.reading ? window.__cu.frames[asked.at] : null)"
)
# The element that holds the first words of one line of the text, of a document's newest reading.
_LINE_OF = (
    "(asked) => (window.__cu && window.__cu.reading === asked.reading ? window.__cu.said[asked.at] : null)"
)
# Brings an element to the top of the window, and of every part around it that scrolls by itself.
_BRING = "(node) => node.scrollIntoView({block: 'start', inline: 'nearest', behavior: 'instant'})"
# Whether an element has come into view or was passed: it begins above the bottom of the window, and of
# every part around it that scrolls by itself.
_REACHED = """(node) => {
  let bottom = window.innerHeight;
  for (let up = node.parentElement; up; up = up.parentElement) {
    if (up === document.scrollingElement || up.scrollHeight <= up.clientHeight + 1) continue;
    const how = getComputedStyle(up).overflowY;
    if (how === 'auto' || how === 'scroll') bottom = Math.min(bottom, up.getBoundingClientRect().top + up.clientTop + up.clientHeight);
  }
  return node.getBoundingClientRect().top < bottom;
}"""
# When a document last changed, by its own clock: what a page writes when it is scrolled changes it.
_CHANGED = "() => (window.__cu ? window.__cu.changed : 0)"
_MOST_PAGES = 6  # how many pages a page is turned at one press, to bring the rest of a part into view
_MOST_AGAIN = 3  # how many times one part is shown again because the page wrote more meanwhile
_MOST_FRAMES = 12  # the frames of one page that a reading reads: a page may hold very many
_DEEPEST = 4  # a frame in a frame in a frame in a frame


def one_document(frame: Any, read: Dict[str, Any], number: int) -> Dict[str, Any]:
    """What one document's reading needs so that the readings of its frames can be put into it: where each
    element and each line is to be found again, and what is known of the document itself. ``number`` is
    the number of the reading that the document keeps its nodes under."""
    read["where"] = [(frame, at, number) for at in range(len(read["elements"]))]
    # The same for the lines of the text: the element that holds the first words of each.
    read["said"] = [(frame, at, number) for at in range(len(read["lines"]))]
    read["under"] = number
    read["read_from"] = [frame]
    for name in ("lines", "still", "ticking", "at", "stands", "stood", "came"):
        read[name] = list(read[name])
    # A document is named by when it was made and where it is from: two frames may show the same address.
    read["documents"] = [(f"{read['born']} {read['address']}", tuple(read["open"]), read["complete"])]
    read["elsewhere"], read["unread"], read["silent"], read["missing"] = [], 0, 0, []
    return read


def put_in(
    read: Dict[str, Any], frames: Sequence[Sequence[int]], held: Sequence[Optional[Dict[str, Any]]]
) -> None:
    """Put what each frame of a document holds into the reading of that document, where the frame stands.

    ``frames`` says for each frame before which element and before which line of the text it stands,
    and where the frame itself stands against what the page shows. ``held`` is what each holds: the
    reading of its own document, with its own frames put in already. A frame's elements come among
    the elements and its lines among the lines, so that the page reads as a person sees it: one page.
    What a frame holds stands where the frame does: in a frame that was scrolled past, all of it was.
    A frame that is gone holds None. One of a site that the session may not use is told by its site
    and not read, one that was given up on is counted, and one that did not answer is noted, to be
    asked again.
    """
    said: List[str] = []
    for (at, line, how), part in reversed(list(zip(frames, held))):
        if part is None:
            continue
        if "elements" not in part:
            if "site" in part:
                read["elsewhere"].append(part["site"])
            elif "silent" in part:
                read["silent"] += 1
            else:
                read["missing"].append(part["missing"])
            continue
        if how != IN_VIEW:
            part["stands"], part["stood"] = [how] * len(part["stands"]), [how] * len(part["stood"])
        longer = len(part["lines"])
        read["ticking"] = [index + longer if index >= line else index for index in read["ticking"]]
        read["ticking"] += [index + line for index in part["ticking"]]
        # How many elements stand before each line: the frame's own stand before the lines after it.
        more = len(part["elements"])
        read["at"] = [
            *read["at"][:line],
            *(before + at for before in part["at"]),
            *(before + more for before in read["at"][line:]),
        ]
        for name in ("elements", "ids", "where", "stands"):
            read[name][at:at] = part[name]
        for name in ("lines", "still", "said", "stood", "came"):
            read[name][line:line] = part[name]
        said[0:0] = part["messages"]
        # The page has changed when any of its documents has, and is on its way while any of them is.
        read["quiet"] = min(read["quiet"], part["quiet"])
        if part.get("scrolling") is not None:
            # The page was scrolled as lately as any of its documents was.
            own = read.get("scrolling")
            read["scrolling"] = part["scrolling"] if own is None else min(own, part["scrolling"])
        read["moving"] = max(read["moving"] or 0, part["moving"] or 0)
        if part["leaving"] is not None:
            read["leaving"] = (
                part["leaving"] if read["leaving"] is None else min(read["leaving"], part["leaving"])
            )
        read["documents"] += part["documents"]
        read["read_from"] += part["read_from"]
        read["more"] = read["more"] or part["more"]
        read["elsewhere"] += part["elsewhere"]
        read["unread"] += part["unread"]
        read["silent"] += part["silent"]
        read["missing"] += part["missing"]
    read["messages"] = [*read["messages"], *said]


def what_is_not_read(sites: Sequence[str], silent: int, unread: int) -> List[str]:
    """What a reading says of the parts of a page that it does not hold: frames of sites that the session
    may not use, frames that do not answer, and frames beyond the number that is read.

    One site or two are named: a form of another site inside a page is what a task may need, and the
    deployment can allow that site. More than two are not named. A page that shows parts of many sites
    shows others a moment later, and a screen that names them would be another screen each time.
    """
    notes: List[str] = []
    named = sorted(set(sites))
    if len(named) == 1:
        notes.append(
            f"A part of this page comes from {named[0]} and is not read: that site is outside the sites "
            "this session may use."
        )
    elif len(named) == 2:
        notes.append(
            f"Parts of this page come from {named[0]} and {named[1]} and are not read: those sites are "
            "outside the sites this session may use."
        )
    elif named:
        notes.append(
            "Parts of this page come from other sites and are not read: those sites are outside the sites "
            "this session may use."
        )
    if silent:
        notes.append("A part of this page does not answer and is not read.")
    if unread:
        notes.append(
            f"{unread} more frame{' of this page is' if unread == 1 else 's of this page are'} not read."
        )
    return notes


def where_it_wrote(read: Mapping[str, Any], since: int) -> Optional[int]:
    """Where a page first holds something that it did not hold at the reading of number ``since``, among
    its lines and elements in the order in which they stand. None where it holds nothing new.

    An element is new when its node has no id yet, and a line when the element that holds it was first
    read after that reading. Something that only says other words now is not new: a line that counts
    the rows of a list, a bar that says how far the page is scrolled.
    """
    order = in_order(read["at"], len(read["elements"]))
    for place, (kind, index) in enumerate(order):
        if (kind == ELEMENT and not read["ids"][index]) or (kind != ELEMENT and read["came"][index] > since):
            return place
    return None


def from_there(read: Mapping[str, Any], place: int) -> Beginning:
    """The beginning of a part that begins at ``place`` of a page as it was just read, where everything
    before that place was read before: so many lines after the last element before it."""
    order = in_order(read["at"], len(read["elements"]))
    for before in range(place - 1, -1, -1):
        kind, index = order[before]
        if kind == ELEMENT:
            return Beginning(f"e{read['ids'][index]}", place - before - 1, after=True)
    return Beginning(None, place, after=True)


_MORE_THAN_IS_READ = (
    "This page says more than can be read: its text is read as far as a reading holds, and what stands "
    "after that is not."
)

# What a page that is shown in parts is called, and what brings its other parts.
_A_PAGE = "page"
_MOVES = "The keys page_down and page_up show the next part and the one before, and end shows the last."


# Ends when the page has drawn two frames. A page that draws none, as one that nobody can see may,
# ends it by its own clock instead.
_TWO_FRAMES = """() => new Promise((done) => {
  requestAnimationFrame(() => requestAnimationFrame(() => done(true)));
  setTimeout(() => done(false), 250);
})"""

_KEYS = {
    "enter": "Enter",
    "escape": "Escape",
    "tab": "Tab",
    "page_down": "PageDown",
    "page_up": "PageUp",
    "end": "End",
}

# A menu that opens when the pointer is on its heading shows nothing of itself before. The heading and what
# it heads stand in one block: a link with a list beside it, or words with a list in them. The first script
# notes the controls of that block that nobody can see, when the heading is the only control of it that can
# be seen, and says how many they are. The second says whether one of them can be seen now.
_UNDER_A_HEADING = """(node) => {
  const ACTS = 'a[href],button,input,select,textarea,[role=menuitem],[role=link],[role=button]';
  const shows = (one) => one.getClientRects().length > 0 && getComputedStyle(one).visibility !== 'hidden';
  const block = Array.from(node.querySelectorAll(ACTS)).some((one) => !shows(one)) ? node : node.parentElement;
  const others = block ? Array.from(block.querySelectorAll(ACTS)).filter((one) => one !== node && !one.contains(node)) : [];
  const cu = window.__cu || (window.__cu = {});
  cu.unseen = others.some(shows) ? [] : others;
  return cu.unseen.length;
}"""
_ONE_IS_SEEN = """() => ((window.__cu || {}).unseen || []).some(
  (one) => one.getClientRects().length > 0 && getComputedStyle(one).visibility !== 'hidden')"""

# Turns a document: the document itself and every part of it that scrolls go a page of their own down (1)
# or up (-1), to their end ('end') or to their beginning ('top'). Says how far they went, all together:
# nothing, where each was there already. By script, and not by a key of the keyboard. A key goes to whatever
# holds the cursor: in a field of several lines it moves the cursor, in a choice it may change what is
# chosen, and where a part of the page scrolls and the page does not, it turns nothing. A list that loads
# more as it is scrolled may be any part.
_TURN = """(by) => {
  const whole = document.scrollingElement || document.documentElement;
  const parts = [whole];
  for (const node of document.querySelectorAll('*')) {
    if (node === whole || node.scrollHeight <= node.clientHeight + 1) continue;
    const how = getComputedStyle(node).overflowY;
    if (how === 'auto' || how === 'scroll') parts.push(node);
  }
  let moved = 0;
  for (const node of parts) {
    const page = node === whole ? window.innerHeight : node.clientHeight;
    const to = by === 'end' ? node.scrollHeight : by === 'top' ? 0 : node.scrollTop + by * 0.875 * page;
    const from = node.scrollTop;
    node.scrollTo({top: to, behavior: 'instant'});
    moved += Math.abs(node.scrollTop - from);
  }
  return moved;
}"""
_DOWN, _UP, _END, _TOP = 1, -1, "end", "top"
_TURNS = {"PageDown": _DOWN, "PageUp": _UP, "End": _END}

# A question that a page asks in a box of the browser's own is a screen of its own. It is no state of the
# page that asks it: its title and its address are these, whatever the page, so that no signature of a page
# takes it for that page, and no rule of the page's state lets its answer through.
QUESTION_TITLE = "A question from the page"
QUESTION_ADDRESS = "about:question"
YES, NO = "OK", "Cancel"

# A page that asks for a file opens a box of the browser's own to pick one in. That is a screen of its own
# as well: a choice among the files that the session may give, and the answer that gives none.
FILE_TITLE = "The page asks for a file"
FILE_ADDRESS = "about:file"
_MOST_FILES = 60  # of the names of a folder's files that a reading tells
_LARGEST_FILE = 100 * 1024 * 1024  # bytes of a file that a page gives and a session keeps


def safe_name(given: str) -> str:
    """A name for a file that a page gives, which leads nowhere but into the folder it is kept in: the last
    part of a path, with nothing that cannot be printed, no full stop to begin with, and no longer than a
    name may be."""
    name = re.split(r"[\\/]", given or "")[-1]
    name = "".join(letter for letter in name if letter.isprintable()).strip().lstrip(".").strip()
    return name[:150] or "file"


def written_at(file: Any) -> Optional[str]:
    """Where the browser writes a file while it arrives, as far as its driver lets that be known: the place
    the file has at its end, with an ending that says it is not all there yet. None where the driver does
    not hold that place, as another version of it may not: the file is then measured at its end."""
    held = getattr(getattr(getattr(file, "_impl_obj", None), "_artifact", None), "absolute_path", None)
    return f"{held}.crdownload" if isinstance(held, str) and held else None


CLICK = ActionSpec(
    name="click",
    description="Click one element: a link, a button, a checkbox or a row.",
    params=(ParamSpec("element", "The id of the element."),),
    effect=Effect.WRITE,
    target="element",
    # The answer that declines a question changes nothing: it is what a session answers when nobody can.
    by_target=(("answer", NO, Effect.READ),),
)
TYPE = ActionSpec(
    name="type",
    description="Replace the content of one field. Nothing is sent until a button is clicked or enter is pressed.",
    params=(
        ParamSpec("element", "The id of the field."),
        ParamSpec("text", "The text to put into the field."),
    ),
    effect=Effect.READ,
    target="element",
)
CHOOSE = ActionSpec(
    name="choose",
    description="Pick one option of a choice by the text it shows.",
    params=(ParamSpec("element", "The id of the choice."), ParamSpec("option", "The text of the option.")),
    effect=Effect.WRITE,
    target="element",
)
PRESS = ActionSpec(
    name="press",
    description=(
        "Press one key: enter, escape, tab, page_down, page_up or end. Of a page that holds more than a "
        "screen shows, page_down shows the next part, page_up the part before, and end the last part. "
        "At the end of a page the keys scroll it on: a list that loads more as it is scrolled loads its "
        "next part."
    ),
    params=(ParamSpec("key", "The name of the key."),),
    effect=Effect.WRITE,
    # Enter sends a form. The keys that turn the page and the one that moves on to the next field send
    # nothing, as typing into a field sends nothing. Escape leaves what is open, as going back does.
    by_value=(
        ("key", "page_down", Effect.READ),
        ("key", "page_up", Effect.READ),
        ("key", "end", Effect.READ),
        ("key", "tab", Effect.READ),
        ("key", "escape", Effect.NAVIGATE),
    ),
)
BACK = ActionSpec(
    name="back", description="Go back to the page before this one.", params=(), effect=Effect.NAVIGATE
)

_NOTHING_REQUESTED = "This address is outside the sites this session may use. Nothing was requested from it."
_BLOCKED = (
    "<!doctype html><html><head><title>Not allowed</title></head><body><h1>Not allowed</h1>"
    f'<p role="alert">{_NOTHING_REQUESTED}</p>'
    "</body></html>"
)
_NOT_READ = (
    "This page is outside the sites this session may use. A redirect led here. What it shows is not read, "
    "and nothing can be done on it: go back."
)
_ONLY_BACK = "this page is outside the sites this session may use: only going back is possible"


@dataclass(frozen=True, slots=True)
class SignIn:
    """How a session signs in when the application starts on its sign-in page, and how it signs out.

    The fields and the buttons are named as the page names them. ``user`` and
    ``password`` are the names under which the credentials are stored.
    """

    user_field: str = "User"
    password_field: str = "Password"
    button: str = "Sign on"
    user: str = "user"
    password: str = "password"  # pragma: allowlist secret
    sign_out: Optional[str] = None


def _cheap_stack(context: int = 1) -> List[inspect.FrameInfo]:
    """The call stack from the caller down, as ``inspect.stack`` tells it where no line of source is asked
    for: each frame with its file, its line and its function. No frame is asked for its module, and
    ``context`` is taken and not looked at."""
    frames: List[inspect.FrameInfo] = []
    frame = sys._getframe(1)  # the caller's, as the walk that this one stands in for begins
    while frame is not None:
        code = frame.f_code
        frames.append(inspect.FrameInfo(frame, code.co_filename, frame.f_lineno, code.co_name, None, None))
        frame = frame.f_back
    return frames


class _Inspect:
    """The ``inspect`` module as the browser library is given it: all of it as it is, but for the walk of
    the call stack."""

    stack = staticmethod(_cheap_stack)

    def __getattr__(self, name: str) -> Any:
        return getattr(inspect, name)


_INSPECT = _Inspect()
# The modules of the browser library that take the call stack.
_TAKE_THE_STACK = ("playwright._impl._connection", "playwright._impl._network")


def _walk_cheaply() -> List[str]:
    """Give the browser library a walk of the call stack that costs next to nothing. Returns the modules
    of the library that have it.

    The library takes the call stack at every call it gets: to say in an error which of its calls failed,
    and to tell a recording where the call was made. It takes it with ``inspect.stack``, which asks every
    frame for its file. A frame may have none: the lowest frames of a program that was started as a
    module, as a CUGA server is, and code that was written while the program ran. For each of those Python
    looks through every module that is loaded, and a server that has loaded CUGA holds near seven
    thousand. A walk cost five thousandths of a second there, and twenty-five under a tool call of the
    agent, at every call to the browser, with nothing else running meanwhile: half the time that a
    procedure took through the chat page, and three quarters on a busy machine.

    The walk that the library is given reads the same of every frame, and asks nothing. Where the
    library is built otherwise than this expects, it is left as it is."""
    given: List[str] = []
    for name in _TAKE_THE_STACK:
        module = sys.modules.get(name)
        if module is None:
            continue
        if getattr(module, "inspect", None) is inspect:
            module.inspect = _INSPECT  # type: ignore[attr-defined]
        if getattr(module, "inspect", None) is _INSPECT:
            given.append(name)
    return given


class Chromium:
    """One browser for many sessions. It is started when the first session opens.

    Each session gets a context of its own: its own cookies and storage, and
    nothing shared with another conversation.
    """

    def __init__(
        self, *, headless: bool = True, executable_path: Optional[str] = None, **launch: Any
    ) -> None:
        self._options = {"headless": headless, **launch}
        if executable_path:
            self._options["executable_path"] = executable_path
        self._playwright: Any = None
        self._browser: Any = None
        self._starting = asyncio.Lock()

    async def new_context(self) -> Any:
        async with self._starting:
            if self._browser is not None and not self._browser.is_connected():
                self._browser = (
                    None  # its process ended, killed for its memory for example: another is started
                )
            if self._browser is None:
                if self._playwright is None:
                    from playwright.async_api import async_playwright

                    _walk_cheaply()
                    self._playwright = await async_playwright().start()
                try:
                    self._browser = await self._playwright.chromium.launch(**self._options)
                except BaseException:
                    # The driver is a process of its own. Left running, every try would add one.
                    playwright, self._playwright = self._playwright, None
                    try:
                        await playwright.stop()
                    except Exception:  # noqa: BLE001, S110 - the launch's failure is the one to report
                        pass
                    raise
        return await self._browser.new_context()

    async def aclose(self) -> None:
        browser, playwright = self._browser, self._playwright
        self._browser = self._playwright = None
        if browser is not None:
            await browser.close()
        if playwright is not None:
            await playwright.stop()


def _quietly(done: "asyncio.Future") -> None:
    """For a task that nobody waits for: its failure is noted, so that nothing reports it as forgotten."""
    if not done.cancelled():
        done.exception()


@dataclass(slots=True)
class _Wants:
    """A box of the browser's own to pick a file in, which a page opened: what the page says it takes, and
    the ids of the choice among the files and of the answer that gives none."""

    box: Any
    takes: str
    choice: str
    none: str


@dataclass(slots=True)
class _Question:
    """A box of the browser's own that asks, held open: what it asks, the words in its field when it asks
    for words, and the ids of its two answers and of that field."""

    box: Any
    said: str
    words: Optional[str]
    yes: str
    no: str
    field: str


@dataclass(frozen=True, slots=True)
class _Parts:
    """A page that is shown in parts, as its newest reading holds it: the lines and the elements in the
    order in which they stand, how much of a screen each takes, how much a part may take, where the part
    that is shown begins and ends in that order, the ids of the elements, where each line is found, and
    the number of the reading."""

    order: List[Tuple[int, int]]
    takes: List[int]
    room: int
    start: int
    end: int
    ids: List[str]
    said: List[Tuple[Any, int, int]]
    reading: int


# The pictures of a page: JPEG, no larger than this, and clear enough to read the page by.
_PICTURE = {"format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 800}


class _Pictures:
    """The browser's pictures of one page, while somebody watches it.

    The browser sends a picture when it starts, and then one each time it draws the page anew: a page that
    does not change sends nothing. Each picture is answered, or the browser sends no more. A picture that
    comes while the page may show a stored secret is dropped.
    """

    def __init__(self, withheld: Callable[[], bool]) -> None:
        self._withheld = withheld
        self._cdp: Any = None
        self._new = asyncio.Event()
        self.latest: Optional[bytes] = None
        self.number = 0
        self.watchers = 0
        self.ended = False
        self.ready: Optional[asyncio.Future] = None

    async def start(self, context: Any, page: Any) -> None:
        self._cdp = await context.new_cdp_session(page)
        self._cdp.on("Page.screencastFrame", self._arrived)
        await self._cdp.send("Page.startScreencast", _PICTURE)

    def _arrived(self, frame: Dict[str, Any]) -> None:
        if self._cdp is None:
            return
        answer = asyncio.ensure_future(
            self._cdp.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})
        )
        answer.add_done_callback(_quietly)
        if self.ended or self._withheld():
            return
        self.latest = base64.b64decode(frame["data"])
        self.number += 1
        self._wake()

    def _wake(self) -> None:
        new, self._new = self._new, asyncio.Event()
        new.set()

    async def follow(self) -> AsyncIterator[bytes]:
        """The newest picture, and then each one that comes after it, until the pictures end."""
        seen = 0
        while not self.ended:
            if self.number != seen and self.latest is not None:
                seen = self.number
                yield self.latest
            else:
                await self._new.wait()

    async def again(self) -> None:
        """Ask for a picture of the page as it is now: the browser sends one each time it starts."""
        if self._cdp is not None and not self.ended:
            await self._cdp.send("Page.stopScreencast")
            await self._cdp.send("Page.startScreencast", _PICTURE)

    def end(self) -> None:
        if self.ended:
            return
        self.ended = True
        self._wake()
        cdp, self._cdp = self._cdp, None
        if cdp is not None:
            stopping = asyncio.ensure_future(cdp.detach())  # the pictures stop with the connection that asked
            stopping.add_done_callback(_quietly)


# For a model that reads pictures. The node that the page shows at a point, also inside what an element
# keeps to itself: a click at the point would reach it.
_AT = """(point) => {
  let at = document.elementFromPoint(point.x, point.y);
  while (at && at.shadowRoot) {
    const inner = at.shadowRoot.elementFromPoint(point.x, point.y);
    if (!inner || inner === at) break;
    at = inner;
  }
  return at;
}"""
# The same point as a frame's own document counts it: from the corner of what the frame shows, and by the
# frame's own measure where the page draws the frame larger or smaller than it is.
_INTO = """(frame, point) => {
  const box = frame.getBoundingClientRect(), style = getComputedStyle(frame);
  const wide = frame.offsetWidth ? box.width / frame.offsetWidth : 1;
  const high = frame.offsetHeight ? box.height / frame.offsetHeight : 1;
  return {
    x: (point.x - box.left) / (wide || 1) - frame.clientLeft - (parseFloat(style.paddingLeft) || 0),
    y: (point.y - box.top) / (high || 1) - frame.clientTop - (parseFloat(style.paddingTop) || 0),
  };
}"""
# Which element of the document's newest reading a node belongs to: the node itself, or the nearest
# thing around it that was read as an element. The words of a label stand for what the label names.
_WHICH = """(node) => {
  const cu = window.__cu;
  if (!cu || !cu.nodes) return null;
  for (let one = node; one; one = one.parentNode || one.host || null) {
    let index = cu.nodes.indexOf(one);
    if (index < 0 && one.tagName === 'LABEL' && one.control) index = cu.nodes.indexOf(one.control);
    if (index >= 0) return {at: index, reading: cu.reading};
  }
  return null;
}"""
# The node that holds the cursor of the keyboard, also inside what an element keeps to itself.
_ACTIVE = """() => {
  let active = document.activeElement;
  while (active && active.shadowRoot && active.shadowRoot.activeElement) active = active.shadowRoot.activeElement;
  return active;
}"""
_IS_READ_AS = """(node) => {
  const cu = window.__cu;
  const index = cu && cu.nodes ? cu.nodes.indexOf(node) : -1;
  return index < 0 ? null : {at: index, reading: cu.reading};
}"""
# Where the elements of a document's newest reading are drawn, all at once: a page may hold hundreds. In
# the page's own document that is where they are in the window.
_BOXES = """(asked) => {
  const cu = window.__cu;
  if (!cu || cu.reading !== asked.reading) return null;
  return asked.at.map((at) => {
    const node = cu.nodes[at];
    if (!node || !node.isConnected) return null;
    const box = node.getBoundingClientRect();
    return box.width || box.height ? {x: box.x, y: box.y, width: box.width, height: box.height} : null;
  });
}"""
_PICTURE_TRIES = 3  # for a page that moved while it was drawn
# Why no image is given of a screen, in words for the model that would have read it.
_A_BOX = "a box of the browser stands open, which is no part of the page"
_ON_ITS_WAY = "the page is on its way to another one"
_OUTSIDE = "this page is outside the sites this session may use"
_A_SECRET = "the page may show a stored secret"
_MOVED = "the page did not stand still while it was drawn"
_NOT_DRAWN = "no picture of the page could be made"


class WebEnvironment:
    """A session with a web application in a browser page.

    ``allowed`` lists the sites the session may request, as origins such as
    ``https://desk.example``. The site of ``start`` is always allowed.
    ``quiet`` is how long, in seconds, nothing may change on a page before it
    counts as settled. With ``minimized`` the session's window is minimized as
    soon as its page is made, before anything is requested.

    ``uploads`` is the folder whose files the session may give a page that
    takes a file, and ``downloads`` the folder in which a file that a page gives
    is kept, no larger than ``largest_file`` bytes. Each is a whole path.

    ``screen_limit`` is how many characters one screen shows. A page that
    holds more is shown part by part, each part as much as a screen holds:
    the keys that turn the page show the next part and the one before. The
    runtime sets it to the limit of its own screens.
    """

    kind = "web"

    def __init__(
        self,
        browser: Chromium,
        start: str,
        *,
        credentials: Optional[Callable[[str], str]] = None,
        sign_in: Optional[SignIn] = None,
        allowed: Sequence[str] = (),
        settle_timeout: float = 5.0,
        quiet: float = 0.08,
        poll: float = 0.02,
        action_timeout: float = 2.0,
        hung: float = 1.5,
        minimized: bool = False,
        uploads: Optional[str] = None,
        downloads: Optional[str] = None,
        largest_file: int = _LARGEST_FILE,
        screen_limit: int = 6000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._browser = browser
        self.screen_limit = screen_limit
        # Where the part that is shown begins, in words that hold from one reading to the next, and the
        # document that it is a part of. None where a screen shows the whole page.
        self._begins: Optional[Beginning] = None
        self._begins_in = ""
        self._parts: Optional[_Parts] = None
        # A key of this session has just moved the part: the page stands where the key left it, and
        # says nothing about where the part is to begin. And the key that goes to the end has been
        # pressed: the part that is shown next is the last, as the page is when it has settled.
        self._turned = False
        self._to_the_end = False
        # Where the page stood when the last screen of a page in parts was made, in words that hold in a
        # later reading, with its document: a page that stands there still was not scrolled since.
        self._stood: Optional[Tuple[str, Beginning]] = None
        # What a page that a screen shows whole held when it was last read: its elements, and its lines
        # with what changes by itself left out.
        self._whole: Any = None
        # The part that was shown again because the page wrote more while the part was brought through
        # the window, and how many times it was.
        self._again: Tuple[Any, int] = (None, 0)
        # The folder that the session may give a page files from, and the one it keeps the files of a page
        # in. With neither, a file field cannot be used and a file that a page gives is not kept.
        self._uploads = Path(uploads).expanduser() if uploads else None
        self._downloads = Path(downloads).expanduser() if downloads else None
        self._largest_file = largest_file
        # A box to pick a file in, while it stands open, held as a question of the page is.
        self._wanting: Optional[_Wants] = None
        # The files that a page is giving and that have not all arrived, each with its name. The ones
        # that were given up on are not waited for a second time.
        self._arriving: Dict[Any, str] = {}
        self._not_waited_for: set = set()
        self._file_began = 0.0  # when a page last began to give a file, by this process's clock
        self._start = start
        self._minimized = minimized
        self._credentials = credentials
        self._sign_in = sign_in
        self._allowed = {_origin(start), *(_origin(site) for site in allowed)}
        self._settle_timeout = settle_timeout
        self._quiet = quiet
        self._poll = poll
        self._action_timeout = action_timeout
        self._read_timeout = 0.25
        self._reads_in = 0.0  # how long the last reading took that the page answered, in seconds
        # How long a page that began to leave is waited for with no request to show for it. A page
        # stays when what it left for turns out to be a download, or nothing.
        self._leaving_timeout = 1.0
        # How long a request that does not end is waited for while the page does not change. A real page
        # kept one open for good, and another waits for a picture that never arrives: what such a page
        # shows is all there. The request is then given up on, and is not waited for a second time.
        self._hung = hung
        # The documents that were given up on before they were complete: the page's own, and those of its
        # frames. Each counts as complete from then on.
        self._left_unfinished: Set[str] = set()
        # The requests of a document's own script that were given up on, by the numbers the document gave
        # them. The document goes on holding them as under way, for as long as it is shown.
        self._given_up_on: Dict[str, frozenset] = {}
        # The frames that did not answer a reading for as long as a request is waited for. They are not
        # asked again: a frame of another site runs by itself, and one whose script never comes back
        # would hold up every reading.
        self._silent: set = set()
        self._sleep = sleep
        self._context: Any = None
        self._page: Any = None
        self._on_their_way: set = set()
        self._acted_at = 0.0  # when the page was last opened or acted on, by this process's clock
        self._moves_until = 0.0  # when what was last seen moving on the page will have stopped
        self._last_answer = 0.0  # when a request last ended, by this process's clock
        self._version = 0
        self._digest = ""
        self._ticking: Set[int] = set()  # the lines of the last reading that hold what changes by itself
        # The lines that a number was seen to keep changing in, on any page of this session: what each
        # looks like, and the line with the number left out.
        self._lines_that_go: Dict[str, Tuple["re.Pattern[str]", str]] = {}
        self._last: Optional[Observation] = None
        self._reading: Optional[asyncio.Future] = None
        # Every reading has a number of its own, and a document keeps the nodes of its newest reading under
        # that number. ``_places`` says for each id which frame holds its node, where the node is among the
        # nodes of that frame's document, and under which number the document keeps them.
        self._readings = 0
        self._asked: Dict[str, Any] = {}
        self._places: Dict[str, Tuple[Any, int, int]] = {}
        # The frames whose documents the newest reading holds: the page's own, and those of its frames
        # that were read, also one that holds nothing to act on.
        self._read_from: Tuple[Any, ...] = ()
        # A frame's reading that did not answer in time. It is not asked for a second time: the next
        # reading of the page waits for the same one.
        self._asked_of: Dict[Any, Tuple[int, "asyncio.Future"]] = {}
        # The ids of the session: the next one that no element has had, the ones of the last screen in its
        # order, and what the page has not yet been told of the ids that its nodes were given.
        self._next_id = 1
        self._named: tuple = ()
        self._untold: Optional[Dict[Any, Dict[str, Any]]] = (
            None  # for each frame, what its document was not told
        )
        self.was_opened = False
        self.sent: List[Action] = []
        self.refused_addresses: List[str] = []
        self._answered_for_them: set = set()  # addresses the guard answered with its own page
        self._typed_secrets: set = set()
        # Whether the page may show a stored secret: from the moment one is about to be typed until a
        # reading of the page finds none. No picture of the page is given meanwhile.
        self._secret_shown = False
        self._pictures: Optional[_Pictures] = None
        # Whether the page of this session is shown to its chooser in pictures: it is, from the first one
        # that is taken. A picture shows what the window shows, and the page is then turned by that.
        self._in_pictures = False
        # What the page said or asked in a box of the browser's own, since the last action.
        self._said: List[str] = []
        # A box that asks, while it stands open: the screen of that moment. A box is held open only while
        # somebody can answer it: from the first screen of the session until the session is closed.
        self._asking: Optional[_Question] = None
        self._answerable = False
        self._box_opened = asyncio.Event()
        # The first reading after an answer is another screen than the question was, whatever it holds.
        self._answered = False

    def actions(self) -> Sequence[ActionSpec]:
        return (CLICK, TYPE, CHOOSE, PRESS, BACK)

    # ── The contract ─────────────────────────────────────────────────────────

    async def open(self) -> Observation:
        self.was_opened = True
        self._no_more_questions()  # none is left of a session that was dropped with a box open
        self._context = await self._browser.new_context()
        try:
            await self._context.add_init_script(_WATCH)
            await self._context.add_init_script(_ONE_TAB)
            await self._context.route("**/*", self._guard)
            self._page = await self._context.new_page()
            self._context.on("page", self._other_tab)
            await self._guard_redirects()
            if self._minimized:
                await self._minimize()
            self._page.on("request", self._request_started)
            self._page.on("requestfinished", self._request_ended)
            self._page.on("requestfailed", self._request_ended)
            self._page.on("dialog", self._box)
            self._page.on("filechooser", self._wants_a_file)
            self._page.on("download", self._gives_a_file)
            await self._page.goto(self._start, wait_until="domcontentloaded")
            self._acted_at = time.monotonic()
            observation = await self._settle(self._settle_timeout)
            outside = self._outside(self._page.url) or self._outside(observation.address)
            if outside is not None:
                raise EnvironmentFailure(
                    f"the start page went to {outside}, which is not among the sites this session may use. "
                    "Name it as an allowed site if it belongs to the application."
                )
            if self._sign_in is not None and _named(observation, "field", self._sign_in.password_field):
                observation = await self._sign_on(observation)
            self._answerable = True
            return observation
        except BaseException:
            await self._drop()
            raise

    async def observe(self) -> Observation:
        self._require_open()
        return await self._snapshot()

    async def act(self, action: Action, *, expected_version: int) -> Observation:
        self._require_open()
        if self._asking is not None:
            return await self._answer(action, expected_version)
        if self._wanting is not None:
            return await self._give(action, expected_version)
        read = await self._read_with_its_frames()
        if self._asking is not None:
            # The page asked while it was read. Nothing was sent, and the question is the screen now.
            raise StaleObservation(expected_version, self._question().version)
        if read is None:
            raise InvalidAction("the page is on its way to another one: wait for it")
        current = self._observation(read, stable=self._is_quiet(read))
        if expected_version != current.version:
            raise StaleObservation(expected_version, current.version)
        if action.name != "back" and self._outside(read["address"]) is not None:
            raise InvalidAction(_ONLY_BACK)
        try:
            send = await self._prepare(action, current)
        except Exception as exc:  # noqa: BLE001 - nothing was sent: no outcome is unknown
            if self._asking is not None:
                raise StaleObservation(expected_version, self._question().version) from exc
            if isinstance(exc, Refused):
                raise
            raise InvalidAction(
                f"the action could not be made ready, and nothing was sent: {type(exc).__name__}"
            ) from exc
        if self._asking is not None:
            raise StaleObservation(expected_version, self._question().version)
        self._said.clear()
        try:
            await self._sent(send)
        except Exception as exc:  # noqa: BLE001 - told apart below: sent or not
            if _nothing_was_sent(exc):
                raise InvalidAction(
                    "the element could not be acted on: it is covered, hidden or still moving"
                ) from exc
            raise EnvironmentFailure(f"the action failed in the browser: {type(exc).__name__}") from exc
        self.sent.append(action)
        self._acted_at = time.monotonic()
        try:
            return await self._settle(self._settle_timeout)
        except Refused as exc:
            # The action was sent. A session that ends now refused nothing: whether it took effect is not known.
            raise EnvironmentFailure(f"the session ended after the action was sent: {exc}") from exc

    async def wait(self, *, timeout: float) -> Observation:
        self._require_open()
        return await self._settle(timeout)

    async def close(self) -> None:
        if self._page is None:
            return
        # From here on nobody can answer: a box that stands open is answered no, and so is one that the
        # sign-off opens.
        asking = self._no_more_questions()
        try:
            if asking is not None:
                try:
                    await asyncio.wait_for(asking.box.dismiss(), timeout=self._action_timeout)
                except Exception:  # noqa: BLE001, S110 - a session whose box cannot be answered is closed all the same
                    pass
            try:
                if self._sign_in is not None and self._sign_in.sign_out:
                    observation = await self._snapshot()
                    button = _named(observation, "button", self._sign_in.sign_out)
                    if button is not None:
                        node = await self._node(button)
                        await node.click(timeout=self._action_timeout * 1000, no_wait_after=True)
                        await self._settle(min(self._settle_timeout, 2.0))
            except Exception:  # noqa: BLE001 - a session that cannot sign out is closed all the same
                pass
        finally:
            # Also where the close is cut off in the middle of its sign-off: whoever stops a server gives
            # the sign-offs seconds, and the page is let go all the same.
            await self._drop()

    async def pictures(self) -> AsyncIterator[bytes]:
        """What the page shows, as JPEG pictures, for a person who watches: the newest one at once, and then
        one each time the browser draws the page anew. They end when the session ends.

        Watching sends nothing to the page and does not wait for the session's turn: the browser sends the
        pictures by itself, and only while somebody watches. No picture is given while the page may show a
        stored secret: from the moment one is about to be typed until a reading of the page finds it
        nowhere. A password field shows dots and is read as empty, so a sign-on holds the pictures back
        only until the page that comes after it is read.
        """
        self._require_open()
        pictures = self._pictures
        if pictures is None:
            pictures = self._pictures = _Pictures(lambda: self._secret_shown)
            pictures.ready = asyncio.ensure_future(pictures.start(self._context, self._page))
            pictures.ready.add_done_callback(_quietly)
        pictures.watchers += 1
        try:
            await asyncio.shield(pictures.ready)
            async for picture in pictures.follow():
                yield picture
        finally:
            pictures.watchers -= 1
            if pictures.watchers == 0 and self._pictures is pictures:
                self._pictures = None
                pictures.end()

    async def picture(self) -> Picture:
        """The page as it is now, read anew, and an image of what the browser shows of it, for a model that
        reads pictures: with the place of every element of the reading that the window shows. The page
        is read as it is for an action, with every frame that answers in the time that an action is given.

        Taking it changes nothing on the page: nothing is put into the document, and nothing is sent.
        The image shows nothing that the reading keeps back. None is given while the page may show a
        stored secret, of a page outside the sites this session may use, and of a page that is on its
        way to another one: the screen is then told without an image, with the reason. A frame that
        the reading does not hold, as one of another site, is painted over. A box of the browser's
        own is no part of the page, so the screen of a question has no image either: its answers are
        what the keys enter and escape stand for, as in a browser.
        """
        self._require_open()
        self._in_pictures = True
        why = _NOT_DRAWN
        for again in range(_PICTURE_TRIES):
            # The page is read as it is for an action: a frame that answers a moment late is waited for,
            # as long as an action is given. A picture of a page without its frame is of another screen
            # than the one that an action on it is held against, and it shows nothing in the frame to act
            # on. A page that moved while it was drawn was read a moment ago: it is not waited for again.
            read = await (self._read() if again else self._read_with_its_frames())
            if self._asking is not None:
                asking = self._asking
                return Picture(
                    self._question(),
                    withheld=_A_BOX,
                    keys={"enter": asking.yes, "escape": asking.no},
                    cursor=asking.field if asking.words is not None else None,
                )
            if self._wanting is not None:
                wanting = self._wanting
                return Picture(
                    self._asks_for_a_file(),
                    withheld=_A_BOX,
                    keys={"escape": wanting.none},
                    cursor=wanting.choice,
                )
            observation = self._observation(read, stable=read is not None and self._is_quiet(read))
            if read is None:
                return Picture(observation, withheld=_ON_ITS_WAY)
            if self._outside(read["address"]) is not None or self._outside(self._page.url) is not None:
                return Picture(observation, withheld=_OUTSIDE)
            if self._secret_shown:
                return Picture(observation, withheld=_A_SECRET)
            drawing = asyncio.ensure_future(self._drawn(observation))
            await asyncio.wait({drawing}, timeout=max(self._action_timeout, 4.0))
            if not drawing.done():
                drawing.add_done_callback(_quietly)  # not ended: what is abandoned half-way holds up the page
                return Picture(observation, withheld=_NOT_DRAWN)
            if drawing.exception() is not None:
                self._require_open()
                return Picture(observation, withheld=_NOT_DRAWN)
            drawn = drawing.result()
            if drawn is not None:
                return drawn
            why = _MOVED
            await self._sleep(self._poll)
        return Picture(observation, withheld=why)

    async def _drawn(self, observation: Observation) -> Optional[Picture]:
        """An image of the page with the places of ``observation``'s elements. None when an element, or a
        frame that is painted over, was somewhere else after the image was taken than before: the image
        and the places would not be of one moment."""
        main = self._page.main_frame
        kept = [(one.id, *self._places[one.id]) for one in observation.elements if one.id in self._places]
        own = [(one, at, reading) for one, frame, at, reading in kept if frame is main]
        nodes: Dict[str, Any] = {}

        async def found(element: Element) -> None:
            try:
                nodes[element.id] = await self._node(element)
            except InvalidAction:
                pass  # gone since the reading: it has no place

        # What a frame holds is asked for one by one: the browser counts its place through the frames.
        in_frames = {one for one, frame, _, _ in kept if frame is not main}
        await asyncio.gather(*(found(one) for one in observation.elements if one.id in in_frames))
        framed = [one.id for one in observation.elements if one.id in nodes]

        async def where() -> Dict[str, Any]:
            places: Dict[str, Any] = {}
            for reading in sorted({reading for _, _, reading in own}):
                asked = [(one, at) for one, at, read in own if read == reading]
                boxes = await main.evaluate(_BOXES, {"reading": reading, "at": [at for _, at in asked]})
                places.update({one: box for (one, _), box in zip(asked, boxes or [])})
            boxes = await asyncio.gather(*(nodes[one].bounding_box() for one in framed))
            places.update(dict(zip(framed, boxes)))
            return places

        before = await where()
        covered = await self._not_read()
        cursor = await self._cursor()
        # As the browser draws it, one pixel of the image for one of the page, whatever the screen of the
        # machine is like. The cursor of a field is not in it, as it is in no picture that the browser's
        # driver takes: it blinks, and the model's own loop takes its pictures the same way.
        image = await self._page.screenshot(type="png", scale="css", timeout=self._action_timeout * 1000)
        # The frames to paint over are read again after the image as the places are. One that came or moved
        # while the image was taken, on a page whose elements stayed where they were, would be in the image
        # with nothing painted over it.
        if await where() != before or await self._not_read() != covered:
            return None
        width, height = size_of(image)
        places: Dict[str, Box] = {}
        for one, box in before.items():
            shown = (
                Box(box["x"], box["y"], box["width"], box["height"]).within(width, height) if box else None
            )
            if shown is not None:
                places[one] = shown
        over = [box for box in (one.within(width, height) for one in covered) if box is not None]
        return Picture(observation, painted(image, over), width, height, places, cursor=cursor)

    async def _not_read(self) -> List[Box]:
        """Where the page shows the frames that its newest reading does not hold: those of a site that the
        session may not use, those that did not answer, and those beyond the number that is read. What
        they show is in no reading, so it is in no image either."""
        boxes: List[Box] = []
        for frame in self._page.frames:
            # A frame that was read and has gone to a site that the session may not use since then shows
            # what no reading holds.
            read = frame in self._read_from and self._outside(frame.url) is None
            if frame is self._page.main_frame or read:
                continue
            try:
                box = await (await frame.frame_element()).bounding_box()
            except Exception:  # noqa: BLE001 - told apart below
                if frame.is_detached():
                    continue  # gone since the frames were listed
                raise  # it is there, and where it is cannot be told: no image is given
            if box:
                boxes.append(Box(box["x"], box["y"], box["width"], box["height"]))
        return boxes

    def _read_as(self) -> Dict[Tuple[Any, int, int], str]:
        """The id of each element of the newest reading, by where its node is kept."""
        return {place: element for element, place in self._places.items()}

    async def _cursor(self) -> Optional[str]:
        """The id of the element that holds the cursor of the keyboard, when it is one of the reading."""
        frame = self._page.main_frame
        for _ in range(_DEEPEST + 1):
            node = (await frame.evaluate_handle(_ACTIVE)).as_element()
            if node is None:
                return None
            inner = await node.content_frame()
            if inner is None:
                read = await node.evaluate(_IS_READ_AS)
                return self._read_as().get((frame, read["at"], read["reading"])) if read else None
            if inner not in self._read_from:
                return None
            frame = inner
        return None

    async def at(self, x: float, y: float) -> Optional[str]:
        """The id of the element at a point of the page as the browser draws it now: the innermost element
        of the newest reading that a click at the point would reach, through the frames that were read
        with the page. None when nothing that was read as an element is there: plain text, something
        that lies over the element, a frame that is not read, or a box of the browser's own.

        Nothing is sent to the page, and nothing is read anew: the ids are those of the newest reading.
        """
        self._require_open()
        if self._asking is not None or self._wanting is not None:
            return None
        frame, point = self._page.main_frame, {"x": x, "y": y}
        try:
            for _ in range(_DEEPEST + 1):
                node = (await self._in_time(frame.evaluate_handle(_AT, point))).as_element()
                if node is None:
                    return None
                inner = await self._in_time(node.content_frame())
                if inner is None:
                    read = await self._in_time(node.evaluate(_WHICH))
                    return self._read_as().get((frame, read["at"], read["reading"])) if read else None
                if inner not in self._read_from:
                    return None
                point = await self._in_time(node.evaluate(_INTO, point))
                frame = inner
        except Exception:  # noqa: BLE001 - a page that went away, or does not answer, holds nothing at a point
            self._require_open()
        return None

    def drop(self) -> None:
        """End the session without telling the application, as a lost connection does."""
        self._page = None
        self._end_pictures()
        context, self._context = self._context, None
        self._forget_reading()
        if context is not None:
            closing = asyncio.get_running_loop().create_task(context.close())
            closing.add_done_callback(lambda task: task.exception())

    # ── Inside ───────────────────────────────────────────────────────────────

    def _forget_reading(self) -> None:
        reading, self._reading = self._reading, None
        if reading is not None:
            reading.add_done_callback(lambda done: done.cancelled() or done.exception())

    def _request_started(self, request: Any) -> None:
        if request.resource_type in _NEVER_END:
            return  # a line that is meant to stay open tells nothing about what the page shows
        self._on_their_way.add(request)

    def _request_ended(self, request: Any) -> None:
        if request in self._on_their_way:
            self._on_their_way.discard(request)
            self._last_answer = time.monotonic()

    def _box(self, box: Any) -> None:
        """The page opened a box of the browser's own, and waits until it is answered.

        A box that only says something is closed, and what it said is kept for the next reading.
        A box that asks is held open: it is the screen until somebody answers it, and saying yes is
        an action that the gate decides on like any other. Where nobody can answer, while the
        session is opened or closed, it is answered no: saying yes would let a change through that
        nobody was shown. The question and its answer are then kept for the next reading, so nobody
        takes the action for done.
        """
        said = " ".join(str(box.message).split())
        if box.type == "alert":
            self._said.append(f'The page said: "{said}"')
            answer = box.accept()
        elif box.type == "beforeunload":
            answer = box.accept()  # the page may be left
        elif self._answerable and self._asking is None:
            # A box that asks for words offers some. Its answers get ids that no element of the session has had.
            words = str(box.default_value or "") if box.type == "prompt" else None
            first, self._next_id = self._next_id, self._next_id + 3
            self._asking = _Question(
                box, said, words, yes=f"e{first}", no=f"e{first + 1}", field=f"e{first + 2}"
            )
            self._box_opened.set()
            return
        else:
            self._said.append(f'The page asked: "{said}" It was answered no.')
            answer = box.dismiss()
        answering = asyncio.ensure_future(answer)
        answering.add_done_callback(lambda done: done.cancelled() or done.exception())

    def _to_give(self) -> List[str]:
        """The names of the files that the session may give a page: the ones that stand in its folder. No
        folder in it, no file that is kept out of sight, and no name that leads out of the folder."""
        if self._uploads is None:
            return []
        try:
            folder = self._uploads.resolve()
            return sorted(
                one.name
                for one in self._uploads.iterdir()
                if not one.name.startswith(".") and one.is_file() and one.resolve().parent == folder
            )
        except OSError:
            return []

    def _offered(self) -> Tuple[Tuple[str, ...], List[str]]:
        """The files that a reading names as the options of a choice, and what it says of the rest. A
        file that is not named is chosen by its name all the same, as an option of a long list is."""
        files = self._to_give()
        if len(files) <= _MOST_FILES:
            return tuple(files), []
        return tuple(files[:_MOST_FILES]), [
            f"The folder of files to give holds {len(files)} files. The first {_MOST_FILES} are listed, and "
            "any one of them all is chosen by its name."
        ]

    def _file_named(self, name: Any) -> Path:
        if self._uploads is None or name not in self._to_give():
            raise InvalidAction(f"the folder that this session takes files from has no file {name!r}")
        return self._uploads / name

    def _wants_a_file(self, box: Any) -> None:
        """The page opened a box of the browser's own to pick a file in: a click on a file field, on a button
        that stands for one that nobody sees, or on one that makes a field for the moment.

        It is held as a screen, with the choice among the files that the session may give. Where there
        is no folder to take one from, none is given and the next reading says so. A browser opens such
        a box only for a click, so none opens while nobody acts.
        """
        if self._uploads is None:
            self._said.append(
                "The page asked for a file. This session has no folder of files to give: none was given."
            )
            return
        first, self._next_id = self._next_id, self._next_id + 2
        wanting = self._wanting = _Wants(box, takes="", choice=f"e{first}", none=f"e{first + 1}")

        async def what_it_takes() -> None:
            wanting.takes = " ".join(str(await box.element.get_attribute("accept") or "").split())

        asking = asyncio.ensure_future(what_it_takes())
        asking.add_done_callback(_quietly)

    def _who_asks(self) -> str:
        """The page that asks, named as it was last read. One that came since then is named by its address."""
        last, address = self._last, self._page.url if self._page is not None else ""
        if last is not None and last.address == hide(address, self._typed_secrets):
            return f'The page "{last.title}"'
        return f"The page at {address}"

    def _asks_for_a_file(self) -> Observation:
        """The screen while the page asks for a file: the choice among the files that the session may give,
        and the answer that gives none. Its title and its address are the same whatever the page, as those
        of a question are."""
        wanting = self._wanting
        assert wanting is not None

        def shown(text: str) -> str:
            return hide(text, self._typed_secrets)

        files, more = self._offered()
        elements = [
            Element(wanting.choice, "choice", "File", "", True, files),
            Element(wanting.none, "answer", NO),
        ]
        messages = [*map(shown, self._said), shown(f"{self._who_asks()} asks for a file."), *more]
        body = "The page asks for a file." + (f" It takes: {wanting.takes}." if wanting.takes else "")
        digest = content_digest(FILE_TITLE, FILE_ADDRESS, elements, messages, body)
        if digest != self._digest:
            self._version += 1
            self._digest = digest
        return make_observation(
            version=self._version,
            stable=True,
            title=FILE_TITLE,
            address=FILE_ADDRESS,
            elements=elements,
            messages=messages,
            body=body,
            digest=digest,
        )

    async def _give(self, action: Action, expected_version: int) -> Observation:
        """Give the page the file it asks for, or none. Nothing else is done meanwhile: what the page does
        next depends on the answer."""
        wanting = self._wanting
        assert wanting is not None
        current = self._asks_for_a_file()
        if expected_version != current.version:
            raise StaleObservation(expected_version, current.version)
        aimed = (
            current.element(str(action.args.get("element"))) if action.name in ("click", "choose") else None
        )
        file: Optional[Path] = None
        if action.name == "choose" and aimed is not None and aimed.id == wanting.choice:
            file = self._file_named(action.args.get("option"))
        elif action.name != "click" or aimed is None or aimed.id != wanting.none:
            raise InvalidAction(
                f"the page asks for a file: choose one of the files, or click the answer {NO}. Nothing else "
                "can be done until then"
            )
        self._said.clear()
        self._wanting = None
        self._answered = True
        if file is not None:
            try:
                await wanting.box.set_files(str(file), timeout=self._action_timeout * 1000)
            except Exception as exc:  # noqa: BLE001 - whether the page got the file is not known
                raise EnvironmentFailure(
                    f"the file could not be given in the browser: {type(exc).__name__}"
                ) from exc
        given = "None was given." if file is None else f'It was given "{file.name}".'
        self._said.insert(0, f"The page asked for a file. {given}")
        self.sent.append(action)
        self._acted_at = time.monotonic()
        try:
            return await self._settle(self._settle_timeout)
        except Refused as exc:
            raise EnvironmentFailure(f"the session ended after the action was sent: {exc}") from exc

    def _gives_a_file(self, file: Any) -> None:
        """The page gives a file: a link that its server or the link itself says is to be kept, or a file that
        its script made. The page stays where it is. The file is kept when it has all arrived, and the
        reading after that says under which name."""
        keeping = asyncio.ensure_future(self._keep(file))
        self._arriving[keeping] = safe_name(file.suggested_filename)
        self._file_began = time.monotonic()

        def kept(done: "asyncio.Future") -> None:
            self._arriving.pop(done, None)
            self._not_waited_for.discard(done)
            _quietly(done)

        keeping.add_done_callback(kept)

    async def _keep(self, file: Any) -> None:
        name = safe_name(file.suggested_filename)
        if self._downloads is None:
            self._said.append(
                f'The page gave a file, "{name}". This session keeps no files: it was not kept.'
            )
            await file.cancel()
            return
        taken: Optional[Path] = None
        try:
            arrived = await self._arrived(file)
            if arrived is None:
                self._said.append(
                    f'The page gave a file, "{name}". It is larger than this session keeps, and was not kept.'
                )
                return
            size = os.path.getsize(arrived)
            self._downloads.mkdir(parents=True, exist_ok=True)
            stem, ending = os.path.splitext(name)
            kept, number = self._downloads / name, 1
            while taken is None:
                # A file that is there is not written over: the next one of its name gets a number. The
                # name is taken here, before anything is waited for: two files of one name that arrive
                # together would each have found it free.
                try:
                    kept.touch(exist_ok=False)
                    taken = kept
                except FileExistsError:
                    number += 1
                    kept = self._downloads / f"{stem} ({number}){ending}"
            await file.save_as(str(taken))
        except Exception as exc:  # noqa: BLE001 - told below, whatever kept the file from being kept
            if taken is not None:
                taken.unlink(missing_ok=True)  # the name that was taken is given back
            self._said.append(
                f'The page gave a file, "{name}", and it could not be kept: {type(exc).__name__}.'
            )
            return
        self._said.append(f'The page gave a file. It is kept as "{taken.name}": {size} bytes.')

    async def _arrived(self, file: Any) -> Optional[Path]:
        """Where a file that a page gives stands when it has all arrived. None for one that is larger than
        the session keeps: what arrived of it is taken off the disk.

        The browser's driver tells the size of a file at its end only, and a file with no end, or one
        of very many bytes, had filled the disk by then. So the file is measured while it grows, where
        the browser writes it, and is given up on as soon as it is too large.
        """
        whole = asyncio.ensure_future(file.path())
        growing = written_at(file)
        while not whole.done():
            await asyncio.wait({whole}, timeout=0.25)
            if whole.done() or growing is None:
                continue
            try:
                so_far = os.path.getsize(growing)
            except OSError:
                continue  # not begun, or just moved to the place it has at its end
            if so_far > self._largest_file:
                whole.add_done_callback(_quietly)
                await file.cancel()
                return None
        arrived = whole.result()
        if os.path.getsize(arrived) > self._largest_file:
            await file.delete()
            return None
        return arrived

    def _no_more_questions(self) -> Optional[_Question]:
        """From here on no box is held open. Returns the one that stood open, not yet answered."""
        asking, self._asking, self._answerable = self._asking, None, False
        self._wanting = None  # a box to pick a file in holds nothing up: it is let go
        self._box_opened.clear()
        return asking

    def _question(self) -> Observation:
        """The screen while the page asks: its answers as elements, the question as its text, and as a
        message that says which page asks. A person who is asked to approve an answer is shown the text of
        the screen, and a profile knows a question by its message. Its title and its address are the same
        for every question, so it is no state of the page that asks."""
        asking = self._asking
        assert asking is not None

        def shown(text: str) -> str:
            return hide(text, self._typed_secrets)

        asks = self._who_asks()
        elements = [Element(asking.yes, "answer", YES), Element(asking.no, "answer", NO)]
        if asking.words is not None:
            elements.insert(0, Element(asking.field, "field", "Answer", shown(asking.words), True))
        messages = [*map(shown, self._said), shown(f'{asks} asks: "{asking.said}"')]
        body = shown(asking.said)
        digest = content_digest(QUESTION_TITLE, QUESTION_ADDRESS, elements, messages, body)
        if digest != self._digest:
            self._version += 1
            self._digest = digest
        return make_observation(
            version=self._version,
            stable=True,  # the page stands still until it is answered
            title=QUESTION_TITLE,
            address=QUESTION_ADDRESS,
            elements=elements,
            messages=messages,
            body=body,
            digest=digest,
        )

    async def _answer(self, action: Action, expected_version: int) -> Observation:
        """Answer the question that stands open, or put words into its field. Nothing else can be done:
        the page takes nothing in until it is answered."""
        asking = self._asking
        assert asking is not None
        current = self._question()
        if expected_version != current.version:
            raise StaleObservation(expected_version, current.version)
        aimed = current.element(str(action.args.get("element"))) if action.name in ("click", "type") else None
        if action.name == "type" and aimed is not None and aimed.id == asking.field:
            text = action.args.get("text")
            if isinstance(text, Secret):
                if self._credentials is None:
                    raise InvalidAction("the action carries a secret and no credentials were given")
                text = self._credentials(text.name)
                self._typed_secrets.add(text)
                self._secret_shown = True  # no picture of the page until a reading finds it nowhere
            if not isinstance(text, str):
                raise InvalidAction("text must be a string")
            asking.words = text
            self.sent.append(action)
            return self._question()
        if action.name != "click" or aimed is None or aimed.id not in (asking.yes, asking.no):
            raise InvalidAction(
                f"the page waits for an answer to its question: click the answer {YES} or the answer {NO}. "
                "Nothing else can be done until then"
            )
        yes = aimed.id == asking.yes
        told = "no" if not yes else "yes" if asking.words is None else f'"{asking.words}"'
        # The box is no longer held before it is answered: the page may ask again at once.
        self._said.clear()
        self._asking = None
        self._box_opened.clear()
        self._answered = True
        try:
            if not yes:
                await asking.box.dismiss()
            elif asking.words is None:
                await asking.box.accept()
            else:
                await asking.box.accept(asking.words)
        except Exception as exc:  # noqa: BLE001 - whether the page was answered is not known
            raise EnvironmentFailure(f"the answer failed in the browser: {type(exc).__name__}") from exc
        self._said.insert(0, f'The page asked: "{asking.said}" It was answered {told}.')
        self.sent.append(action)
        self._acted_at = time.monotonic()
        try:
            return await self._settle(self._settle_timeout)
        except Refused as exc:
            raise EnvironmentFailure(f"the session ended after the action was sent: {exc}") from exc

    async def _sent(self, send: Callable[[], Awaitable[None]]) -> None:
        """Send an action, and come back when it is done or when the page asks a question: the click that
        opens a box of the browser's own does not end before the box is answered."""
        sending = asyncio.ensure_future(send())
        try:
            done = await self._until(sending, None)
        except BaseException:
            # Whoever asked has given up. The browser's driver has the action all the same, and goes on trying
            # it for as long as the action's own limit lasts: a button that was covered may be clicked when
            # its cover goes. The action is seen out here, so that whatever it does to the page, it has done
            # by the time this comes back, and nothing is done to the page after that.
            await asyncio.wait({sending}, timeout=self._action_timeout + 0.5)
            sending.add_done_callback(_quietly)
            raise
        if done:
            sending.result()  # what the action raised, if it raised
        else:
            # The box stands open. What was sent reached the page, and ends when the box is answered, or at
            # its own limit before that: neither is a failure of the action.
            sending.add_done_callback(_quietly)

    async def _until(self, waited: "asyncio.Future", limit: Optional[float]) -> bool:
        """Wait for ``waited`` for at most ``limit`` seconds, and no longer than until the page asks a
        question: a page that asks stands still, and answers nothing before it is answered. True when
        ``waited`` is done."""
        asked = asyncio.ensure_future(self._box_opened.wait())
        try:
            await asyncio.wait({waited, asked}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        finally:
            asked.cancel()
        return waited.done()

    def _other_tab(self, page: Any) -> None:
        """A tab other than the session's opened, in a way the page's own script could not turn into the
        session's tab. It is closed at once, and the next reading says so."""
        if page is self._page:
            return
        address = page.url if page.url not in ("", "about:blank") else "an address not yet known"
        self._said.append(f"Another tab opened, at {address}. This session works in one tab: it was closed.")
        closing = asyncio.ensure_future(page.close())
        closing.add_done_callback(_quietly)

    def _require_open(self) -> None:
        if self._page is None or self._page.is_closed():
            raise SessionClosed("the session is not open")

    async def _minimize(self) -> None:
        """Minimize the window of the session's page. The page goes on as one that is shown: it draws, and
        its pictures can be watched. A window that cannot be minimized is left as it is."""
        try:
            cdp = await self._context.new_cdp_session(self._page)
            try:
                window = await cdp.send("Browser.getWindowForTarget")
                await cdp.send(
                    "Browser.setWindowBounds",
                    {"windowId": window["windowId"], "bounds": {"windowState": "minimized"}},
                )
            finally:
                await cdp.detach()
        except Exception:  # noqa: BLE001, S110 - the session works the same with its window shown
            pass

    def _end_pictures(self) -> None:
        pictures, self._pictures = self._pictures, None
        if pictures is not None:
            pictures.end()

    def _shows_secret(self, shows: bool) -> None:
        """Note whether the newest reading of the page found a stored secret. When it no longer does, the
        browser is asked for a picture of the page as it is: the ones it sent meanwhile were dropped."""
        was, self._secret_shown = self._secret_shown, shows
        if was and not shows and self._pictures is not None:
            asking = asyncio.ensure_future(self._pictures.again())
            asking.add_done_callback(_quietly)

    async def _drop(self) -> None:
        context, self._context, self._page = self._context, None, None
        self._end_pictures()
        self._forget_reading()
        if context is not None:
            try:
                await context.close()
            except Exception:  # noqa: BLE001 - a context that fails to close is gone all the same
                pass

    async def _guard(self, route: Any) -> None:
        """Let a request through unless it would take the page itself to a site that is not allowed."""
        request = route.request
        navigation = request.is_navigation_request()
        try:
            leaving = navigation and request.frame.parent_frame is None
        except Exception:  # noqa: BLE001 - told apart below
            # A new page makes its first request before its frame exists, and Playwright cannot name the
            # frame then. Such a navigation is held to the allowed sites as well.
            leaving = navigation
        try:
            if leaving and _origin(request.url) not in self._allowed:
                self.refused_addresses.append(request.url)
                self._answered_for_them.add(request.url)
                await route.fulfill(status=403, content_type="text/html", body=_BLOCKED)
            else:
                await route.continue_()
        except Exception:  # noqa: BLE001 - the page or the session went away while the request waited
            pass

    async def _guard_redirects(self) -> None:
        """Hold the address that a redirect leads to against the allowed sites as well.

        Playwright asks ``_guard`` about a request once: about the address that a link, a form or a
        script names, and not about the one that the answer sends the browser on to. So an allowed
        address could send the page to a site that is not allowed. That site's page was not read, but
        it ran in the session's tab: it could ask a question in a box of the browser's own, and send a
        form of its own making to the application, with nobody asked.

        The browser itself stops before every request for a document, when it is asked to over a
        connection of its own to the page, and says which of them follows a redirect. One that follows
        a redirect and would take the page itself to a site that is not allowed is answered here as
        ``_guard`` answers a first request: with the page that says so, and with nothing asked of that
        site. Every other request goes on as it was.
        """
        cdp = await self._context.new_cdp_session(self._page)
        # The frame of the page itself, as the browser names it. It is asked for now: while a request waits
        # for its answer here, the page answers nothing.
        whole = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]

        async def asked(paused: Dict[str, Any]) -> None:
            address = paused["request"]["url"]
            # A frame may be sent to another site, as it may be given one: what it holds is not read.
            leaving = (
                "redirectedRequestId" in paused
                and paused.get("frameId") == whole
                and self._outside(address) is not None
            )
            try:
                if not leaving:
                    await cdp.send("Fetch.continueRequest", {"requestId": paused["requestId"]})
                    return
                self.refused_addresses.append(address)
                self._answered_for_them.add(address)
                await cdp.send(
                    "Fetch.fulfillRequest",
                    {
                        "requestId": paused["requestId"],
                        "responseCode": 403,
                        "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                        "body": base64.b64encode(_BLOCKED.encode("utf-8")).decode("ascii"),
                    },
                )
            except Exception:  # noqa: BLE001 - the page or the session went away while the request waited
                pass

        cdp.on("Fetch.requestPaused", asked)
        await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]})

    async def _sign_on(self, observation: Observation) -> Observation:
        assert self._sign_in is not None
        if self._credentials is None:
            raise EnvironmentFailure("the application asks for a sign-on and no credentials were given")
        for name, secret in (
            (self._sign_in.user_field, self._sign_in.user),
            (self._sign_in.password_field, self._sign_in.password),
        ):
            element = _named(observation, "field", name)
            if element is None:
                raise EnvironmentFailure(f"the sign-on page has no field {name!r}")
            value = self._credentials(secret)
            if secret == self._sign_in.password:
                self._typed_secrets.add(value)  # no page and no address shows it from here on
                self._secret_shown = True  # nor a picture, until a reading finds it nowhere
            await (await self._node(element)).fill(value, timeout=self._action_timeout * 1000)
        button = _named(observation, "button", self._sign_in.button)
        if button is None:
            raise EnvironmentFailure(f"the sign-on page has no button {self._sign_in.button!r}")
        await (await self._node(button)).click(timeout=self._action_timeout * 1000, no_wait_after=True)
        self._acted_at = time.monotonic()
        after = await self._settle(self._settle_timeout)
        if _named(after, "field", self._sign_in.password_field) is None:
            return after
        if not after.stable:
            # The answer has not come: checking a password can take its time. A refusal keeps every
            # conversation from the application for a long while, so only an answer is taken for one.
            raise EnvironmentFailure(
                f"the sign-on was not answered in time: the page had not settled after {self._settle_timeout:g} "
                "seconds"
            )
        raise SignOnRefused("the sign-on was refused")

    async def _prepare(self, action: Action, current: Observation) -> Callable[[], Awaitable[None]]:
        """Check the action against the page and return what sends it. Nothing is sent here."""
        limit = self._action_timeout * 1000
        if action.name == "back":
            return self._go_back
        if action.name == "press":
            key = _KEYS.get(str(action.args.get("key")))
            if key is None:
                raise InvalidAction(f"unknown key {action.args.get('key')!r}")
            if key in _TURNS:
                return lambda: self._turn(_TURNS[key])
            return lambda: self._page.keyboard.press(key)
        if action.name not in ("click", "type", "choose"):
            raise InvalidAction(f"unknown action {action.name!r}")
        element = current.element(str(action.args.get("element")))
        if element is None:
            raise InvalidAction(f"no element {action.args.get('element')!r} on this page")
        node = await self._node(element)
        if action.name == "click":
            heads = bool(await self._in_time(node.evaluate(_UNDER_A_HEADING)))
            return lambda: self._click(node, element, limit, heads)
        if action.name == "type":
            if element.role != "field" or not element.editable:
                raise InvalidAction(f"{element.role} {element.name!r} cannot be typed into")
            text = action.args.get("text")
            if isinstance(text, Secret):
                if self._credentials is None:
                    raise InvalidAction("the action carries a secret and no credentials were given")
                text = self._credentials(text.name)
                self._typed_secrets.add(text)
                self._secret_shown = True  # no picture of the page until a reading finds it nowhere
            if not isinstance(text, str):
                raise InvalidAction("text must be a string")
            return lambda: node.fill(text, timeout=limit)
        if element.role != "choice" or not element.editable:
            raise InvalidAction(f"{element.role} {element.name!r} is not a choice")
        option = action.args.get("option")
        if not isinstance(option, str):
            raise InvalidAction("option must be a string")
        if await self._in_time(node.evaluate("(node) => node.tagName === 'INPUT' && node.type === 'file'")):
            file = self._file_named(option)
            return lambda: node.set_input_files(str(file), timeout=limit)
        options = await self._in_time(
            node.evaluate("(node) => Array.from(node.options).map((o) => o.textContent.trim())")
        )
        if option not in options:
            raise InvalidAction(f"{element.name!r} has no option {option!r}")
        return lambda: node.select_option(label=option, timeout=limit)

    async def _in_time(self, asked: Awaitable[Any]) -> Any:
        """What a script of the page answers, waited for no longer than an action is.

        A document whose script never comes back answers nothing, and neither does one that is on its
        way to another. Nothing that is asked of a page is waited for without a limit: an action that
        never comes back holds its session for good. What was asked is not ended when the time is up:
        an answer that is abandoned half-way holds up whoever abandons it.
        """
        answering = asyncio.ensure_future(asked)
        await asyncio.wait({answering}, timeout=self._action_timeout)
        if not answering.done():
            answering.add_done_callback(_quietly)
            raise TimeoutError("the page did not answer in time")
        return answering.result()

    async def _click(self, node: Any, element: Element, limit: float, heads: bool) -> None:
        """Click an element. Where it is the heading of a menu that opens when the pointer is on it, the
        pointer is put on it first, and when that shows the menu, the menu is what the click gave.

        The items of such a menu are hidden until the pointer comes, so no reading holds them, and a
        heading that is a link led away from the menu that was wanted. No action is added for it: a
        second click on the heading, with its menu open, clicks it. ``heads`` says that the element is
        the one control of its block that can be seen, with others in it that cannot.
        """
        if heads:
            await node.hover(timeout=limit)
            # A menu that a rule of the page's style opens is there at once. One that the page's script
            # opens may take a moment.
            for _ in range(8):
                if await self._in_time(node.evaluate(_ONE_IS_SEEN)):
                    self._said.append(
                        f'The pointer is on {element.role} "{element.name}", and that showed what was hidden '
                        "there: nothing was clicked."
                    )
                    return
                await self._sleep(0.05)
        # The click returns once it is done. What it causes, a new page or a request, is waited for by the
        # settle rule with its own limit, so a slow answer is "not settled yet" and not a failure.
        await node.click(timeout=limit, no_wait_after=True)

    async def _turn(self, by: Any) -> None:
        """Show another part of a page that is shown in parts: the next one, the one before, or the last.

        The next part begins exactly where this one ends, and the one before ends exactly where this
        one begins, however much of the page the window of the browser shows: a page that was turned
        by the height of that window left out what a screen had no room for, and showed twice what it
        had. The page itself is turned along, so that it shows what the screen does. A page that a
        screen shows whole has nothing more to show, and is turned on for what it does when it is
        scrolled. At the beginning of a page the page is taken there, and at its end it is turned on
        to its end: a list that loads more as it is scrolled loads it.

        Before a part is left for the next, the rest of it is brought through the window. Many pages
        write what stands further down only when it comes into view, and a part may be longer than
        the window: taken from the beginning of one part to the beginning of the next, the page would
        never show what stands between, and never write it. Where the page writes something on the
        way, the screen goes on with that, and not with the part after this one.
        """
        if self._in_pictures:
            # Shown in pictures, a page is turned by what a picture shows: the window. A part of a page is
            # as much as a screen of text holds, which may be several windows: turned by parts, the page
            # would never show its chooser what stands between the top of one part and the next.
            await self._scroll(by)
            return
        held = self._parts
        self._turned = True
        if by == _END:
            self._to_the_end = True
            await self._scroll(_END)
            return
        if held is None:
            await (self._on() if by == _DOWN else self._scroll(by))
            return
        if by == _DOWN:
            # What comes after the part is found before the page is turned: once the page is read
            # again on the way, it keeps its nodes under another number, and the page was left
            # where the turning had taken it.
            node = await self._found(held, held.end) if held.end < len(held.order) else None
            if await self._wrote_more(held, node):
                return
            if held.end >= len(held.order):
                await self._scroll(_END)
                return
            start = held.end
        else:
            if held.start <= 0:
                await self._scroll(_TOP)
                return
            start = fill_back(held.takes, held.room, held.start)
            node = await self._found(held, start)
        self._begins = beginning_of(held.order, held.ids, start)
        if node is not None:
            await self._if_it_answers(node.evaluate(_BRING), None)

    async def _on(self) -> None:
        """Turn a page that a screen shows whole on, a page at a time, until it reads otherwise than it
        did or is at its end.

        Nothing more of such a page is there to show. The key is pressed for what the page does when it
        is scrolled: a list that loads more when its end is reached. One page down did not reach the
        end of every such page, with every size of letters: then nothing was loaded, the same screen
        came back, and the list seemed to have ended. Where the page reads otherwise after a turn, it
        is turned no further: a list that holds only the rows in view shows other rows after every
        page, and turned on to its end it would show none of those between.
        """
        until = time.monotonic() + self._action_timeout
        noted = [await self._noted()]
        for _ in range(_MOST_PAGES):
            moved, changed, read = await self._a_page_on(noted, until)
            if not moved:
                break
            if changed and (read is None or (read["elements"], read["still"]) != self._whole):
                break

    async def _a_page_on(self, noted: List[Any], until: float) -> Tuple[bool, bool, Optional[Dict[str, Any]]]:
        """Turn the page one page down, no later than ``until``. Says whether it moved. Says whether the
        page changed while it did, since what ``noted`` holds, and then what the page reads once it has
        settled: None when it has not settled in time. Whether a page that changed holds something
        to read that it did not hold is known when it has settled: a bar that only changes its look as
        a page is scrolled changes the page too."""
        if time.monotonic() >= until or not await self._scroll(_DOWN):
            return False, False, None
        await self._two_frames(self._read_timeout)
        now = await self._noted()
        if now == noted[0]:
            return True, False, None
        noted[0] = now
        left = max(min(self._hung, until - time.monotonic()), self._poll)
        return True, True, await self._read_quiet(left)

    async def _wrote_more(self, held: _Parts, after: Any) -> bool:
        """Turn the page down, a page at a time, until the first thing after the part that is shown has
        come into view: or, where nothing stands after it, until the page is at its end. True when the
        page wrote something on the way that the screen is to show next, and the part that begins
        after this one is not: then where the screen goes on is set here.

        - The page wrote something into the part, further on than where the part begins: a section
          whose text is written when it comes into view. The screen goes on there. What stands before
          was shown, and what stands after is shown after what was written.
        - Nothing stood after the part, and the page wrote something at its end: a list loaded more.
          The screen goes on there as well, and the page is turned no further: a list that never ends
          would load again and again at one press.
        - The page wrote something where the part begins, or it holds more and nothing says where.
          The part is shown again, as it is then: a few times and no more, or a page that writes a
          line there whenever it is scrolled would be shown that part for good.

        What a page writes before the part, or after a part that is not the last, is nothing to stay
        for: the part holds what it held, and the parts after it show what came. And something that
        only says other words than it did is nothing written: a bar that says how far the page is
        scrolled says other words after every turn. ``after`` is the node of the first thing after
        the part: None where nothing stands after it, or where the page does not hold it any more.
        """
        until = time.monotonic() + self._action_timeout
        shown = (self._begins_in, self._begins)
        again = self._again[1] if self._again[0] == shown else 0
        noted = [await self._noted()]
        for _ in range(_MOST_PAGES):
            if after is not None and await self._if_it_answers(after.evaluate(_REACHED), True):
                break
            moved, changed, read = await self._a_page_on(noted, until)
            if not moved:
                break
            if not changed:
                continue
            if read is not None and len(read["elements"]) + len(read["lines"]) <= len(held.order):
                continue
            wrote = where_it_wrote(read, held.reading) if read is not None else held.start
            if wrote is None:
                wrote = held.start
            if held.start < wrote < held.end or (held.end >= len(held.order) and wrote >= held.end):
                assert read is not None
                self._begins = from_there(read, wrote)
                return True
            if wrote == held.start and again < _MOST_AGAIN:
                self._again = (shown, again + 1)
                return True
        return False

    async def _noted(self) -> Tuple[Any, ...]:
        """When each document of the page last changed, by its own clock."""
        asked = [self._if_it_answers(frame.evaluate(_CHANGED), 0) for frame in self._read_from]
        return tuple(await asyncio.gather(*asked))

    async def _found(self, held: _Parts, place: int) -> Any:
        """The node of what stands at ``place`` of a page that is shown in parts: an element, or the
        element that holds the first words of a line. None when the page does not hold it any more."""
        kind, index = held.order[place]
        where = self._places.get(held.ids[index]) if kind == ELEMENT else held.said[index]
        if where is None:
            return None
        frame, at, reading = where
        script = _NODE_OF if kind == ELEMENT else _LINE_OF
        handle = await self._if_it_answers(
            frame.evaluate_handle(script, {"reading": reading, "at": at}), None
        )
        return handle.as_element() if handle is not None else None

    async def _if_it_answers(self, asked: Awaitable[Any], otherwise: Any) -> Any:
        """What a script of the page answers, or ``otherwise`` where the page does not answer in the time
        of an action or is on its way to another. Turning a page along with what the screen shows is
        for whoever watches, and for the page's own lists: a page that cannot be turned is read all the
        same."""
        try:
            return await self._in_time(asked)
        except Exception:  # noqa: BLE001 - a page that does not answer is not turned, and is read all the same
            return otherwise

    async def _read_quiet(self, limit: float) -> Optional[Dict[str, Any]]:
        """A reading of the page once it has settled, waited for no longer than ``limit`` seconds. None
        when it has not settled by then, or when the page asks something meanwhile."""
        deadline = time.monotonic() + limit
        while True:
            read = await self._read(deadline - time.monotonic())
            if self._asking is not None or self._wanting is not None:
                return None
            if read is not None and self._is_quiet(read):
                return read
            if time.monotonic() >= deadline:
                return None
            await self._sleep(self._poll)

    async def _scroll(self, by: Any) -> bool:
        """Turn the page a page down or up, or take it to its end or its beginning, in its own document
        and in those of the frames that were read with it. Says whether anything moved. A document that
        does not answer in the time of an action is not waited for: the reading after tells what the
        page shows then."""
        asked = [asyncio.ensure_future(frame.evaluate(_TURN, by)) for frame in self._read_from]
        for one in asked:
            one.add_done_callback(_quietly)
        if asked:
            await asyncio.wait(asked, timeout=self._action_timeout)
        return any(
            one.done() and not one.cancelled() and not one.exception() and one.result() for one in asked
        )

    async def _go_back(self) -> None:
        """Start going back and return. The settle rule waits for the page that comes."""
        await self._in_time(self._page.evaluate("() => { history.back(); }"))

    async def _node(self, element: Element) -> Any:
        """The node of the page that ``element`` stands for in the newest reading.

        A page that started to leave since that reading does not answer. That is a refusal with
        nothing sent, and it has a limit like every other wait.
        """
        gone = InvalidAction(f"{element.role} {element.name!r} is not on the page any more")
        if self._outside(self._page.url) is not None:
            raise InvalidAction(_ONLY_BACK)

        async def find() -> Any:
            place = self._places.get(element.id)
            if place is None:
                raise gone
            frame, at, reading = place
            # The nodes of another reading, or of another document, are not the ones this element was read
            # from. A frame that is gone answers with an error, which is the same thing.
            handle = await frame.evaluate_handle(_NODE_OF, {"reading": reading, "at": at})
            node = handle.as_element()
            if node is None or not await node.evaluate("(node) => node.isConnected"):
                raise gone
            return node

        try:
            return await asyncio.wait_for(find(), timeout=self._action_timeout)
        except InvalidAction:
            raise
        except Exception as exc:  # noqa: BLE001 - the page went away before anything was sent
            raise gone from exc

    async def _read(self, limit: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Read the page. None while the page is between two documents.

        A page that is on its way to another one answers nothing until that one arrives, however
        long the server takes. So a reading has a limit of its own. A reading that did not answer in
        time is not asked for a second time: the next call waits for the same one.

        The limit is a quarter of a second, and three times what the last reading took where that is
        more, up to what an action is given. A page of very many elements answers, and takes longer
        over it than a quarter of a second on a machine that is slow: it was told as on its way to
        another one, at every action.
        """
        if self._reading is None:
            self._readings += 1
            self._asked = {"reading": self._readings, "given": self._untold}
            began = time.monotonic()
            self._reading = asyncio.ensure_future(self._read_page(self._readings, self._untold or {}))
            self._reading.add_done_callback(lambda done: self._read_in(done, time.monotonic() - began))
        most = min(max(self._read_timeout, 3 * self._reads_in), max(self._action_timeout, self._read_timeout))
        limit = most if limit is None else max(min(limit, most), 0.01)
        done = await self._until(self._reading, limit)
        if not done:
            # When this process was held up, the answer may have arrived and not been looked at yet.
            # One more turn of the loop tells a page that did not answer from a process that was late.
            done = await self._until(self._reading, 0.02)
        if not done:
            return None
        reading, self._reading = self._reading, None
        try:
            read = reading.result()
        except Exception as exc:  # noqa: BLE001 - told apart below
            if self._page is None or self._page.is_closed():
                raise SessionClosed("the session is not open") from exc
            return None  # the document went away while it was read: the next one is on its way
        # The page was told with this reading what its nodes were given. A document that came since then
        # holds none of those nodes, so there is nothing left to tell.
        if self._untold is self._asked["given"]:
            self._untold = None
        return {**read, "reading": self._asked["reading"]}

    async def _read_with_its_frames(self) -> Optional[Dict[str, Any]]:
        """Read the page to hold an action against: the page itself, and every frame that it shows, as far
        as they answer in the time of an action, and one reading more at the most. None when the page
        did not answer in that time.

        A reading has a short limit of its own, and one that took longer refused the action: "the page
        is on its way to another one". The page was there, and slow for a moment. Code that runs a
        procedure does not choose again, so the procedure stopped at that step. And a page that is on
        its way arrives: the action is held against the one that came, which is another screen when it
        is another page.

        All the frames of a page share one short wait. A frame that takes longer was left out of this
        reading: the page seemed another one than the screen that the action was chosen on, and the
        action was refused. On a machine that is busy that happened to every action on a page with
        frames. A frame that was given up on is not asked, and so not waited for: it was not on
        that screen either.
        """
        deadline = time.monotonic() + self._action_timeout
        while True:
            read = await self._read()
            if self._asking is not None or time.monotonic() >= deadline:
                return read
            if read is not None and not read["missing"]:
                return read
            await self._sleep(self._poll)

    def _read_in(self, reading: "asyncio.Future", seconds: float) -> None:
        """Note how long a reading took that the page answered."""
        if not reading.cancelled() and reading.exception() is None:
            self._reads_in = seconds

    async def _read_page(self, number: int, told: Mapping[Any, Any]) -> Dict[str, Any]:
        """Read the page's own document, and with it the documents of the frames that it shows."""
        main = self._page.main_frame
        own = await main.evaluate(_READ, {"reading": number, "given": told.get(main)})
        read = one_document(main, own, number)
        # A page outside the allowed sites is not read, and neither is what it holds.
        if read["frames"] and self._outside(read["address"]) is None:
            # All the frames of a page, however deep, share one wait, and it is shorter than the wait for a
            # reading: a frame that does not answer is no page that does not answer.
            until = time.monotonic() + self._read_timeout / 2
            await self._read_frames(main, read, number, told, [_MOST_FRAMES], 1, until)
        return read

    async def _read_frames(
        self,
        frame: Any,
        read: Dict[str, Any],
        number: int,
        told: Mapping[Any, Any],
        left: List[int],
        depth: int,
        until: float,
    ) -> None:
        """Read the frames that one document shows, all at once, and put what they hold into its reading.

        The reader read the page's own document only. A page that keeps its form in a frame showed
        nothing to act on, and a page that is made of frames showed nothing at all. ``left`` is how many
        frames of the page may still be read: the rest are counted. ``until`` is when the frames are
        waited for no longer, by this process's clock.
        """
        shown = read["frames"][: left[0]]
        read["unread"] += len(read["frames"]) - len(shown)
        left[0] -= len(shown)

        async def held(at: int) -> Optional[Dict[str, Any]]:
            # The frames of a document are found by the number that the document was read under. That
            # is not the number of this reading where the document answered late: found by this one,
            # its frames were not found at all, and what they hold was left out without a word.
            handle = await frame.evaluate_handle(_FRAME_OF, {"reading": read["under"], "at": at})
            element = handle.as_element()
            child = await element.content_frame() if element is not None else None
            if child is None:
                return None  # gone since its document was read
            if child in self._silent:
                return {"silent": child}
            # What another site says inside a page would reach the model as if this site said it, and what
            # is typed there goes to that site.
            site = self._outside(child.url)
            if site is not None:
                return {"site": site}
            # A frame that is between two documents does not answer until the next one is there, and one
            # whose script never comes back does not answer at all. Its reading is waited for and not
            # ended: an answer that is abandoned half-way holds up whoever abandons it.
            under, reading = self._asked_of.pop(child, (number, None))
            if reading is None:
                asked = {"reading": under, "given": told.get(child)}
                reading = asyncio.ensure_future(child.evaluate(_READ, asked))
                reading.add_done_callback(lambda done: done.cancelled() or done.exception())
            await asyncio.wait({reading}, timeout=max(until - time.monotonic(), 0.0))
            if not reading.done():
                self._asked_of[child] = (under, reading)
                return {"missing": child}
            if reading.cancelled() or reading.exception() is not None:
                return {"missing": child}  # its document went away while it was read: the next one is coming
            inner = one_document(child, reading.result(), under)
            if depth < _DEEPEST:
                await self._read_frames(child, inner, number, told, left, depth + 1, until)
            else:
                inner["unread"] += len(inner["frames"])
            return inner

        async def one(at: int) -> Optional[Dict[str, Any]]:
            try:
                return await held(at)
            except Exception:  # noqa: BLE001 - the document that holds the frame went away while it was asked
                return None

        put_in(read, shown, await asyncio.gather(*(one(at) for at in range(len(shown)))))

    def _is_quiet(self, read: Dict[str, Any]) -> bool:
        """Whether the page that was read has settled. What is given up on here is not waited for again."""
        leaving = read.get("leaving")
        now = time.monotonic()
        # What an action began may show only when something has stopped moving: a notice fades, and is
        # taken away when it has faded. What will have stopped within the time that an action is given
        # is waited for. What moves for longer, or for good, says nothing about when to read.
        moving = (read.get("moving") or 0) / 1000
        stops_soon = moving > 0 and (now - self._acted_at) + moving <= self._hung
        if stops_soon:
            self._moves_until = now + moving
        unchanged = bool(
            not stops_soon
            # What has just stopped moving has not been acted on yet: the page takes a faded notice away
            # a moment after it has faded. It gets the same quiet time as an answer that has just arrived.
            and now - self._moves_until >= self._quiet
            and read["quiet"] >= self._quiet * 1000
            # An answer that has just arrived is not shown yet: the page gets the same quiet time for it.
            and now - self._last_answer >= self._quiet
            # A page that an action set scrolling is on its way: to a place on it that a link leads to,
            # where the page asks to be scrolled slowly. It is waited for until it has stopped, and no
            # longer than what an action began is waited for.
            and (
                read.get("scrolling") is None
                or read["scrolling"] >= self._quiet * 1000
                or now - self._acted_at > self._hung
            )
            and (
                leaving is None
                or leaving >= self._leaving_timeout * 1000
                # A page that began to leave, and began to give a file after that, has not left: the file
                # is what it left for. It was waited for all the same, a second at every such link.
                or (now - self._file_began) * 1000 <= leaving
            )
        )
        if not unchanged:
            return False
        documents = read["documents"]
        complete = all(done or name in self._left_unfinished for name, _, done in documents)
        # A frame that did not answer is between two documents, as a rule: its form was just sent.
        unanswered = [frame for frame in read["missing"] if frame not in self._silent]
        arriving = set(self._arriving) - self._not_waited_for
        if (
            complete
            and not self._on_their_way
            and not self._still_asked(read)
            and not unanswered
            and not arriving
        ):
            return True
        # Something is still on its way. It is given up on when nothing on the page has changed for a
        # while, and as long has passed since the last action: what an action has just asked for gets that
        # time from the action, however long the page was quiet before it. This is for what a page loads
        # beside its own text. A page whose own text is still arriving is not there yet, however long
        # nothing has changed on it.
        if not read.get("arrived") or read["quiet"] < self._hung * 1000:
            return False
        if now - self._acted_at < self._hung:
            return False
        # What was given up on is not waited for again: not after the next action either. A real site kept
        # one request open for as long as its page was shown, and every action waited for it anew. Should
        # it arrive and change the page, the page has a new version, and an action that was chosen on the
        # old one is refused.
        self._on_their_way.clear()
        self._given_up_on = {name: frozenset(asked) for name, asked, _ in documents}
        self._left_unfinished = {name for name, _, done in documents if not done}
        self._silent.update(read["missing"])
        for file in arriving:
            # A large file takes its time. The page is read without it, and it is kept when it is there.
            self._not_waited_for.add(file)
            self._said.append(
                f'The page is giving a file, "{self._arriving[file]}". It has not all arrived yet.'
            )
        return True

    def _still_asked(self, read: Dict[str, Any]) -> int:
        """How many requests of the page's own script are under way, less the ones that were given up on.

        The page holds what its script asks for from the moment it asks, sooner than the browser tells
        of a request. A request that never ends stays there for good: one that a script sent in the
        older way and whose answer never ends, or one that is never answered at all. It was never given
        up on, so such a page never counted as settled, and every action on it took all the time a
        screen is given. Each request has a number: one that the page asks for after another was given
        up on is waited for.
        """
        return sum(
            len(set(asked) - self._given_up_on.get(name, frozenset())) for name, asked, _ in read["documents"]
        )

    async def _two_frames(self, limit: float) -> None:
        """Give what an action began the time to show, measured by the page and not by the clock.

        A click only starts what it causes. A link leaves its page at once, and the page notes it. A
        form is sent a frame later, and until then nothing on the page says that it will be. So the
        page is left to draw two frames first. A browser that is slow draws them later, and is
        waited for by the same measure.
        """
        if limit <= 0:
            return
        frames = asyncio.ensure_future(self._page.evaluate(_TWO_FRAMES))
        # A page that goes away meanwhile ends the wait with an error. That is an answer too.
        frames.add_done_callback(lambda done: done.cancelled() or done.exception())
        await self._until(frames, limit)

    async def _settle(self, timeout: float) -> Observation:
        """Wait until the page has settled, for at most ``timeout`` seconds, and return what it shows."""
        deadline = time.monotonic() + timeout
        # The frames get half of the wait at most: the rest is for reading the page.
        await self._two_frames(timeout / 2)
        while True:
            left = deadline - time.monotonic()
            read = await self._read(left)
            if self._asking is not None:
                # A page that asks a question stands still: the question is what it shows, and it has settled.
                return self._question()
            if self._wanting is not None:
                return self._asks_for_a_file()
            if read is not None and self._is_quiet(read):
                return self._observation(read, stable=True)
            if time.monotonic() >= deadline:
                return self._observation(read, stable=False)
            await self._sleep(self._poll)

    async def _snapshot(self) -> Observation:
        read = await self._read()
        if self._asking is not None:
            return self._question()
        if self._wanting is not None:
            return self._asks_for_a_file()
        return self._observation(read, stable=read is not None and self._is_quiet(read))

    def _outside(self, address: str) -> Optional[str]:
        """The site of ``address`` when this session may not use it. A page of the browser's own, such as
        about:blank or the page of a failed request, is no site."""
        if urlsplit(address).scheme not in ("http", "https"):
            return None
        site = _origin(address)
        return None if site in self._allowed else site

    def _outside_reading(self, read: Dict[str, Any]) -> Dict[str, Any]:
        """A reading of a page outside the allowed sites, with nothing of what the page shows."""
        address = read["address"]
        if address in self._answered_for_them:
            said = _NOTHING_REQUESTED  # the guard's own page: the browser asked the site for nothing
        else:
            said = _NOT_READ
            if address not in self.refused_addresses:
                self.refused_addresses.append(address)
        return {
            **read,
            "title": "Not allowed",
            "elements": [],
            "ids": [],
            "messages": [said],
            "ticking": [],
            "where": [],
            "lines": [],
            "still": [],
            "at": [],
            "stands": [],
            "stood": [],
            "came": [],
            "said": [],
            "read_from": [],
            "more": False,
            "elsewhere": [],
            "unread": 0,
            "silent": 0,
            "missing": [],
        }

    def _ids(self, read: Dict[str, Any], called: Sequence[tuple]) -> List[int]:
        """The id of each element of a reading. ``called`` is the role and the name of each, as they are shown.

        A node keeps the id it was given. A node with none is new to the page. When an element of the
        last screen is gone and had the same role and name, the node stands for it and takes over its
        id: a page that makes its list anew shows the same list, and one page after another shows the
        same menu. Any other new node gets an id that no element of the session has had. What the page
        does not know yet is kept, to be told with the next reading.
        """
        ids: List[int] = [0] * len(called)
        here = set()
        for at, known in enumerate(read["ids"]):
            # Two nodes with one id: the page made one anew, and the one it stood for has come back.
            if known and known not in here:
                ids[at] = known
                here.add(known)
        gone: Dict[tuple, List[int]] = {}
        for was, role, name in self._named:
            if was not in here:
                gone.setdefault((role, name), []).append(was)
        given = []
        for at, pair in enumerate(called):
            if ids[at]:
                continue
            left = gone.get(pair)
            if left:
                ids[at] = left.pop(0)
            else:
                ids[at] = self._next_id
                self._next_id += 1
            given.append([at, ids[at]])
        # Each document is told what its own nodes were given, by where they stand among its nodes.
        untold: Dict[Any, Dict[str, Any]] = {}
        for at, number in given:
            frame, among, reading = read["where"][at]
            untold.setdefault(frame, {"reading": reading, "ids": []})["ids"].append([among, number])
        self._untold = untold or None
        self._places = {f"e{number}": read["where"][at] for at, number in enumerate(ids)}
        self._read_from = tuple(read["read_from"])
        return ids

    def _observation(self, read: Optional[Dict[str, Any]], *, stable: bool) -> Observation:
        if read is None:
            # The page is between two documents and cannot be read. It is shown as it was last
            # read, and as not settled: the caller waits or decides.
            if self._last is None:
                raise EnvironmentFailure("the page could not be read")
            return replace(self._last, stable=False)
        # A page of a site that is not allowed is not read, however the browser came to show it: its words
        # would reach the model as if a site said them.
        outside = self._outside(read["address"]) is not None
        if outside:
            read = self._outside_reading(read)

        found = False

        def shown(text: str) -> str:
            # What this session typed by the name of a secret does not come back with the page: not
            # in the field, not in a message that repeats it, and not in the address.
            nonlocal found
            hidden = hide(text, self._typed_secrets)
            found = found or hidden != text
            return hidden

        title, address = shown(read["title"]), shown(read["address"])
        body = shown("\n".join(read["lines"]))
        # The text with what changes by itself left out, and the lines that hold such a part. A line that
        # was learned on a page before as one that a number keeps changing in is such a line here too,
        # from the first reading of a new page on: a clock stands on every page of an application, and a
        # new page would else be another screen with every tick until its clock is known again.
        lines, still = body.split("\n"), shown("\n".join(read["still"])).split("\n")
        ticking = [at for at in read.get("ticking", ()) if at < len(lines) and at < len(still)]
        for at in ticking:
            learned = line_with_a_number_that_goes(lines[at], still[at])
            if learned is not None and len(self._lines_that_go) < _LEARNED:
                self._lines_that_go.setdefault(learned[0].pattern, learned)
        for at, line in enumerate(lines):
            if at in ticking or at >= len(still):
                continue
            for known, without in self._lines_that_go.values():
                if known.fullmatch(line):
                    still[at] = without
                    ticking.append(at)
                    break
        self._ticking = set(ticking)
        changing = [lines[at] for at in sorted(ticking)]
        silent = read["silent"] + sum(frame in self._silent for frame in read["missing"])
        notes = [
            *what_is_not_read(read["elsewhere"], silent, read["unread"]),
            *([_MORE_THAN_IS_READ] if read["more"] else []),
        ]
        messages = [
            shown(message) for message in (*read["messages"], *(() if outside else (*notes, *self._said)))
        ]
        held = [
            (role, shown(name), shown(value), editable, tuple(shown(option) for option in options))
            for role, name, value, editable, options in read["elements"]
        ]
        if any(role == "file" for role, *_ in held):
            # A field that takes a file is a choice among the files that the session may give. With no
            # folder to take them from it is what it was: a field that cannot be typed into.
            files, more = self._offered()
            messages += more
            held = [
                one
                if one[0] != "file"
                else ("field", one[1], one[2], False, ())
                if self._uploads is None
                else ("choice", one[1], one[2], one[3], files)
                for one in held
            ]
        before = [number for number, _, _ in self._named]
        ids = self._ids(read, [(role, name) for role, name, *_ in held])
        elements = [
            Element(id=f"e{number}", role=role, name=name, value=value, editable=editable, options=options)
            for number, (role, name, value, editable, options) in zip(ids, held)
        ]
        self._named = tuple((number, element.role, element.name) for number, element in zip(ids, elements))
        # A page outside the allowed sites is not read, so it is not known what it shows.
        self._shows_secret(found or (outside and bool(self._typed_secrets)))
        # After a question was answered the page is another screen than the question was, also when it
        # shows what it showed before the question.
        as_it_was = not self._answered and self._but_for_what_changes_by_itself(
            self._last, title, address, elements, messages, lines
        )
        part = self._shown_part(read, title, address, elements, messages, body, changing, as_it_was)
        digest = content_digest(title, address, elements, messages, body, part)
        # The ids are part of what a screen shows. With the same content they are the same as a rule, since
        # an element that the page made anew takes over the id of the one it stands for. Where they are
        # not, as when two things of one name change places, an action chosen by an id of the screen
        # before would be aimed at something else: so that is a new version too.
        # A clock that has gone on is the same screen. A reading that differs from the last one only where
        # the page writes something anew by itself keeps the version and the digest of the last one: also
        # the first reading on which the part is known as such, so that an approval which was asked a
        # moment before it was known still names this screen.
        # So is another part of a page that is shown in parts.
        same = as_it_was and self._last is not None and self._last.part == part
        self._answered = False
        if not same and (digest != self._digest or ids != before):
            self._version += 1
            self._digest = digest
        self._last = make_observation(
            version=self._version,
            stable=stable,
            title=title,
            address=address,
            elements=elements,
            messages=messages,
            body=body,
            changing=changing,
            digest=self._digest,
            part=part,
        )
        return self._last

    def _shown_part(
        self,
        read: Dict[str, Any],
        title: str,
        address: str,
        elements: Sequence[Element],
        messages: Sequence[str],
        body: str,
        changing: Sequence[str],
        as_it_was: bool,
    ) -> Optional[Part]:
        """Which part of the page a screen shows: None where a screen shows all of it.

        A screen has a limit. Of a page that holds more, a model was shown the first elements and the
        beginning of the text, whatever it did: the rest was counted, and no key brought it. Such a
        page is shown part by part. A part is the lines and the elements of one stretch of the page,
        in the order in which they stand, for as much as a screen holds: its elements and its text
        belong together, as they do for a person who reads it.

        The part begins where the keys of this session took it. Without that it begins where the page
        stands: at the top of a new page, and further down where the page was opened there, or where
        something other than a key of this session scrolled it since the last screen, as a link does
        that leads to a place on the same page. It stays for as long as the page shows some of it: a
        click that brought its target into view scrolled the page a little, and that is the screen
        that was read.

        ``as_it_was`` says that the page holds what the last screen held, but for what changes by
        itself. Then a part that begins where it began ends where it ended, for as long as a screen
        shows all of it. A screen says above its elements which of its lines change by themselves: on
        the first reading on which a clock is known as one, that is a line or two more than a moment
        before, and a part that was measured anew held one link less. The screen that had just been
        shown was another one then, and an action that was chosen on it was refused.
        """
        lines = body.split("\n") if body else []
        whole = Observation(
            version=0,
            digest="",
            stable=False,
            title=title,
            address=address,
            elements=tuple(elements),
            messages=tuple(messages),
            body=body,
            changing=tuple(changing),
        )
        of_elements = [takes(element) for element in elements]
        of_lines = [takes(line) for line in lines]
        before = self._parts if as_it_was else None
        if (
            before is None
            and sum(of_elements) + sum(of_lines) <= self.screen_limit
            and fits(whole, self.screen_limit)
        ):
            self._parts, self._begins, self._stood = None, None, None
            self._to_the_end = self._turned = False
            self._whole = (read["elements"], read["still"])
            return None
        order = in_order(read["at"], len(elements))
        each = [of_elements[index] if kind == ELEMENT else of_lines[index] for kind, index in order]
        stands = [read["stands"][index] if kind == ELEMENT else read["stood"][index] for kind, index in order]
        room = room_in_parts(whole, self.screen_limit, what=_A_PAGE, moves=_MOVES)
        ids = [element.id for element in elements]
        document = read["documents"][0][0]
        # Where the page stands, and whether it was scrolled since the last screen was made. A page that
        # stands where it stood shows what it showed, wherever that is: a key of this session may have
        # left it at its end, with the part that is shown far above the window.
        stood = where_it_stands(stands)
        there = (document, beginning_of(order, ids, stood))
        scrolled, self._stood = there != self._stood, there
        start = None
        if self._to_the_end:
            start = fill_back(each, room, len(order))
        elif self._begins is not None and self._begins_in == document:
            start = found_again(order, ids, self._begins)
            if start is not None and scrolled and not self._turned:
                start = still_shown(start, fill(each, room, start), stands)
        if start is None:
            start = stood
        if start >= len(order):
            # The page stands at its end: its last part is what it shows.
            start = fill_back(each, room, len(order))
        first = sum(kind == ELEMENT for kind, _ in order[:start])

        def part(end: int) -> Part:
            last = first + sum(kind == ELEMENT for kind, _ in order[start:end])
            return Part((first, last), (start - first, end - last), what=_A_PAGE, moves=_MOVES)

        end = fill(each, room, start)
        if before is not None and (start, len(order)) == (before.start, len(before.order)):
            # The same screen but for what changes by itself: it ends where it ended, for as long as
            # a screen still shows all of it.
            if fits(replace(whole, part=part(before.end)), self.screen_limit):
                end = before.end
        self._to_the_end = self._turned = False
        self._begins, self._begins_in = beginning_of(order, ids, start), document
        self._parts = _Parts(order, each, room, start, end, ids, list(read["said"]), read.get("reading", 0))
        return part(end)

    def _but_for_what_changes_by_itself(
        self,
        earlier: Optional[Observation],
        title: str,
        address: str,
        elements: Sequence[Element],
        messages: Sequence[str],
        lines: Sequence[str],
    ) -> bool:
        """Whether a screen that was read earlier and the page as it is read now differ only in the lines
        where the page is known, by now, to write something anew by itself. The ids of the elements are part
        of what is compared: two things of one name that changed places are another screen."""
        if earlier is None or not self._ticking:
            return False
        if (earlier.title, earlier.address, earlier.elements, earlier.messages) != (
            title,
            address,
            tuple(elements),
            tuple(messages),
        ):
            return False
        was = earlier.body.split("\n")
        return len(was) == len(lines) and all(
            before == after for at, (before, after) in enumerate(zip(was, lines)) if at not in self._ticking
        )


def _origin(address: str) -> str:
    parts = urlsplit(address)
    return f"{parts.scheme}://{parts.netloc}"


# ── The web as a kind that a site names in its settings ──────────────────────

_SETTINGS = {
    "start": str,
    "allowed": list,
    "sign_in": dict,
    "headless": bool,
    "minimized": bool,
    "browser": dict,
    "settle_seconds": (int, float),
    "quiet_seconds": (int, float),
    "action_seconds": (int, float),
    "uploads": str,
    "downloads": str,
}
_FOLDERS = ("uploads", "downloads")
_SIGN_IN = ("user_field", "password_field", "button", "user", "password", "sign_out")


def check(settings: Mapping[str, Any]) -> List[str]:
    """What is wrong with the settings of a web site, as far as can be told without a browser."""
    wrong = [f"the web kind has no setting {name!r}" for name in settings if name not in _SETTINGS]
    for name, kind in _SETTINGS.items():
        if name in _FOLDERS:
            continue
        if name in settings and (
            not isinstance(settings[name], kind) or isinstance(settings[name], bool) != (kind is bool)
        ):
            wrong.append(f"{name} has the wrong kind of value")
    for name in _FOLDERS:
        if name not in settings:
            continue
        folder = settings[name]
        if not isinstance(folder, str) or not Path(folder).expanduser().is_absolute():
            wrong.append(f"{name} has to be the whole path of a folder, from the root on")
        elif name == "uploads" and not Path(folder).expanduser().is_dir():
            # The folder to keep files in is made when the first file comes. One to take files from that
            # is not there holds no file to give.
            wrong.append(f"uploads: there is no folder {Path(folder).expanduser()}")
    if settings.get("minimized") is True and settings.get("headless", True) is not False:
        wrong.append("minimized is for a browser with a window: set headless to false as well")
    start = settings.get("start")
    if not isinstance(start, str) or not start:
        wrong.append("start is missing: the address the session begins at")
    elif urlsplit(start).scheme not in ("http", "https") or not urlsplit(start).netloc:
        wrong.append(f"start is not a web address: {start!r}")
    for site in settings.get("allowed") or () if isinstance(settings.get("allowed"), list) else ():
        parts = urlsplit(site) if isinstance(site, str) else None
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.netloc
            or parts.path not in ("", "/")
        ):
            wrong.append(
                f"allowed holds something that is not a site, such as https://desk.example: {site!r}"
            )
    sign_in = settings.get("sign_in")
    if isinstance(sign_in, dict):
        wrong += [f"sign_in has no setting {name!r}" for name in sign_in if name not in _SIGN_IN]
        wrong += [
            f"sign_in.{name} has to be text"
            for name in _SIGN_IN
            if not isinstance(sign_in.get(name, ""), str)
        ]
    return wrong


def source(settings: Mapping[str, Any], credentials: Optional[Callable[[str], str]] = None) -> Any:
    """The web kind: one browser for the site, and a page of its own for every session."""
    from .kinds import Source

    wrong = check(settings)
    if wrong:
        raise ValueError("; ".join(wrong))
    browser = Chromium(headless=settings.get("headless", True), **dict(settings.get("browser") or {}))
    sign_in = SignIn(**settings["sign_in"]) if settings.get("sign_in") else None
    options = {
        name: float(settings[key])
        for name, key in (
            ("settle_timeout", "settle_seconds"),
            ("quiet", "quiet_seconds"),
            ("action_timeout", "action_seconds"),
        )
        if key in settings
    }

    def make() -> WebEnvironment:
        return WebEnvironment(
            browser,
            settings["start"],
            credentials=credentials,
            sign_in=sign_in,
            allowed=tuple(settings.get("allowed") or ()),
            minimized=settings.get("minimized", False),
            uploads=settings.get("uploads"),
            downloads=settings.get("downloads"),
            **options,
        )

    return Source(make=make, aclose=browser.aclose)


source.check = check  # type: ignore[attr-defined]


def _named(observation: Observation, role: str, name: str) -> Optional[Element]:
    return next((e for e in observation.elements if e.role == role and e.name == name), None)


def _nothing_was_sent(error: BaseException) -> bool:
    """True when Playwright gave up before it performed the action: the element was covered, hidden or gone.

    Playwright's error carries the steps it took, and "performing" is the step that acts. Only when
    the steps are there and that one is not among them is it certain that nothing reached the page.
    An error with no steps, such as a browser that went away, leaves the outcome unknown.
    """
    text = str(error)
    performed = "performing" in text or "action done" in text
    return "Call log" in text and not performed
