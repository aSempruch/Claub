/* Claub's page API, injected at the start of every HTML file of a hosted page (pages.py).
   claub.state(obj) says what the agent can read; claub.action(name, fn, description) what it can do.
   Declare claub.action("restore", s => ...) to keep your place across republishes and reloads: after
   one, the wrapper calls it with the last state the page reported (an object with keys).
   It talks to Claub's wrapper (the parent window) over a MessageChannel the wrapper sends after the
   page says it is ready. The port is taken only from window.parent, with the wrapper's origin. */
(function () {
  "use strict";
  if (window.claub) return;
  var ORIGIN = __CLAUB_ORIGIN__;
  var STATE_MS = 250; // at most 4 state updates a second
  var MAX_STATE = 64 * 1024;
  var MAX_RESULT = 64 * 1024;
  var port = null;
  var queue = [];
  var actions = new Map();
  var pendingState; // the newest state not yet sent (undefined: none)
  var stateTimer = null;
  var lastStateAt = 0;
  var actionsTimer = null;
  var lastActive = 0;

  function post(message) {
    if (port) port.postMessage(message);
    else queue.push(message);
  }

  function size(text) {
    return new Blob([text]).size;
  }

  function flushState() {
    if (stateTimer !== null) clearTimeout(stateTimer);
    stateTimer = null;
    if (pendingState === undefined) return;
    var message = pendingState;
    pendingState = undefined;
    lastStateAt = Date.now();
    post(message);
  }

  function state(obj) {
    var text;
    try {
      text = JSON.stringify(obj === undefined ? null : obj);
    } catch (err) {
      console.warn("claub.state: the state must be JSON-serialisable", err);
      return;
    }
    if (size(text) > MAX_STATE) {
      console.warn("claub.state: a state over 64 KB is dropped");
      pendingState = { type: "state", too_large: true };
    } else {
      pendingState = { type: "state", state: JSON.parse(text) };
    }
    if (stateTimer !== null) return;
    stateTimer = setTimeout(flushState, Math.max(0, STATE_MS - (Date.now() - lastStateAt)));
  }

  function sendActions() {
    actionsTimer = null;
    var list = [];
    actions.forEach(function (entry, name) {
      list.push(entry.description ? { name: name, description: entry.description } : { name: name });
    });
    post({ type: "actions", list: list });
  }

  function action(name, fn, description) {
    if (typeof name !== "string" || !/^[A-Za-z0-9_.-]{1,64}$/.test(name)) {
      console.warn("claub.action: a name is 1-64 letters, digits, _ . or -", name);
      return;
    }
    if (typeof fn !== "function") {
      console.warn("claub.action: the second argument must be a function");
      return;
    }
    if (!actions.has(name) && actions.size >= 50) {
      console.warn("claub.action: at most 50 actions");
      return;
    }
    actions.set(name, { fn: fn, description: typeof description === "string" ? description : "" });
    if (actionsTimer === null) actionsTimer = setTimeout(sendActions, 0);
  }

  function answer(callId, ok, valueOrError) {
    flushState(); // the agent gets the state after the action, not before it
    if (ok) {
      var text;
      try {
        text = JSON.stringify(valueOrError === undefined ? null : valueOrError);
      } catch (err) {
        return post({ type: "result", call_id: callId, ok: false, error: "the result is not JSON-serialisable" });
      }
      if (size(text) > MAX_RESULT) {
        return post({ type: "result", call_id: callId, ok: false, error: "the result is over 64 KB" });
      }
      post({ type: "result", call_id: callId, ok: true, value: JSON.parse(text) });
    } else {
      var message = valueOrError && valueOrError.message ? valueOrError.message : String(valueOrError);
      post({ type: "result", call_id: callId, ok: false, error: message.slice(0, 500) });
    }
  }

  function run(message) {
    var entry = actions.get(message.name);
    if (!entry) return answer(message.call_id, false, "no action " + message.name);
    Promise.resolve()
      .then(function () { return entry.fn(message.args); })
      .then(function (value) { answer(message.call_id, true, value); },
            function (err) { answer(message.call_id, false, err); });
  }

  function touched() {
    var now = Date.now();
    if (now - lastActive < 1000) return;
    lastActive = now;
    post({ type: "active" });
  }

  window.addEventListener("message", function (event) {
    if (event.source !== window.parent || event.origin !== ORIGIN) return;
    if (!event.data || event.data.type !== "claub-port" || !event.ports || !event.ports[0]) return;
    if (port) port.close();
    port = event.ports[0];
    port.onmessage = function (e) {
      if (e.data && e.data.type === "action") run(e.data);
    };
    var waiting = queue;
    queue = [];
    waiting.forEach(post);
    if (actions.size && actionsTimer === null) sendActions();
  });
  window.addEventListener("keydown", touched, true);
  window.addEventListener("pointerdown", touched, true);
  if (window.parent !== window) window.parent.postMessage({ type: "claub-ready" }, ORIGIN);

  Object.defineProperty(window, "claub", {
    value: Object.freeze({ state: state, action: action }),
    writable: false,
    configurable: false,
  });
})();
